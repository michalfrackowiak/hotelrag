# Failure injection checklist (Phase 4 P1 capacity validation)

> **Status: PROPOSED — no measured SLO baseline exists yet.** This is a
> procedural checklist, **not a record of executed faults or measured results**.
> Every threshold mentioned is **PROPOSED** and requires human sign-off per
> [CAPACITY_PLAN.md](CAPACITY_PLAN.md). No fault was injected to produce this
> document.

Use the disposable Compose stack from
[LOAD_TEST_SCENARIOS.md](LOAD_TEST_SCENARIOS.md#2-environment-setup-compose-profiles)
with a distinct project name (for example `-p hotel-capacity`). **Never inject a
fault into production or a shared environment.** Work from
[`../runbooks/incident-response.md`](../runbooks/incident-response.md) and
[`../resilience/README.md`](../resilience/README.md); preserve evidence before
mitigating, and never paste credentials, connection strings or customer data
into notes or tickets.

## Staged drill script (U2.2 — not yet evidenced)

[`scripts/drills/failure_injection.sh`](../../scripts/drills/failure_injection.sh)
(PowerShell: [`failure_injection.ps1`](../../scripts/drills/failure_injection.ps1))
stages the DB-outage portion of this checklist in a disposable Compose project:
it records baseline liveness/readiness/analytics probes, stops `db`, re-probes
the expected `200`/`503`/error-with-`request_id` behaviour, then restarts `db`
and re-checks readiness and analytics. With `DRILL_RAG=1` it also stops Ollama
and writes invalid bytes to a **copy** of the FAISS index (original kept aside),
then records recovery via model restart and `RAG_INDEX_RECOVERY_MODE=rebuild`.
RAG scenarios are explicitly marked `not_run` when the profile is off.

```bash
export DRILL_TARGET_PROJECT=hotel-capacity
export DRILL_CONFIRM_DESTRUCTIVE=CONFIRM-DRILL   # only after verifying the target
bash scripts/drills/failure_injection.sh
```

The script refuses protected/non-disposable targets unless an owner sets
`DRILL_ALLOW_NON_DISPOSABLE_TARGET=1`, and confirms each fault and recovery
step separately. It writes
`docs/capacity/evidence/<UTC timestamp>-failure_injection-<project>.yaml` (see
[evidence/README.md](evidence/README.md)). **No record has been committed and
no fault has been injected here.** The manual worker/queue, rate-limit and
cache-stampede checks below remain operator exercises; the script does not
claim them.

## 0. Common preconditions and evidence checklist

Before each exercise:

- [ ] Confirm `docker compose -p hotel-capacity ps` shows only disposable services.
- [ ] Record start time, profile (`RAG_ENABLED` true/false), dataset tier and row
      count, config snapshot and the last deploy/migration/import.
- [ ] Capture a healthy baseline: `GET /api/v1/health/live` (always `200`),
      `GET /api/v1/health` and `GET /api/v1/health/ready` (`200` when ready),
      plus one representative business request (`POST /api/v1/analytics`; also
      `POST /api/v1/ask` in RAG mode).
- [ ] Save the `X-Request-ID` response header and the repeated `request_id` in
      the error body for every failing request; backend logs contain
      `[request_id=...]`, while startup/shutdown/listener events use
      `[correlation_id=...]`.
- [ ] Decide the expected outcome from the runbook *before* injecting, so
      expected degradation is not logged as an incident.
- [ ] Agree a stop condition (PROPOSED: sustained readiness `503`, rising 5xx,
      or unresponsive disposable DB) and who calls it.

After each exercise:

- [ ] Restore liveness, readiness and one business request; record recovery time.
- [ ] Attach `X-Request-ID` values, redacted log excerpts and the readiness
      `dependencies` payload to the exercise note.
- [ ] Mark the observed timings as evidence only; no SLO is met or missed until
      targets are signed off.

## 1. Database outage / readiness 503

- [ ] Stop the DB in the disposable stack: `docker compose -p hotel-capacity stop db`.
- [ ] Probe `GET /api/v1/health/live` — expect `200` (process is alive).
- [ ] Probe `GET /api/v1/health` and `GET /api/v1/health/ready` — expect `503`
      with `dependencies.database: "not available"`; details are logged
      server-side only.
- [ ] Send `POST /api/v1/analytics` — expect a safe error response with a
      `request_id`; capture `X-Request-ID` and grep it in
      `docker compose -p hotel-capacity logs backend` (PowerShell:
      `Select-String '<request-id>'`).
- [ ] Confirm rate limiting does not mask the failure: health paths are exempt
      and should not return `429`.
- [ ] Recover: `docker compose -p hotel-capacity start db`, verify
      `pg_isready` / `SELECT 1`, then re-check readiness and analytics.
- [ ] Record time-to-detect, time-to-recover and any 5xx count; all thresholds
      are **PROPOSED** and **not measured** here.
- [ ] Follow the runbook sections "Readiness 503" and "DB outage"; if data
      corruption is suspected, stop writes and use the disposable restore
      procedure in
      [`../resilience/backup-and-restore.md`](../resilience/backup-and-restore.md).
      Never restore over live data as a first action.

Variant (connection exhaustion): hold open connections from a harness until the
backend cannot connect, then confirm the same readiness/`X-Request-ID` signals.
Current pool limits are **not measured**; record `pg_stat_activity` counts and
connect timeouts instead of assuming a number.

## 2. Ollama / model outage

- [ ] Requires `RAG_ENABLED=true` and the `ollama` profile; confirm `ollama` is
      running and both models are pulled (`phi4:latest`, `nomic-embed-text:latest`).
- [ ] Stop Ollama: `docker compose -p hotel-capacity --profile ollama stop ollama`.
- [ ] Probe readiness — expect `dependencies.vector_store` and
      `dependencies.qa_chain` to report `not initialized` when RAG cannot start
      or rebuild; capture the `X-Request-ID` from the failing response.
- [ ] Send `POST /api/v1/ask` — expect `503` / `service not initialized` while
      the chain is unavailable; confirm `/api/v1/analytics` still works.
- [ ] Also exercise the **degraded** mode: restart the backend with
      `RAG_ENABLED=false` and confirm `/ask` returning `503` plus readiness
      reporting RAG as not ready is *expected* behaviour, not an incident (see
      the runbook's note on analytics-only mode).
- [ ] Recover: start Ollama, re-pull models into `ollama_data` if needed, then
      restart the backend so `update_insights()` rebuilds the index; re-check
      readiness and one cited answer.
- [ ] Record model error/timeout counts and latency; no budget is approved and
      nothing here is **measured** until `/metrics` is wired and a run exists.
- [ ] Follow the runbook section "Ollama/model outage" and escalate with the
      `X-Request-ID` and redacted logs if readiness stays `503`.

## 3. Corrupt or stale FAISS index

- [ ] The index under `FAISS_INDEX_DIR` (default `faiss_index`) is a derived
      artifact of `hotel_bookings`, not a source of truth and not backed up.
- [ ] Stop writes in the disposable stack; **move** the suspect index directory
      aside (do not delete it) and write invalid bytes into a copy at that path.
- [ ] Restart the backend with `RAG_ENABLED=true`; observe the configured
      `RAG_INDEX_RECOVERY_MODE` (`rebuild` rebuilds from data, `fail` fails
      loudly) and the rebuild logs with `[correlation_id=...]`.
- [ ] Confirm readiness is `200` only after a successful rebuild; in `fail` mode
      expect readiness `503` and no stale answers.
- [ ] Ask a known question and compare `citations[].supporting_values` with
      database aggregates using the verification queries in
      [`../resilience/backup-and-restore.md`](../resilience/backup-and-restore.md).
- [ ] Capture any failing request's `X-Request-ID` and correlate with rebuild
      failures; record rebuild duration as a **not measured** observation, not a
      target.
- [ ] Follow the runbook section "Corrupt or stale FAISS index"; if the rebuild
      fails, fix the Ollama/embedding dependency before serving answers again.

## 4. Worker / job failure and dead-letter

- [ ] **Current state:** ADR-0005 is **accepted for v1 as the in-process boundary**
      (D8, 2026-11-27); there is no worker service in `docker-compose.yml` and
      `backend/jobs.py` provides an in-memory queue/runner foundation only. These
      exercises test the foundation, **not** a deployed broker.
- [ ] Inject a handler failure in a harness with `JobQueue`/`JobRunner`: register
      a handler that raises for a synthetic `import`/`index`/`report` payload and
      drive `run_once()` with an injected clock.
- [ ] Verify `queued → running → failed` with exponential backoff
      (`now + min(2 ** attempts, cap)`), then `dead_letter` after the attempt
      budget; record enqueue-to-start and completion timings (**not measured**).
- [ ] Verify the only replay path is `retry_dead_letter(id)`, which resets
      attempts and requeues; confirm an unknown id is refused.
- [ ] Verify duplicate idempotency keys do not create a second live job, and
      that a full bounded queue raises `JobQueueFullError` rather than dropping
      work.
- [ ] Restart the backend mid-job and confirm the in-memory queue loses the
      work: this is evidence for the ADR-0005 durability decision, not a pass
      condition.
- [ ] Confirm no payload, exception text or secret reaches logs (`backend/jobs.py`
      emits no log records; failures are classified into safe errors).
- [ ] Once job signals are exposed, check `job_*` counters and queue depth from
      `/metrics`; until then label the source as in-process queue state.
- [ ] Correlation: use the job id plus the originating `X-Request-ID` (if the
      job was triggered by an HTTP request) and `[correlation_id=...]` for
      listener-triggered rebuilds. Dead-letter replay must be an explicit
      administrator action once verified identity/roles exist (D1/D2; the
      ADR-0002 matrix is approved).
- [ ] Record retry/dead-letter rates and ownership; all thresholds remain
      **PROPOSED**. ADR-0005 is accepted for v1 as the in-process job boundary
      (D8, 2026-11-27); any move to a durable broker needs a new/superseding ADR.

## 5. Rate-limit and quota behaviour

- [ ] Identity is currently a spoofable `X-User-ID` header; these checks bound
      accidental abuse only and are **not** authorization tests.
- [ ] In the disposable stack, set low provisional limits (e.g.
      `RATE_LIMIT_REQUESTS_PER_MINUTE`, `RATE_LIMIT_BURST`) and restart backend.
- [ ] Drive one synthetic identity past the burst window and past the 60-second
      window; expect `429` with `code: "rate_limited"` and `Retry-After`.
- [ ] Confirm a denied check does not consume a slot, and that health/docs paths
      stay exempt; capture `X-Request-ID` from a `429` and find its audit/log
      line.
- [ ] Upload an oversized synthetic file (above the effective
      `min(MAX_REQUEST_BODY_BYTES, MAX_UPLOAD_BYTES, endpoint cap)` ceiling) and
      expect `413` / `payload_too_large`.
- [ ] `MODEL_DAILY_TOKEN_QUOTA` **is** wired into `POST /api/v1/ask` via the
      quota decision in `backend/rag.py`, but `0` disables it by default and the
      count is an **estimate only**, not a billed token figure. With a spoofable
      `X-User-ID` header this bounds accidental abuse only, so record it as an
      estimate-only caveat (and a D1 prerequisite), not as passed enforcement.
- [ ] Record status mix and `Retry-After` values; no limit is approved and no
      result is **measured** until identity is trustworthy and a run exists.
      See [`../ABUSE_CONTROLS.md`](../ABUSE_CONTROLS.md) for the current contract.

## 6. Cache stampede (cold key, many readers)

- [ ] Analytics caching is in-process, filter/scope aware, bounded (128 entries
      by default, TTL 300 s) and protected by a re-entrant lock in
      `backend/cache.py`; it holds only final `/analytics` responses.
- [ ] Warm one filter/scope key, then invalidate it (fresh backend or
      `cache.invalidate(scope=...)` in a harness) and release a PROPOSED burst
      of concurrent readers at the same cold key.
- [ ] Record per-request p50/p95/p99, error rate, duplicate database reads
      (`pg_stat_activity`/slow queries), cache hits/misses/evictions from
      `/metrics` (exposed by `backend/main.py`; `cache.stats()` in a harness
      remains an in-process alternative, labelled as such), and the
      `X-Request-ID` of any `5xx`.
- [ ] Repeat with several distinct filter/scope keys to exercise the bounded
      LRU and eviction; do not mix results from cold and warm phases.
- [ ] Confirm cache invalidation on data change is wired into
      `backend/imports.py` and `backend/data_gen.py` after data mutations
      ([`../CACHING.md`](../CACHING.md)); only those configured data-change paths
      call it, so an unlisted mutation can still leave a stale result to record.
- [ ] Note that the lock protects one process only. With multiple backend
      processes, each has its own cache and counters; cross-process
      single-flight or stale-while-revalidate are **PROPOSED** mitigations that
      require design sign-off, and no stampede resistance is **measured** here.

## 7. Correlation and runbook map

| Signal | Where to capture | Used for |
|---|---|---|
| `X-Request-ID` header / `request_id` body | Every response, especially errors | Join a failing request to `[request_id=...]` backend logs and audit lines |
| `[correlation_id=...]` | startup, shutdown, listener/rebuild logs | Trace index rebuilds and lifecycle failures that have no client request |
| `/api/v1/health/live` | HTTP probe | Separate process failure from dependency failure |
| `/api/v1/health`, `/health/ready` `dependencies` | HTTP probe | Identify DB vs vector store vs QA chain failure |
| `/metrics`, `/api/v1/metrics` | HTTP endpoint | HTTP/cache/job/readiness/model counters; exposed by `backend/main.py` |
| Job ids and audit `target_id` | queue state / audit logger | Dead-letter replay and import/rollback evidence |
| DB `pg_stat_activity`, `EXPLAIN (ANALYZE, BUFFERS)` | disposable DB | Connection exhaustion and index-usage evidence |

Escalation, mitigation steps and the "Do not" list are in
[`../runbooks/incident-response.md`](../runbooks/incident-response.md); backup
and rollback procedures are in [`../resilience/README.md`](../resilience/README.md).
An exercise is closed only after liveness, readiness and a representative
business request have been verified and the findings are attached to the
capacity plan's sign-off list.
