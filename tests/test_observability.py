"""Contract tests for the stdlib-only observability signals.

The HTTP tests drive ``main.app`` with ``TestClient`` (no lifespan, no database,
no Ollama). The registry and formatter tests use fresh instances so they do not
depend on process-wide state. No custom pytest markers are used.
"""

import json
import logging
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import analytics
import config

# main.py reconfigures the root logger's formatter at import time. Snapshot it
# before that import so the module-scoped fixture below can restore the original
# handlers and formatters for every other test module.
_ROOT_LOGGER = logging.getLogger()
_PRE_MAIN_HANDLERS = tuple(_ROOT_LOGGER.handlers)
_PRE_MAIN_FORMATTERS = tuple(
    (handler, handler.formatter) for handler in _PRE_MAIN_HANDLERS
)

import main  # noqa: E402  (deliberate import order; see above)
import observability  # noqa: E402

from observability import JsonLogFormatter, MetricRegistry  # noqa: E402

_API = config.settings.api_prefix
_TRACE_RE = re.compile(r"^[0-9a-f]{32}$")


@pytest.fixture(scope="module", autouse=True)
def restore_root_logging_after_module():
    """Undo main.py's import-time root logger reconfiguration for other modules."""
    root = logging.getLogger()
    yield
    for handler in list(root.handlers):
        if handler not in _PRE_MAIN_HANDLERS:
            root.removeHandler(handler)
    for handler in _PRE_MAIN_HANDLERS:
        if handler not in root.handlers:
            root.addHandler(handler)
    for handler, formatter in _PRE_MAIN_FORMATTERS:
        handler.setFormatter(formatter)


@pytest.fixture(autouse=True)
def reset_signals():
    """Keep metrics, contextvars and root logging isolated per test."""
    observability.reset()
    request_token = main.request_id_var.set("")
    trace_token = observability.trace_id_var.set("")
    root = logging.getLogger()
    saved_handlers = tuple(root.handlers)
    saved_formatters = tuple((handler, handler.formatter) for handler in saved_handlers)
    try:
        yield
    finally:
        observability.trace_id_var.reset(trace_token)
        main.request_id_var.reset(request_token)
        observability.reset()
        for handler in list(root.handlers):
            if handler not in saved_handlers:
                root.removeHandler(handler)
        for handler in saved_handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        for handler, formatter in saved_formatters:
            handler.setFormatter(formatter)


@pytest.fixture
def client() -> TestClient:
    return TestClient(main.app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# Metric registry
# ---------------------------------------------------------------------------


def test_registry_counts_gauges_and_histograms() -> None:
    registry = MetricRegistry()
    labels = {"method": "GET", "path": "/api/v1/health", "status": "200"}
    registry.inc("http_requests_total", 2, **labels)
    registry.inc("http_requests_total", **labels)
    registry.set("cache_entries", 7)
    registry.observe("http_request_duration_ms", 12.0, **labels)
    registry.observe("http_request_duration_ms", 1200.0, **labels)

    snapshot = registry.snapshot()

    assert snapshot["http_requests_total"] == [{"labels": labels, "value": 3.0}]
    assert snapshot["cache_entries"] == [{"labels": {}, "value": 7.0}]
    histogram = snapshot["http_request_duration_ms"][0]
    assert histogram["labels"] == labels
    assert histogram["count"] == 2
    assert histogram["sum"] == 1212.0
    assert histogram["min"] == 12.0
    assert histogram["max"] == 1200.0
    assert histogram["buckets"]["25"] == 1
    assert histogram["buckets"]["2500"] == 1
    assert histogram["buckets"]["+Inf"] == 2

    registry.reset()
    assert registry.snapshot() == {}


def test_registry_rejects_unlisted_metrics_and_unsafe_labels() -> None:
    registry = MetricRegistry()

    with pytest.raises(ValueError):
        registry.inc("not_an_allowlisted_metric")
    with pytest.raises(ValueError):
        registry.set("http_requests_total", 1)  # counter is not a gauge
    with pytest.raises(ValueError):
        registry.inc("http_requests_total", question="password=hunter2")
    with pytest.raises(ValueError):
        registry.inc("http_requests_total", path="/api/v1/ask?question=secret")
    with pytest.raises(ValueError):
        registry.inc("http_requests_total", status="200\npassword=secret")
    with pytest.raises(ValueError):
        registry.observe("http_request_duration_ms", float("nan"))


def test_render_prometheus_emits_help_type_and_bucket_lines() -> None:
    registry = MetricRegistry()
    labels = {"method": "GET", "path": "/api/v1/health/live", "status": "200"}
    registry.inc("http_requests_total", **labels)
    registry.observe("http_request_duration_ms", 8.0, **labels)

    text = observability.render_prometheus(registry.snapshot())

    assert "# TYPE http_requests_total counter" in text
    assert '# HELP http_requests_total In-process counter' in text
    assert 'http_requests_total{method="GET",path="/api/v1/health/live",status="200"} 1' in text
    assert "# TYPE http_request_duration_ms histogram" in text
    assert 'http_request_duration_ms_bucket{le="25",method="GET"' in text
    assert 'le="+Inf",method="GET",path="/api/v1/health/live",status="200"} 1' in text
    assert 'http_request_duration_ms_count{method="GET",path="/api/v1/health/live",' in text


def test_path_template_never_exposes_raw_url() -> None:
    class _Route:
        path = "/api/v1/sessions/{session_id}"

    scope = {"route": _Route(), "path": "/api/v1/sessions/guest-secret"}
    assert observability.path_template(scope) == "/api/v1/sessions/{session_id}"
    assert observability.path_template({"path": "/api/v1/sessions/guest-secret"}) == (
        observability.UNMATCHED_PATH
    )


# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------


def _record(message: str, args: tuple = (), **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("test", logging.INFO, __file__, 1, message, args, None)
    for name, value in extra.items():
        setattr(record, name, value)
    return record


def test_json_formatter_injects_correlation_and_redacts_message_secrets() -> None:
    trace_token = observability.trace_id_var.set("a" * 32)
    request_token = main.request_id_var.set("b" * 32)
    try:
        record = _record(
            "password=%s comment=%s",
            ("hunter2", "private note"),
            event="test_event",
            method="POST",
            path="/api/v1/ask",
            status=422,
        )
        line = JsonLogFormatter().format(record)
    finally:
        observability.trace_id_var.reset(trace_token)
        main.request_id_var.reset(request_token)

    event = json.loads(line)
    assert event["event"] == "test_event"
    assert event["level"] == "INFO"
    assert event["logger"] == "test"
    assert event["request_id"] == "b" * 32
    assert event["trace_id"] == "a" * 32
    assert event["path"] == "/api/v1/ask"
    assert event["status"] == 422
    assert event["ts"].endswith("Z")
    assert event["message"] == "[REDACTED] comment=private note"
    assert "hunter2" not in line
    assert "password" not in line


def test_json_formatter_reports_exception_type_without_exception_text() -> None:
    try:
        raise RuntimeError("SUPER_SECRET_EXCEPTION_TEXT")
    except RuntimeError:
        exc_info = sys.exc_info()

    record = _record("failure", event="failure", exc_info=exc_info)
    event = json.loads(JsonLogFormatter().format(record))

    assert event["exception_type"] == "RuntimeError"
    assert event["message"] == "failure"
    assert "SUPER_SECRET_EXCEPTION_TEXT" not in json.dumps(event)
    assert "Traceback" not in json.dumps(event)


def test_json_formatter_prefers_explicit_request_id() -> None:
    record = _record("x", event="x", request_id="c" * 32)
    assert json.loads(JsonLogFormatter().format(record))["request_id"] == "c" * 32
    record = _record("x", event="x", request_id="-")
    assert json.loads(JsonLogFormatter().format(record))["request_id"] is None


def test_json_formatter_preserves_allowlisted_audit_fields() -> None:
    audit_event = {
        "event": "audit",
        "timestamp": "2026-11-26T10:15:30.123Z",
        "action": "rollback",
        "caller_hash": "a" * 64,
        "request_id": "b" * 32,
        "outcome": "success",
        "target_id": "imp-7f3a",
        "password": "hunter2",  # unknown key must be dropped
    }
    record = _record(json.dumps(audit_event))
    record.name = "audit"
    event = json.loads(JsonLogFormatter().format(record))

    assert event["event"] == "audit"
    assert event["ts"] == "2026-11-26T10:15:30.123Z"
    assert event["action"] == "rollback"
    assert event["outcome"] == "success"
    assert event["target_id"] == "imp-7f3a"
    assert event["caller_hash"] == "a" * 64
    assert event["request_id"] == "b" * 32
    assert "password" not in event
    assert "hunter2" not in json.dumps(event)
    assert "message" not in event


def test_json_formatter_drops_malformed_audit_free_text() -> None:
    record = _record("password=hunter2")
    record.name = "audit.subsystem"
    line = JsonLogFormatter().format(record)
    event = json.loads(line)

    assert event["event"] == "log"
    assert "message" not in event
    assert "hunter2" not in line


def test_json_formatter_sanitizes_and_redacts_message() -> None:
    record = _record(
        "CSV import failed password=hunter2 Authorization: Bearer abc.def "
        "token=xyz\nnext line"
    )
    line = JsonLogFormatter().format(record)
    event = json.loads(line)

    assert "\n" not in line
    assert event["message"] == "CSV import failed [REDACTED] [REDACTED] [REDACTED] next line"
    for secret in ("hunter2", "abc.def", "xyz"):
        assert secret not in line
    assert "exception_type" not in event


def test_json_formatter_sanitizes_extra_values() -> None:
    record = _record("x", event="x", path="password=hunter2/next\nline")
    event = json.loads(JsonLogFormatter().format(record))

    assert "\n" not in event["path"]
    assert "hunter2" not in event["path"]
    assert len(event["path"]) <= observability.MAX_EXTRA_VALUE_LENGTH


# ---------------------------------------------------------------------------
# Trace ids and slow requests
# ---------------------------------------------------------------------------


def test_trace_id_helpers_validate_and_propagate() -> None:
    assert observability.parse_trace_id("  ABCDEF0123456789 ") == "abcdef0123456789"
    assert observability.parse_trace_id("not-a-trace-id!") is None
    assert observability.parse_trace_id(None) is None
    assert _TRACE_RE.fullmatch(observability.new_trace_id())
    assert observability.trace_id_from_headers({"x-trace-id": "A" * 32}) == "a" * 32
    assert observability.trace_id_from_headers({"X-Trace-ID": "bad id!"}) != "bad id!"
    assert _TRACE_RE.fullmatch(
        observability.trace_id_from_headers({"X-Trace-ID": "bad id!"})
    )

    token = observability.trace_id_var.set("d" * 32)
    try:
        assert observability.trace_id_var.get() == "d" * 32
    finally:
        observability.trace_id_var.reset(token)
    assert observability.trace_id_var.get() == ""


def test_slow_request_only_logs_above_threshold(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="observability")
    assert observability.slow_request(50, threshold_ms=100) is False
    assert observability.slow_request(5000, threshold_ms=0) is False
    assert [r for r in caplog.records if getattr(r, "event", None) == "slow_request"] == []

    emitted = observability.slow_request(
        250,
        threshold_ms=100,
        method="POST",
        path="/api/v1/analytics",
        status="200",
        request_id="e" * 32,
    )
    assert emitted is True
    records = [r for r in caplog.records if getattr(r, "event", None) == "slow_request"]
    assert len(records) == 1
    event = json.loads(JsonLogFormatter().format(records[0]))
    assert event["event"] == "slow_request"
    assert event["duration_ms"] == 250.0
    assert event["request_id"] == "e" * 32
    assert event["path"] == "/api/v1/analytics"

    monkeypatch.setattr(config.settings, "observability_slow_request_ms", 10)
    assert observability.slow_request(20) is True
    assert len([r for r in caplog.records if getattr(r, "event", None) == "slow_request"]) == 2


# ---------------------------------------------------------------------------
# HTTP endpoints and correlation
# ---------------------------------------------------------------------------


def test_metrics_endpoint_serves_prometheus_text(client: TestClient) -> None:
    client.get(f"{_API}/health/live")
    response = client.get(f"{_API}/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# TYPE http_requests_total counter" in response.text
    assert "# TYPE http_request_duration_ms histogram" in response.text
    assert 'http_requests_total{method="GET",path="/health/live",status="200"}' in (
        response.text
    )
    assert "cache_hits_total" in response.text
    assert "cache_misses_total" in response.text
    assert client.get("/metrics").status_code == 200


def test_status_endpoint_reports_correlation_ids(client: TestClient) -> None:
    trace = "f" * 32
    response = client.get("/observability/status", headers={"X-Trace-ID": trace})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["metrics_enabled"] is True
    assert body["log_json"] == config.settings.observability_log_json
    assert body["slow_request_ms"] == config.settings.observability_slow_request_ms
    assert _TRACE_RE.fullmatch(body["request_id"])
    assert body["trace_id"] == trace
    assert response.headers["X-Trace-ID"] == trace
    assert "http_requests_total" in body["metric_names"]
    assert body["series_count"] >= 1
    assert client.get(f"{_API}/observability/status").status_code == 200


def test_error_response_keeps_trace_id_distinct_from_request_id(
    client: TestClient,
) -> None:
    trace = "1" * 32
    response = client.post(f"{_API}/ask", json={}, headers={"X-Trace-ID": trace})

    assert response.status_code == 422
    assert response.headers["X-Trace-ID"] == trace
    assert response.headers["X-Request-ID"] != trace
    assert response.json()["request_id"] == response.headers["X-Request-ID"]


def test_unhandled_error_response_carries_trace_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _explode(*args, **kwargs):
        raise RuntimeError("SUPER_SECRET_CONNECTION_STRING")

    monkeypatch.setattr(analytics.pd, "read_sql", _explode)
    trace = "2" * 32

    response = client.post(f"{_API}/analytics", headers={"X-Trace-ID": trace})

    assert response.status_code == 500
    assert response.headers["X-Trace-ID"] == trace
    assert "SUPER_SECRET_CONNECTION_STRING" not in response.text


# ---------------------------------------------------------------------------
# Documentation contract
# ---------------------------------------------------------------------------


def test_observability_docs_and_dashboard_example_are_complete() -> None:
    root = Path(__file__).resolve().parent.parent
    doc = (root / "docs" / "OBSERVABILITY.md").read_text(encoding="utf-8")
    alerts = (root / "docs" / "alerts.md").read_text(encoding="utf-8")
    dashboard = json.loads(
        (root / "docs" / "observability" / "dashboard.example.json").read_text(
            encoding="utf-8"
        )
    )

    for token in (
        "http_requests_total",
        "http_request_duration_ms",
        "X-Trace-ID",
        "slow_request",
        "Not implemented",
        "external collector",
        "distributed tracing",
        "persistent dashboards",
    ):
        assert token in doc, token
    for token in (
        "PROPOSED",
        "human sign-off",
        "error rate",
        "p95",
        "readiness",
        "dead-letter",
        "cache hit",
    ):
        assert token in alerts, token
    assert dashboard["panels"]
    assert dashboard["not_implemented"]
