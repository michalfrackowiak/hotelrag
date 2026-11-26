"""Self-contained background job primitives: queue, runner, retries and dead letters.

STATUS: FOUNDATION ONLY — ADR-0005 (durable background jobs) is **not signed off**.
This module deliberately has no broker, no configuration reads and no framework
imports. It is a small, testable boundary that call sites can adopt before a
broker/worker deployment decision is made. See ``docs/BACKGROUND_JOBS.md``.

Safety rules embedded here:

* No log records are emitted at all. Payloads, results and exception messages
  therefore cannot leak into logs through this module. Handlers must apply the
  same rule (see the handler contract in the docs).
* Errors are reduced to a small allowlist of fixed categories before storage;
  ``str(exception)`` is never read.
* Payloads are JSON-normalized and size-bounded; results are small and
  truncated. Callers must still avoid putting secrets or personal data in a
  payload until ADR-0005 settles ownership and retention.
"""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

# --- Limits and fixed, safe categories ---------------------------------------

DEFAULT_MAX_JOBS = 1000
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_BACKOFF_SECONDS = 300.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.25
DEFAULT_JOIN_TIMEOUT_SECONDS = 5.0

MAX_IDEMPOTENCY_KEY_LENGTH = 200
MAX_PAYLOAD_BYTES = 5 * 1024 * 1024
MAX_PAYLOAD_DEPTH = 8
MAX_PAYLOAD_ITEMS = 1000
MAX_RESULT_DEPTH = 3
MAX_RESULT_ITEMS = 32
MAX_RESULT_STRING_LENGTH = 256

ERROR_HANDLER_FAILED = "handler_failed"
ERROR_INVALID_PAYLOAD = "invalid_payload"
ERROR_TIMEOUT = "timeout"
ERROR_UNAVAILABLE = "unavailable"
ERROR_NO_HANDLER = "no_handler"

SAFE_ERRORS = frozenset(
    {
        ERROR_HANDLER_FAILED,
        ERROR_INVALID_PAYLOAD,
        ERROR_TIMEOUT,
        ERROR_UNAVAILABLE,
        ERROR_NO_HANDLER,
    }
)

# Exception *types* only. The message of an exception is never inspected.
_EXCEPTION_RULES: tuple[tuple[type[BaseException], str], ...] = (
    (TimeoutError, ERROR_TIMEOUT),
    (ConnectionError, ERROR_UNAVAILABLE),
    (ValueError, ERROR_INVALID_PAYLOAD),
    (TypeError, ERROR_INVALID_PAYLOAD),
)


def sanitize_error(value: object) -> str:
    """Map an error to a fixed category; never return caller/exception text.

    Strings are accepted only when they are already one of ``SAFE_ERRORS``.
    Exceptions are classified by type through an allowlist. Anything else
    becomes ``handler_failed``.
    """
    if isinstance(value, str):
        return value if value in SAFE_ERRORS else ERROR_HANDLER_FAILED
    if isinstance(value, BaseException):
        for exception_type, category in _EXCEPTION_RULES:
            if isinstance(value, exception_type):
                return category
    return ERROR_HANDLER_FAILED


# --- Enums and record ---------------------------------------------------------


class JobStatus(StrEnum):
    """Lifecycle states; the string values are the persisted representation."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # failed but eligible for a scheduled retry
    DEAD_LETTER = "dead_letter"


class JobKind(StrEnum):
    """The four operations covered by the Phase 4 roadmap item."""

    IMPORT = "import"
    NOTIFICATION = "notification"
    INDEX = "index"
    REPORT = "report"


def _bounded_int(value: object, default: int, maximum: int = 1_000_000) -> int:
    """Coerce a stored number to a bounded non-negative int."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if not math.isfinite(float(value)):
        return default
    return max(0, min(int(value), maximum))


def _bounded_float(value: object, default: float = 0.0) -> float:
    """Coerce a stored timestamp to a finite float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    return number if math.isfinite(number) else default


def _json_safe(
    value: Any, *, max_depth: int, max_items: int, max_string: int | None
) -> Any:
    """Recursively reduce ``value`` to JSON-safe, bounded data."""
    if isinstance(value, str):
        return value if max_string is None else value[:max_string]
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if max_depth <= 0:
        return None
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if len(result) >= max_items:
                break
            if isinstance(key, str):
                result[key] = _json_safe(
                    item,
                    max_depth=max_depth - 1,
                    max_items=max_items,
                    max_string=max_string,
                )
        return result
    if isinstance(value, (list, tuple)):
        return [
            _json_safe(
                item,
                max_depth=max_depth - 1,
                max_items=max_items,
                max_string=max_string,
            )
            for item in list(value)[:max_items]
        ]
    return None


def _safe_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize a payload, rejecting non-mappings and oversized data."""
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    normalized = _json_safe(
        payload, max_depth=MAX_PAYLOAD_DEPTH, max_items=MAX_PAYLOAD_ITEMS, max_string=None
    )
    if not isinstance(normalized, dict):
        return {}
    try:
        size = len(
            json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
    except (TypeError, ValueError):  # pragma: no cover - _json_safe already guards
        raise TypeError("payload must be JSON-serializable") from None
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError("payload exceeds the maximum allowed size")
    return normalized


def _safe_result(result: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep only a small, JSON-safe summary of a handler result."""
    if not isinstance(result, Mapping):
        return {}
    normalized = _json_safe(
        result,
        max_depth=MAX_RESULT_DEPTH,
        max_items=MAX_RESULT_ITEMS,
        max_string=MAX_RESULT_STRING_LENGTH,
    )
    return normalized if isinstance(normalized, dict) else {}


@dataclass
class Job:
    """One persisted unit of deferred work.

    Timestamps (``created_at``, ``updated_at``, ``run_after``) are epoch seconds
    from the queue's injected clock, which keeps backoff tests deterministic.
    """

    id: str
    kind: JobKind
    idempotency_key: str
    payload: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    created_at: float = 0.0
    updated_at: float = 0.0
    status: JobStatus = JobStatus.QUEUED
    error: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    run_after: float = 0.0

    @property
    def is_terminal(self) -> bool:
        """True once a job is succeeded or dead-lettered."""
        return self.status in (JobStatus.SUCCEEDED, JobStatus.DEAD_LETTER)

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-safe persistence representation of this job."""
        return {
            "id": self.id,
            "kind": self.kind.value,
            "idempotency_key": self.idempotency_key,
            "payload": copy.deepcopy(self.payload),
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status.value,
            "error": self.error,
            "result": copy.deepcopy(self.result),
            "run_after": self.run_after,
        }

    @classmethod
    def from_dict(cls, data: object) -> Job | None:
        """Parse one stored job, rejecting or sanitizing anything malformed."""
        if not isinstance(data, dict):
            return None
        job_id = data.get("id")
        key = data.get("idempotency_key")
        if not isinstance(job_id, str) or not job_id:
            return None
        try:
            kind = JobKind(str(data.get("kind", "")))
            status = JobStatus(str(data.get("status", "")))
            payload = _safe_payload(data.get("payload"))
        except (ValueError, TypeError):
            return None
        return cls(
            id=job_id,
            kind=kind,
            idempotency_key=(key.strip()[:MAX_IDEMPOTENCY_KEY_LENGTH] or job_id)
            if isinstance(key, str)
            else job_id,
            payload=payload,
            attempts=_bounded_int(data.get("attempts"), 0),
            max_attempts=max(1, _bounded_int(data.get("max_attempts"), DEFAULT_MAX_ATTEMPTS)),
            created_at=_bounded_float(data.get("created_at")),
            updated_at=_bounded_float(data.get("updated_at")),
            status=status,
            error=sanitize_error(data.get("error")),
            result=_safe_result(data.get("result")),
            run_after=_bounded_float(data.get("run_after")),
        )


# --- Queue --------------------------------------------------------------------


class JobQueueFullError(RuntimeError):
    """No terminal job can be evicted, so the new job was not enqueued."""


class JobQueue:
    """Thread-safe, bounded queue with retries and optional JSON persistence.

    The queue owns all state transitions. Handlers run outside the lock, so a
    slow handler never blocks enqueues. All returned jobs are deep copies; a
    caller cannot mutate queue state through them.
    """

    def __init__(
        self,
        *,
        max_size: int = DEFAULT_MAX_JOBS,
        persistence_path: str | Path | None = None,
        clock: Callable[[], float] = time.time,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
    ) -> None:
        self.max_size = max(1, int(max_size))
        self.max_backoff_seconds = max(0.0, float(max_backoff_seconds))
        self._clock = clock
        self._persistence_path = (
            Path(persistence_path) if persistence_path is not None else None
        )
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._by_key: dict[str, str] = {}  # idempotency key -> job id (non-terminal)
        if self._persistence_path is not None:
            self._load_locked()

    # -- Persistence internals -------------------------------------------------

    def _load_locked(self) -> None:
        """Load a JSON snapshot; any read/parse/shape error starts empty."""
        path = self._persistence_path
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, TypeError, ValueError):
            return
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or not isinstance(data.get("jobs"), list)
        ):
            return
        for entry in data["jobs"]:
            job = Job.from_dict(entry)
            if job is None:
                continue
            if job.status is JobStatus.RUNNING:
                # No worker owns a claimed job after a restart: requeue it for
                # at-least-once delivery instead of stranding it forever.
                job.status = JobStatus.QUEUED
                job.updated_at = self._clock()
            self._jobs[job.id] = job
            if not job.is_terminal:
                self._by_key.setdefault(job.idempotency_key, job.id)
        # Re-apply the size bound to untrusted input.
        while len(self._jobs) > self.max_size:
            victim = next(
                (jid for jid, job in self._jobs.items() if job.is_terminal), None
            )
            if victim is None:
                victim = next(iter(self._jobs))
            self._forget_locked(victim)

    def _save_locked(self) -> None:
        """Atomically replace the snapshot file; storage errors are non-fatal."""
        path = self._persistence_path
        if path is None:
            return
        temporary: str | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
            )
            os.close(descriptor)
            snapshot = {
                "version": 1,
                "jobs": [job.to_dict() for job in self._jobs.values()],
            }
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(
                    snapshot,
                    handle,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        except (OSError, TypeError, ValueError):
            # Never let persistence failures break a state transition, and
            # never log paths, payloads or exception text.
            pass
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    # -- State helpers ---------------------------------------------------------

    def _forget_locked(self, job_id: str) -> None:
        """Remove a job and its idempotency index entry; caller holds the lock."""
        job = self._jobs.pop(job_id, None)
        if job is not None and self._by_key.get(job.idempotency_key) == job_id:
            del self._by_key[job.idempotency_key]

    def _release_key_locked(self, job: Job) -> None:
        """Free a key once its job becomes terminal."""
        if self._by_key.get(job.idempotency_key) == job.id:
            del self._by_key[job.idempotency_key]

    def _evict_locked(self) -> None:
        """Evict terminal jobs in FIFO order until the queue fits."""
        while len(self._jobs) > self.max_size:
            victim = next(
                (jid for jid, job in self._jobs.items() if job.is_terminal), None
            )
            if victim is None:
                return
            self._forget_locked(victim)

    def _backoff_seconds(self, attempts: int) -> float:
        """Exponential delay: 2 ** attempts seconds, capped."""
        exponent = min(max(1, int(attempts)), 32)
        return min(float(2**exponent), self.max_backoff_seconds)

    # -- Public API ------------------------------------------------------------

    def enqueue(
        self,
        kind: JobKind | str,
        payload: Mapping[str, Any] | None,
        idempotency_key: str,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        *,
        run_after: float | None = None,
    ) -> Job:
        """Add a job, or return the existing non-terminal job for the same key.

        Succeeded and dead-lettered jobs are terminal: enqueuing the same key
        again creates a fresh job. Raises ``ValueError`` for invalid keys or
        attempt counts and ``JobQueueFullError`` when the bound cannot be
        satisfied without evicting live work.
        """
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        key = idempotency_key.strip()[:MAX_IDEMPOTENCY_KEY_LENGTH]
        normalized_kind = JobKind(str(kind))
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            raise ValueError("max_attempts must be an integer")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        safe_payload = _safe_payload(payload)
        scheduled = self._clock() if run_after is None else float(run_after)
        if not math.isfinite(scheduled):
            raise ValueError("run_after must be a finite timestamp")

        with self._lock:
            existing_id = self._by_key.get(key)
            if existing_id is not None:
                existing = self._jobs.get(existing_id)
                if existing is not None and not existing.is_terminal:
                    return copy.deepcopy(existing)
                self._by_key.pop(key, None)

            live = sum(1 for job in self._jobs.values() if not job.is_terminal)
            if live >= self.max_size:
                raise JobQueueFullError("job queue is full of non-terminal work")

            now = self._clock()
            job = Job(
                id=uuid4().hex,
                kind=normalized_kind,
                idempotency_key=key,
                payload=safe_payload,
                max_attempts=max_attempts,
                created_at=now,
                updated_at=now,
                run_after=scheduled,
            )
            self._jobs[job.id] = job
            self._by_key[key] = job.id
            self._evict_locked()
            self._save_locked()
            return copy.deepcopy(job)

    def claim(self, now: float | None = None, *, limit: int | None = 1) -> list[Job]:
        """Atomically mark due jobs as running and return copies of them.

        ``limit=None`` claims every due job; the default claims one at a time.
        Queued and retry-waiting (``failed``) jobs are eligible once
        ``run_after`` has passed.
        """
        current = self._clock() if now is None else float(now)
        if limit is not None and limit <= 0:
            return []
        claimed: list[Job] = []
        with self._lock:
            for job in self._jobs.values():
                if limit is not None and len(claimed) >= limit:
                    break
                if job.status not in (JobStatus.QUEUED, JobStatus.FAILED):
                    continue
                if job.run_after > current:
                    continue
                job.status = JobStatus.RUNNING
                job.attempts += 1
                job.updated_at = current
                claimed.append(copy.deepcopy(job))
            if claimed:
                self._save_locked()
        return claimed

    def succeed(self, job_id: str, result: Mapping[str, Any] | None) -> Job | None:
        """Complete a running job with a small, sanitized result."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.RUNNING:
                return None
            job.status = JobStatus.SUCCEEDED
            job.result = _safe_result(result)
            job.error = ""
            job.updated_at = self._clock()
            self._release_key_locked(job)
            self._save_locked()
            return copy.deepcopy(job)

    def fail(
        self, job_id: str, safe_error: object, now: float | None = None
    ) -> Job | None:
        """Fail a running job: retry with backoff, or dead-letter the last try."""
        current = self._clock() if now is None else float(now)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.RUNNING:
                return None
            job.error = sanitize_error(safe_error)
            job.updated_at = current
            if job.attempts >= job.max_attempts:
                job.status = JobStatus.DEAD_LETTER
                job.run_after = current
                self._release_key_locked(job)
            else:
                job.status = JobStatus.FAILED
                job.run_after = current + self._backoff_seconds(job.attempts)
            self._save_locked()
            return copy.deepcopy(job)

    def retry_dead_letter(self, job_id: str, now: float | None = None) -> Job | None:
        """Explicit admin replay of a dead letter; resets attempts to zero.

        Returns ``None`` when the id is unknown, the job is not dead-lettered,
        or another live job already owns the same idempotency key.
        """
        current = self._clock() if now is None else float(now)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.DEAD_LETTER:
                return None
            existing_id = self._by_key.get(job.idempotency_key)
            if existing_id is not None and existing_id != job.id:
                return None
            job.status = JobStatus.QUEUED
            job.attempts = 0
            job.error = ""
            job.result = {}
            job.run_after = current
            job.updated_at = current
            self._by_key[job.idempotency_key] = job.id
            self._save_locked()
            return copy.deepcopy(job)

    def list(self, status: JobStatus | str | None = None) -> list[Job]:
        """Return copies of jobs, newest first, optionally filtered by status."""
        wanted = None if status is None else JobStatus(str(status))
        with self._lock:
            return [
                copy.deepcopy(job)
                for job in reversed(list(self._jobs.values()))
                if wanted is None or job.status == wanted
            ]

    def get(self, job_id: str) -> Job | None:
        """Return a copy of one job, or ``None`` for an unknown id."""
        with self._lock:
            job = self._jobs.get(job_id)
            return None if job is None else copy.deepcopy(job)


# --- Runner -------------------------------------------------------------------


class JobRunner:
    """Single-worker loop that applies queue retry/backoff semantics.

    Handlers are registered per kind and receive a copy of the job payload.
    They return a small JSON-safe dict or ``None``; any exception is converted
    to a fixed error category, never inspected for text.
    """

    def __init__(
        self,
        queue: JobQueue,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
        join_timeout: float = DEFAULT_JOIN_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.queue = queue
        self.poll_interval = max(0.001, float(poll_interval))
        self.join_timeout = max(0.0, float(join_timeout))
        self._clock = clock
        self._handlers: dict[JobKind, Callable[[dict[str, Any]], Any]] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        """Whether the worker thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    def register(
        self, kind: JobKind | str, handler: Callable[[dict[str, Any]], Any]
    ) -> None:
        """Bind a handler to a job kind; re-registering replaces it."""
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._handlers[JobKind(str(kind))] = handler

    def run_once(self, now: float | None = None) -> int:
        """Process at most one due job; return the number of jobs attempted."""
        current = self._clock() if now is None else float(now)
        claimed = self.queue.claim(now=current, limit=1)
        if not claimed:
            return 0
        job = claimed[0]
        handler = self._handlers.get(job.kind)
        if handler is None:
            self.queue.fail(job.id, ERROR_NO_HANDLER, now=current)
            return 1
        try:
            result = handler(dict(job.payload))
        except Exception as exc:  # noqa: BLE001 - classification never reads text
            self.queue.fail(job.id, sanitize_error(exc), now=current)
        else:
            self.queue.succeed(job.id, result)
        return 1

    def _loop(self) -> None:
        """Worker loop; a bad job must never kill the worker."""
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 - no logging of exception text
                continue

    def start(self) -> None:
        """Start the worker thread; calling twice is a safe no-op."""
        if self.is_running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="job-runner", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Signal the worker to stop and join it with a bounded timeout."""
        self._stop_event.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(timeout=self.join_timeout)
        if not thread.is_alive():
            self._thread = None
