# Background jobs (foundation)

> **Status:** foundation only. ADR-0005 is **accepted for v1 as the in-process
> boundary** (D8, 2026-11-27); the durable broker is deferred. `backend/jobs.py`
> provides a small, testable queue/runner boundary; it is **not** a selected
> broker, worker deployment, or production job service. Call-site wiring, the
> concrete broker/backend, worker topology, retention and SLO/delivery guarantees
> require volume/SLO inputs and a new/superseding D8 decision by a named owner
> before they can be enabled.

## Why this exists

Phase 4 (P1) requires imports, notifications, indexing and report generation to
become durable jobs with retries, backoff, idempotency and dead-letter handling.
Today those operations are in-process:

| Existing path | Current behaviour | Candidate job kind |
|---|---|---|
| Notification listener / debouncer in `backend/data_gen.py` | `LISTEN/NOTIFY` payloads are coalesced by `NotificationDebouncer`, then `apply_notification_batch()` calls `update_insights()` synchronously; work is lost on restart. Debouncing remains in front of the queue. | `notification` |
| Insight / FAISS index rebuild in `backend/rag.py` (`update_insights`) | Full rebuild or incremental merge under `_index_lock`, with atomic index-directory swap. Call it from a queued `index` job instead of the listener thread. | `index` |
| CSV import in `backend/imports.py` / `backend/seed.py` | Validated insert with in-memory history and rollback, run in the request path. Validation/insert logic would be invoked by an `import` job; a stable idempotency key must come from the submission, not from random UUIDs. | `import` |
| Report/export rendering in `backend/export.py` | Rendered synchronously in the request. CSV/HTML generation is a natural `report` job for scheduled or large reports. | `report` |

Administrative actions that move a job (dead-letter replay, cancellation)
should follow the allowlisted `audit_action()` contract in `backend/abuse.py`
once verified identity exists (D1) and the approved role matrix is enforced
(D2); single-tenant v1 is decided under D3.

## Lifecycle

```text
                      enqueue(key, payload)
                             |
                             v
                          [queued] <-------------+
                             |                   |
                     claim(now), attempts++      |
                             |                   |
                             v                   | retry_dead_letter(id)
                         [running]               | (explicit admin action)
                          /     \                |
       succeed(id, result)       fail(id, error) |
              |                     |            |
              v                     v            |
         [succeeded]           [failed]          |
         (terminal)          run_after = now     |
                             + 2**attempts       |
                                  |              |
                        claim(now >= run_after)   |
                                  |              |
                                  v              |
                            [running] ...        |
                                  |              |
                  attempts >= max_attempts        |
                                  |              |
                                  v              |
                             [dead_letter] -------+
                             (terminal; replay only by explicit action)
```

- `queued`: due immediately (or at an explicit `run_after` timestamp).
- `running`: claimed by a worker; `attempts` was incremented atomically at
  claim time. Only running jobs can be succeeded or failed.
- `succeeded`: terminal; holds a small result summary.
- `failed`: retryable; not claimable until `run_after`.
- `dead_letter`: terminal; only `retry_dead_letter(id)` can revive it.

Timestamps (`created_at`, `updated_at`, `run_after`) are epoch seconds from an
injectable clock, not wall-clock strings.

## Idempotency, backoff and dead letters

- `enqueue(kind, payload, idempotency_key, max_attempts)` returns the **existing
  non-terminal job** when the key is already active, so retries or duplicate
  notifications cannot create duplicate work. `succeeded` and `dead_letter`
  are terminal: enqueuing the same key afterwards creates a new job.
- `claim(now)` atomically marks due jobs `running` and increments `attempts`.
  It defaults to one job per call (`limit=None` claims all due jobs).
- `fail(id, safe_error, now)` schedules the next attempt at
  `now + min(2 ** attempts, cap)` seconds (cap defaults to 300). On the final
  attempt the job becomes `dead_letter` instead.
- `retry_dead_letter(id)` is the only replay path: it resets `attempts` to
  zero, clears the error/result and requeues the job. It is refused when
  another live job already owns the same idempotency key.
- The queue is bounded (default 1000 records). When full, terminal jobs are
  evicted in FIFO order; if all jobs are live, `enqueue` raises
  `JobQueueFullError` rather than dropping work.
- `JobQueue` uses an `RLock`; handlers run **outside** the lock so a slow job
  never blocks enqueues. Returned jobs are deep copies.

## Handler contract

```python
from jobs import JobKind, JobQueue, JobRunner

queue = JobQueue()  # in-memory by default
runner = JobRunner(queue, poll_interval=0.25)


def generate_report(payload: dict) -> dict:
    # Validate the payload; do the work; return a SMALL metadata summary.
    return {"format": "html", "row_count": 42}


runner.register(JobKind.REPORT, generate_report)
runner.start()  # start/stop are idempotent
# ... on shutdown:
runner.stop()  # bounded, graceful join
```

- A handler receives a copy of the job payload and either returns a small
  JSON-safe dict (counts, ids, status) or raises.
- Retryable and permanent failures are currently treated alike: any exception
  is classified and retried with backoff until the attempt budget is spent.
- `runner.run_once(now)` processes at most one due job without a thread; it is
  the deterministic seam used by tests and can be used by an externally managed
  worker loop.
- Handlers must preserve provenance and tenant/authorization scoping from the
  interactive path (ADR-0002/0003); a job must not bypass access control.

## Safety and errors

- `backend/jobs.py` emits **no log records**. Payloads, results and exception
  text cannot reach logs through the queue or runner. Call sites and handlers
  must apply the same rule: log fixed categories and opaque ids only.
- Errors are reduced to fixed categories before storage: `handler_failed`,
  `invalid_payload`, `timeout`, `unavailable`, `no_handler`. Only exception
  *types* are inspected, never exception messages. A raw string passed to
  `fail()` is accepted only if it is already an allowlisted category.
- Payloads are JSON-normalized and capped at 5 MiB; results are capped to a
  small dict (32 items, depth 3, 256 characters per string). Callers must not
  put secrets or personal data into payloads until ADR-0005 defines ownership,
  retention and tenant policy.

## Persistence format

Persistence is optional and off by default:

```python
queue = JobQueue(persistence_path="state/jobs.json")
```

The file is a single JSON snapshot written by atomic temp-file replacement
(`fsync` then `os.replace`):

```json
{
  "version": 1,
  "jobs": [
    {
      "id": "<opaque-id>",
      "kind": "import",
      "idempotency_key": "<opaque-key>",
      "payload": {},
      "attempts": 1,
      "max_attempts": 3,
      "created_at": 1000.0,
      "updated_at": 1002.0,
      "status": "failed",
      "error": "unavailable",
      "result": {},
      "run_after": 1006.0
    }
  ]
}
```

On load, missing files, corrupt JSON, unknown versions, malformed entries and
untrusted numbers are ignored or sanitized; the queue simply starts with the
valid records (or empty). Jobs found in `running` state are requeued as `queued`
because no worker owns them after a restart. This is a **single-process snapshot**, not a durable
broker or a multi-worker-safe store: concurrent processes must not share one
file. Multi-worker durability, locking, retention and backup policy belong to a
future broker decision; ADR-0005 is accepted for v1 as the in-process boundary
(D8, 2026-11-27).

## What is deliberately not done here

- No call site in `main.py`, `data_gen.py`, `imports.py`, `rag.py`, `export.py`
  or any other module has been changed. Wiring the candidates above is a
  separate task that must follow a new/superseding decision under D8
   (ADR-0005 accepts the in-process boundary for v1).
- No broker, worker service, HTTP job API, schedule/subscription system,
  database-backed job table, metrics/alerting, or SLO is introduced.
- ROADMAP.md checkboxes are untouched; this foundation does not mark the
  Phase 4 item complete.

Tests live in `tests/test_background_jobs.py` and are hermetic (no markers,
services or environment configuration).
