# ADR-0005: Durable background jobs

- **Status:** accepted for v1 — in-process job boundary; durable broker deferred until volume/SLO inputs (D8, 2026-11-27)
- **Date:** 2026-11-25
- **Deciders:** repository owner (recommended actions accepted 2026-11-27)
- **Roadmap reference:** Phase 4, "Background work" (P1); Phase 5 connectors / scheduled reports

## Context

Long-running or deferred work is currently handled in-process:

- **Insight/index rebuilds:** a PostgreSQL `LISTEN`/`NOTIFY` listener triggers
  `update_insights()` in the backend process, which rebuilds the whole FAISS
  index synchronously.
- **Imports:** `backend/seed.py` is a CLI command (with `--dry-run`,
  `--truncate`), run manually; it is not a queued job and has no history table.
- **Notifications and report generation:** not implemented; Phase 5 lists them
  as extensions that depend on durable jobs.

There is no queue, worker process, retry/backoff, idempotency, dead-letter
handling, or job history. `docker-compose.yml` has no worker service. The
roadmap requires moving imports, notifications, indexing, and report generation
to durable jobs with retries, backoff, idempotency, and dead-letter handling,
and Phase 5 makes durable jobs a foundation for connectors, webhooks, and
scheduled reports.

## Decision

**Option A — accepted for v1 (D8, 2026-11-27): keep the in-process job boundary now; select the
broker only after volume/SLO inputs.** The other options below are retained as context and were
not chosen. The plan for the future durable worker is unchanged.

1. **Now (v0.2/v0.3):** keep work in-process where it is today, but define a
   small internal job boundary (named operations with parameters and a single
   entry point) so operations can later be moved behind a queue without
   rewriting their logic. Continue debouncing notification bursts and making
   index updates atomic (ADR-0004).
2. **When requirements justify it (Phase 4):** introduce a durable queue and a
   separate worker process for imports, indexing, notifications, and reports,
   with retries/backoff, idempotency keys, dead-letter handling, and a persisted
   job record. Choose the concrete broker/backend only after the volume and SLO
   inputs below are known.
3. Keep the same provenance (`backend/provenance.py`) and tenant/authorization
   scoping (ADR-0002/0003) on jobs as on interactive requests; a job must not
   bypass access control or write cross-tenant data.

The in-process boundary is in force for v1; durable-job infrastructure must not be selected or
built until the volume/SLO inputs below exist and a new/superseding decision is recorded.

## Consequences

- An internal job boundary now adds a little indirection but avoids coupling
  business logic to a broker that has not been chosen.
- In-process work still blocks the request/listener path and is lost on restart;
  this is acceptable only until durability is required by the agreed SLOs.
- A durable queue adds a new service to Compose, new credentials/secrets,
  monitoring, and operational runbooks (deployment, rollback, dead-letter
  replay) per the roadmap's operational requirements.
- Idempotency is required because imports and index rebuilds can be retried;
  `seed.py` currently has no duplicate detection, so that must be addressed
  before durable imports are enabled.

## Human input required for a future broker decision (D8 recorded for v1)

The in-process boundary is decided (D8, 2026-11-27); no broker is deployed and
none is required to keep v1. The following are inputs for a later decision, not
pending sign-offs for the current one:

- **SLO / job volume targets:** expected import frequency and size, indexing
  cadence, notification volume, and scheduled-report counts; acceptable job
  latency and delivery guarantees (at-least-once vs exactly-once).
- Whether a new broker/service is acceptable operationally, or whether jobs
  must use an already-approved platform service (no broker is deployed today).
- Ownership and retention for job records, failures, and dead letters, including
  whether job payloads may contain tenant or personal data.
- Named owner and a recorded new/superseding decision before any broker flip;
  no flip is approved under D8 today.

## Alternatives considered

- **Durable queue immediately:** strongest durability, but premature without
  volume/SLO targets and it introduces infrastructure the roadmap defers.
- **Keep everything in-process permanently:** rejected; restarts lose work and
  Phase 5 scheduled/connector features depend on durable, retryable jobs.
- **Polling a database job table instead of a broker:** simpler operations but
  requires careful concurrency/idempotency design; a viable option once the
  owner decides the infrastructure policy.
