"""Stdlib-only observability primitives for the API and its operators.

Phase 4 P1. This module deliberately uses only the standard library plus
``config.settings``: it does not import FastAPI, pandas, an HTTP client, or any
collector SDK. It provides three low-cardinality signals and one correlation
helper:

* :class:`MetricRegistry` — thread-safe counters, gauges and histograms whose
  names and label names are allowlisted. Labels may only describe
  method / path-template / status / outcome; no payloads, user ids, raw URLs,
  exception text, passwords or comments can become label values.
* :class:`JsonLogFormatter` — one JSON object per log line with ``ts``,
  ``level``, ``logger``, ``event``, safe correlation fields, and a bounded,
  heuristically redacted ``message``. Exception messages/tracebacks are never
  emitted; audit records expose only their allowlisted audit fields.
* ``trace_id_var`` / ``new_trace_id`` / ``trace_id_from_headers`` — an
  ``X-Trace-ID`` contextvar that is independent of the request id owned by
  ``main.py``. Trace ids are logged but deliberately never used as metric
  labels (unbounded cardinality).
* :func:`slow_request` — emits one structured warning above the configured
  threshold.

All state is process-local and vanishes on restart. Nothing here starts an
external collector, agent or distributed tracing backend; see
``docs/OBSERVABILITY.md`` for the open infrastructure decisions.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from config import settings

# ---------------------------------------------------------------------------
# Allowlists and correlation context
# ---------------------------------------------------------------------------

TRACE_HEADER = "X-Trace-ID"

# A trace id is only ever a compact hex token. Anything else from a client is
# replaced with a fresh id so arbitrary text can never enter a log line.
_TRACE_ID_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9_{}/.:*-]+$")

MAX_LABEL_VALUE_LENGTH = 128
MAX_PATH_LENGTH = 200
MAX_EVENT_LENGTH = 128
MAX_EXTRA_VALUE_LENGTH = 256
UNMATCHED_PATH = "unmatched"

LABEL_NAMES = frozenset({"method", "path", "status", "outcome"})
SAFE_EXTRA_FIELDS = frozenset({"method", "path", "status", "outcome", "duration_ms"})

# Audit lines are emitted by abuse.py as a pre-serialized JSON *message*. In
# JSON mode only these documented fields are copied out of that message; any
# other key and any free text is dropped. The audit helper calls its timestamp
# ``timestamp``; it is mapped to the schema field ``ts`` below.
AUDIT_MESSAGE_FIELDS = frozenset(
    {
        "ts",
        "action",
        "outcome",
        "event",
        "target_id",
        "caller_hash",
        "request_id",
        "trace_id",
    }
)
_AUDIT_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

MAX_MESSAGE_LENGTH = 500

# Heuristic redaction for the free-form message field and string extras. This
# is a best-effort guard, not a guarantee: callers must not log secrets.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bauthorization\s*[=:]\s*bearer\s+[^\s,;]+"),
    re.compile(r"(?i)\bbearer\s+[^\s,;]+"),
    re.compile(
        r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|authorization|key)\b"
        r"\s*[=:]\s*[^\s,;]+"
    ),
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token)\b\s+[^\s,;]+"),
)
_UNSAFE_EXTRA_CHAR_RE = re.compile(r"[^A-Za-z0-9_{}/.:*-]+")

# Explicit allowlist: an unlisted metric fails closed instead of silently
# creating a new time series. ``job_*`` and the dependency signals are reserved
# for call sites that adopt this module; only the HTTP series are wired today.
METRIC_TYPES: dict[str, str] = {
    "http_requests_total": "counter",
    "http_request_duration_ms": "histogram",
    "cache_hits_total": "counter",
    "cache_misses_total": "counter",
    "cache_entries": "gauge",
    "job_enqueued_total": "counter",
    "job_succeeded_total": "counter",
    "job_failed_total": "counter",
    "job_retried_total": "counter",
    "job_dead_lettered_total": "counter",
    "job_queue_depth": "gauge",
    "readiness_failures_total": "counter",
    "retrieval_calls_total": "counter",
    "model_calls_total": "counter",
    "model_errors_total": "counter",
}

# Fixed histogram boundaries in milliseconds; the final bucket is +Inf.
HISTOGRAM_BUCKETS_MS: tuple[float, ...] = (
    5.0,
    10.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    10000.0,
)

# Independent of main.request_id_var: a trace can span several request ids
# (for example an API call that enqueues a job), and vice versa.
trace_id_var: ContextVar[str] = ContextVar("trace_id", default="")


def new_trace_id() -> str:
    """Return a fresh opaque trace id (uuid4 hex, distinct from request ids)."""
    return uuid4().hex


def parse_trace_id(value: str | None) -> str | None:
    """Return a normalized incoming trace id, or ``None`` when it is unsafe."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text.lower() if _TRACE_ID_RE.fullmatch(text) else None


def trace_id_from_headers(headers: Mapping[str, str] | None) -> str:
    """Reuse a valid ``X-Trace-ID`` header or mint a new id.

    Header lookup is case-insensitive; an absent or malformed value never
    propagates untrusted text into logs.
    """
    if headers is not None:
        for name, value in headers.items():
            if str(name).lower() == TRACE_HEADER.lower():
                return parse_trace_id(value) or new_trace_id()
    return new_trace_id()


def safe_label_value(value: object, max_length: int = MAX_LABEL_VALUE_LENGTH) -> str | None:
    """Return a bounded, log-safe label/extra value or ``None``.

    Only scalars are accepted. Nested structures (payloads, comments, filter
    dicts), newlines and non-allowlisted punctuation are rejected outright.
    """
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            return None
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text or len(text) > max_length or not _SAFE_LABEL_RE.fullmatch(text):
        return None
    return text


def path_template(scope: Mapping[str, Any]) -> str:
    """Extract the matched route template from an ASGI scope.

    FastAPI puts the matched route (with ``{param}`` placeholders) on the
    scope; the raw URL — which may contain guest ids or free text — is never
    used. Unmatched routes collapse to a single constant.
    """
    path = getattr(scope.get("route"), "path", None)
    if isinstance(path, str) and path.startswith("/"):
        return safe_label_value(path, MAX_PATH_LENGTH) or UNMATCHED_PATH
    return UNMATCHED_PATH


def _label_key(labels: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """Validate labels and return a stable, hashable key."""
    cleaned: dict[str, str] = {}
    for name, value in (labels or {}).items():
        if name not in LABEL_NAMES:
            raise ValueError(f"Unsupported metric label: {name!r}")
        safe = safe_label_value(value)
        if safe is None:
            raise ValueError(f"Unsafe value for metric label {name!r}")
        cleaned[name] = safe
    return tuple(sorted(cleaned.items()))


# ---------------------------------------------------------------------------
# Metric registry
# ---------------------------------------------------------------------------


@dataclass
class _Series:
    """One labeled time series; counters, gauges and histograms share a shape."""

    value: float = 0.0
    count: int = 0
    total: float = 0.0
    minimum: float | None = None
    maximum: float | None = None
    buckets: list[int] = field(default_factory=lambda: [0] * (len(HISTOGRAM_BUCKETS_MS) + 1))


class MetricRegistry:
    """Thread-safe, in-process counters, gauges and histograms.

    Metric names and label names are allowlisted. ``snapshot()`` returns plain
    JSON-ready data so the Prometheus-style text endpoint needs no dependency.
    A fresh instance is cheap and can be used directly in tests.
    """

    def __init__(self, metric_types: Mapping[str, str] | None = None) -> None:
        self._types = dict(METRIC_TYPES if metric_types is None else metric_types)
        self._series: dict[str, dict[tuple[tuple[str, str], ...], _Series]] = {}
        self._lock = threading.RLock()

    def metric_type(self, name: str) -> str:
        """Return the declared type or raise for an unlisted metric name."""
        try:
            return self._types[name]
        except KeyError:
            raise ValueError(f"Unsupported metric name: {name!r}") from None

    def _get_locked(self, name: str, expected: str, labels: Mapping[str, Any]) -> _Series:
        kind = self.metric_type(name)
        if kind != expected:
            raise ValueError(f"{name!r} is a {kind}, not a {expected}")
        key = _label_key(labels)
        by_labels = self._series.setdefault(name, {})
        series = by_labels.get(key)
        if series is None:
            series = _Series()
            by_labels[key] = series
        return series

    @staticmethod
    def _finite_number(value: object, *, allow_negative: bool) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("metric value must be a finite number")
        number = float(value)
        if not math.isfinite(number) or (not allow_negative and number < 0):
            raise ValueError("metric value must be a finite non-negative number")
        return number

    def inc(self, name: str, amount: float = 1, **labels: Any) -> None:
        """Increase a counter by ``amount`` (default 1)."""
        number = self._finite_number(amount, allow_negative=False)
        with self._lock:
            self._get_locked(name, "counter", labels).value += number

    def set(self, name: str, value: float, **labels: Any) -> None:
        """Set a gauge to ``value``."""
        number = self._finite_number(value, allow_negative=True)
        with self._lock:
            self._get_locked(name, "gauge", labels).value = number

    def observe(self, name: str, value: float, **labels: Any) -> None:
        """Record one histogram observation and update its bucket counts."""
        number = self._finite_number(value, allow_negative=False)
        with self._lock:
            series = self._get_locked(name, "histogram", labels)
            series.count += 1
            series.total += number
            series.minimum = number if series.minimum is None else min(series.minimum, number)
            series.maximum = number if series.maximum is None else max(series.maximum, number)
            # Prometheus buckets are CUMULATIVE: an observation belongs to
            # every le boundary >= value, not just the first matching band.
            for index, boundary in enumerate(HISTOGRAM_BUCKETS_MS):
                if number <= boundary:
                    series.buckets[index] += 1
            series.buckets[-1] += 1  # +Inf total (every observation)

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Return a deterministic, JSON-ready copy of every recorded series."""
        with self._lock:
            result: dict[str, list[dict[str, Any]]] = {}
            for name in sorted(self._series):
                kind = self.metric_type(name)
                entries: list[dict[str, Any]] = []
                for key in sorted(self._series[name]):
                    labels = dict(key)
                    series = self._series[name][key]
                    if kind == "histogram":
                        buckets = {
                            (f"{boundary:g}" if boundary != float("inf") else "+Inf"): count
                            for boundary, count in zip(
                                (*HISTOGRAM_BUCKETS_MS, float("inf")), series.buckets, strict=False
                            )
                        }
                        entries.append(
                            {
                                "labels": labels,
                                "count": series.count,
                                "sum": series.total,
                                "min": series.minimum,
                                "max": series.maximum,
                                "buckets": buckets,
                            }
                        )
                    else:
                        entries.append({"labels": labels, "value": series.value})
                result[name] = entries
            return result

    def reset(self) -> None:
        """Drop all recorded values (used to isolate tests)."""
        with self._lock:
            self._series.clear()


registry = MetricRegistry()


def inc(name: str, amount: float = 1, **labels: Any) -> None:
    registry.inc(name, amount, **labels)


def set_gauge(name: str, value: float, **labels: Any) -> None:
    registry.set(name, value, **labels)


def observe(name: str, value: float, **labels: Any) -> None:
    registry.observe(name, value, **labels)


def snapshot() -> dict[str, list[dict[str, Any]]]:
    return registry.snapshot()


def reset() -> None:
    registry.reset()


# ---------------------------------------------------------------------------
# Prometheus-style text rendering (no third-party dependency)
# ---------------------------------------------------------------------------


def _format_labels(labels: Mapping[str, Any]) -> str:
    if not labels:
        return ""
    parts = []
    for name in sorted(labels):
        value = str(labels[name]).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        parts.append(f'{name}="{value}"')
    return "{" + ",".join(parts) + "}"


def _format_number(value: float) -> str:
    number = float(value)
    return str(int(number)) if number.is_integer() else repr(number)


def render_prometheus(data: Mapping[str, Any] | None = None) -> str:
    """Render a snapshot as Prometheus text exposition (version 0.0.4 style).

    ``le`` is the only extra label emitted, and only for histogram buckets; it
    is generated here rather than stored on a series.
    """
    snap = registry.snapshot() if data is None else data
    lines = ["# Hotel RAG in-process metrics; process-local, no external collector."]
    for name in sorted(snap):
        kind = METRIC_TYPES.get(name, "untyped")
        lines.append(f"# HELP {name} In-process {kind}; see docs/OBSERVABILITY.md")
        lines.append(f"# TYPE {name} {kind}")
        for entry in snap[name]:
            labels = entry.get("labels", {})
            suffix = _format_labels(labels)
            if kind == "histogram":
                for boundary, count in entry.get("buckets", {}).items():
                    bucket_labels = dict(labels)
                    bucket_labels["le"] = boundary
                    lines.append(f"{name}_bucket{_format_labels(bucket_labels)} {count}")
                lines.append(f"{name}_sum{suffix} {_format_number(entry['sum'])}")
                lines.append(f"{name}_count{suffix} {entry['count']}")
            else:
                lines.append(f"{name}{suffix} {_format_number(entry['value'])}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Structured JSON logging and slow-request detection
# ---------------------------------------------------------------------------


def _redact_secrets(text: str) -> str:
    """Best-effort removal of credential-looking substrings."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def _safe_message(record: logging.LogRecord) -> str | None:
    """Return a bounded, collapsed, redacted message (never exc_info text)."""
    try:
        text = " ".join(str(record.getMessage()).split())
    except Exception:
        return None
    text = _redact_secrets(text)[:MAX_MESSAGE_LENGTH]
    return text or None


def _safe_extra_value(value: object, max_length: int = MAX_EXTRA_VALUE_LENGTH) -> Any:
    """Keep only scalar, bounded values with safe characters; drop containers."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        return value if math.isfinite(number) else None
    if isinstance(value, str):
        text = " ".join(value.split())
        if not text:
            return None
        # Redact first, then force every remaining character into the same
        # allowlist used by metric labels, and finally bound the length.
        text = _UNSAFE_EXTRA_CHAR_RE.sub("_", _redact_secrets(text))
        return text[:max_length] or None
    return None


def _active_request_id(record: logging.LogRecord) -> str | None:
    """Prefer an explicit id, then read main's contextvar with a late import."""
    explicit = getattr(record, "request_id", None)
    if isinstance(explicit, str) and explicit and explicit != "-":
        return safe_label_value(explicit, 64)
    try:
        from main import request_id_var  # late import: main imports this module
    except ImportError:
        return None
    return request_id_var.get() or None


class JsonLogFormatter(logging.Formatter):
    """Render a record as one JSON object with allowlisted fields only.

    Non-audit records carry a bounded, heuristically redacted ``message``
    derived from ``record.getMessage()``. Audit records (``audit`` logger) are
    different: their message is a pre-serialized JSON object emitted by
    ``abuse.audit_action``, so only the documented audit fields are copied out
    of it; unknown keys and free text are never emitted. Exception messages and
    tracebacks are never serialized in either case — only ``exception_type``.
    """

    @staticmethod
    def _audit_fields(record: logging.LogRecord) -> dict[str, Any] | None:
        """Copy only documented fields from a pre-serialized audit message."""
        try:
            parsed = json.loads(record.getMessage())
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        fields: dict[str, Any] = {}
        for name, value in parsed.items():
            key = "ts" if name == "timestamp" else name
            if key not in AUDIT_MESSAGE_FIELDS:
                continue
            if key == "ts":
                safe = (
                    value
                    if isinstance(value, str) and _AUDIT_TIMESTAMP_RE.fullmatch(value)
                    else None
                )
            else:
                safe = safe_label_value(value)
            if safe is not None:
                fields[key] = safe
        return fields

    def format(self, record: logging.LogRecord) -> str:
        is_audit = record.name == "audit" or record.name.startswith("audit.")
        event = safe_label_value(getattr(record, "event", None), MAX_EVENT_LENGTH) or "log"
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "event": event,
            "request_id": _active_request_id(record),
            "trace_id": safe_label_value(trace_id_var.get(), 64),
        }
        if is_audit:
            audit_fields = self._audit_fields(record)
            if audit_fields:
                payload.update(audit_fields)
        else:
            message = _safe_message(record)
            if message is not None:
                payload["message"] = message
            for name in sorted(SAFE_EXTRA_FIELDS):
                if name == "event":
                    continue
                value = _safe_extra_value(getattr(record, name, None))
                if value is not None:
                    payload[name] = value
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception_type"] = safe_label_value(
                record.exc_info[0].__name__, MAX_EVENT_LENGTH
            )
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def attach_json_formatter(target: logging.Logger | None = None) -> None:
    """Switch an existing logger's handlers to :class:`JsonLogFormatter`.

    Called from ``main.py`` when ``OBSERVABILITY_LOG_JSON`` is enabled. Other
    handlers (for example a test capture handler) are left untouched.
    """
    logger = target if target is not None else logging.getLogger()
    formatter = JsonLogFormatter()
    for handler in logger.handlers:
        if not isinstance(handler.formatter, JsonLogFormatter):
            handler.setFormatter(formatter)


def log_event(
    event: str,
    level: int = logging.INFO,
    *,
    logger_name: str = "observability",
    **fields: Any,
) -> None:
    """Emit one structured event with only allowlisted extra fields."""
    safe_event = safe_label_value(event, MAX_EVENT_LENGTH)
    if safe_event is None:
        raise ValueError("event must be a short, safe identifier")
    extra: dict[str, Any] = {"event": safe_event}
    for name, value in fields.items():
        if name not in SAFE_EXTRA_FIELDS | {"request_id"}:
            continue
        safe = _safe_extra_value(value)
        if safe is not None:
            extra[name] = safe
    logging.getLogger(logger_name).log(level, safe_event, extra=extra)


def slow_request(
    duration_ms: float,
    *,
    method: str = "",
    path: str = "",
    status: object = "",
    request_id: str | None = None,
    threshold_ms: int | None = None,
) -> bool:
    """Log a structured warning when a request exceeds the configured budget.

    Returns ``True`` when a warning was emitted. A threshold of ``0`` disables
    the warning entirely. Only scalar, allowlisted fields are passed to the
    logger; the duration is the measured ``perf_counter`` delta in milliseconds.
    """
    threshold = settings.observability_slow_request_ms if threshold_ms is None else threshold_ms
    if threshold <= 0 or not math.isfinite(float(duration_ms)):
        return False
    if duration_ms <= threshold:
        return False
    log_event(
        "slow_request",
        logging.WARNING,
        duration_ms=round(float(duration_ms), 3),
        method=method,
        path=path,
        status=status,
        request_id=request_id,
    )
    return True


# Small alias used by the timing middleware to avoid reimporting time there.
steady_clock = time.perf_counter
