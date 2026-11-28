# Load-test scenarios (Phase 4 P1 capacity validation)

> **Status: PROPOSED — no measured SLO baseline exists yet.** These are
> tool-agnostic procedures, not results. **No load test has been run** to produce
> this document; all numeric thresholds below are **PROPOSED** and need human
> sign-off per [CAPACITY_PLAN.md](CAPACITY_PLAN.md). No target here has been
> measured or approved.

Use any load generator (k6, Locust, vegeta, `hey`, or a scripted client); the
steps are expressed in terms of *actions* and *recorded fields*, not tool syntax.
Keep the tool version, script and config snapshot with every result.

## Staged runner skeleton (U2.2 — not yet executed)

[`scripts/drills/capacity_runner.sh`](../../scripts/drills/capacity_runner.sh)
(PowerShell: [`capacity_runner.ps1`](../../scripts/drills/capacity_runner.ps1))
is a **record-keeping skeleton, not a load generator**. With no
`DRILL_SAMPLES_FILE` it writes an explicit `not_run` record with `sample_count:
0` and `p50/p95/p99: null` — it never invents a measurement. With a real raw CSV
(header `timestamp_utc,latency_ms,status[,endpoint]`) from your load tool, both
runners compute nearest-rank p50/p95/p99, status-based error rates (JSONL
samples are supported by the PowerShell runner only)
and the observation window from those rows, and writes
`docs/capacity/evidence/<UTC timestamp>-capacity-<scenario>-<project>.yaml`
(see [evidence/README.md](evidence/README.md)).

```bash
export DRILL_TARGET_PROJECT=hotel-capacity
bash scripts/drills/capacity_runner.sh                       # not_run record only
DRILL_SAMPLES_FILE=/path/to/raw.csv DRILL_SCENARIO=S2 \
  DRILL_DATASET_TIER=B DRILL_CONCURRENCY_TIER=C1 \
  bash scripts/drills/capacity_runner.sh                     # computes from real rows
```

The guard refuses protected/non-disposable targets. Context fields that are not
supplied are recorded as `not_recorded`/`null`, never guessed. **No run has been
recorded, and no result here is an approved number**: every threshold remains
**PROPOSED** pending the sign-off in
[CAPACITY_PLAN.md](CAPACITY_PLAN.md#7-decisions-requiring-human-sign-off).

## 1. Safety rules (read before running anything)

1. **Never load-test production.** Use a disposable Compose project with a
   distinct name, e.g. `docker compose -p hotel-capacity`. Confirm
   `docker compose -p hotel-capacity ps` lists only the disposable services
   before starting. Do not reuse a project name used by any shared or production
   stack.
2. **Use synthetic data only.** Build dataset tiers from generated CSVs; never
   export, copy, or upload production bookings or guest/PII data. The fixture
   `tests/fixtures/golden_bookings.csv` is for correctness, not load.
3. Do not put real credentials, connection strings, or customer data in
   commands, scripts, logs, tickets or the result bundle. Read secrets from the
   environment/`.env`; use placeholders in documentation.
4. `docker compose down -v` deletes named volumes. Only run it inside the
   disposable project, never to "clean up" a real stack. If a restore or
   downgrade is needed, follow
   [`../resilience/backup-and-restore.md`](../resilience/backup-and-restore.md)
   and [`../resilience/migration-rollback.md`](../resilience/migration-rollback.md)
   and never test a restore against production.
5. Respect or explicitly record the abuse limits. Defaults (600 requests/minute,
   burst 200) are provisional and per-process; higher tiers will legitimately
   produce `429`. Raise limits **only in the disposable environment** and record
   the values used. `X-User-ID` is spoofable, so these are not security tests.
6. Stop a run if readiness stays `503`, 5xx climbs, the disposable DB becomes
   unresponsive, or disk/memory saturates. Preserve logs and the
   `X-Request-ID` values from failing responses before changing state; follow
   [`../runbooks/incident-response.md`](../runbooks/incident-response.md).
7. Do not publish any number from these runs as an SLO or a "measured result"
   until the sign-off in
   [CAPACITY_PLAN.md](CAPACITY_PLAN.md#7-decisions-requiring-human-sign-off) is
   recorded. Results are evidence for approval, not approval itself.

## 2. Environment setup (Compose profiles)

All commands run from the repository root. The project name keeps volumes and
containers isolated from other stacks.

### 2.1 Analytics-only core stack (no model calls)

```bash
docker compose -p hotel-capacity up --build -d          # RAG_ENABLED=false by default
docker compose -p hotel-capacity ps                      # verify only db/backend/frontend
docker compose -p hotel-capacity exec -T backend python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/api/v1/health/live', timeout=3).read())"
```

Load the chosen synthetic tier into the disposable database:

```bash
docker compose -p hotel-capacity exec -T backend python seed.py --csv /app/Datasets/<synthetic-tier>.csv --dry-run
docker compose -p hotel-capacity exec -T backend python seed.py --csv /app/Datasets/<synthetic-tier>.csv --truncate
docker compose -p hotel-capacity exec -T db psql -U "$DATABASE_USER" -d "$DATABASE_NAME" -c 'SELECT COUNT(*) FROM hotel_bookings;'
```

Mount the synthetic CSV into the disposable backend (or place it under the
read-only `./Datasets` mount used by `docker-compose.yml`) before seeding. Verify
the committed row count rather than trusting the intended tier size.

### 2.2 RAG/model stack (optional `ollama` profile)

The core stack disables RAG; chat and model-path scenarios need the profile and
`RAG_ENABLED=true`. Models are not bundled; they persist in `ollama_data`.

```bash
RAG_ENABLED=true docker compose -p hotel-capacity --profile ollama up --build -d
docker compose -p hotel-capacity --profile ollama exec -T ollama ollama pull phi4:latest
docker compose -p hotel-capacity --profile ollama exec -T ollama ollama pull nomic-embed-text:latest
docker compose -p hotel-capacity restart backend        # triggers update_insights() at startup
docker compose -p hotel-capacity exec -T backend python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/api/v1/health/ready', timeout=3).read())"
```

Confirm readiness reports `vector_store` and `qa_chain` as `initialized` before
scenario S4. In analytics-only mode, `/api/v1/ask` returning `503` and readiness
reporting RAG as not ready are expected degraded behaviour, not faults (see the
[incident runbook](../runbooks/incident-response.md)).

### 2.3 Before every scenario

1. Record the tier (B/C/D from the plan), concurrency tier, Compose profile,
   config values actually used (rate limits, cache TTL, model names/timeouts),
   committed row count, hardware/host, timestamp and tool version.
2. Warm up with a short, unmeasured ramp so caches and connections settle; note
   whether each measured phase is **cold** (cache invalidated / fresh process)
   or **warm**.
3. Assign each virtual user a stable synthetic `X-User-ID` so rates and cache
   keys are predictable; do not reuse identities from any real system.
4. Capture `X-Request-ID` from every failing response header and the error body
   `request_id`; they must correlate with `[request_id=...]` lines in
   `docker compose -p hotel-capacity logs backend`.

## 3. Scenarios

Each scenario uses the same shape: **setup → warmup → measured run → server-side
capture → recovery**. Thresholds written here are **PROPOSED** acceptance prompts
for review, **not measured** pass/fail results.

### S0 — Functional smoke and probe semantics

1. `GET /api/v1/health/live`, `GET /api/v1/health`, `GET /api/v1/health/ready`
   at tier C0 (1 virtual user).
2. `POST /api/v1/analytics` with no body, then one filtered body.
3. In RAG mode, `POST /api/v1/ask` with one known supported question from
   `evals/v1/eval_set.jsonl`.
4. Record status, latency and `X-Request-ID` for each; confirm liveness is
   always `200` and readiness is `200` only when dependencies pass.
5. Record only as a sanity check; **not measured** capacity evidence.

### S1 — Health probes under load

1. Ramp concurrency tiers C1→C2→C3 (5/20/50 virtual users are **PROPOSED**)
   against `/api/v1/health/live` and `/api/v1/health/ready` separately.
2. Keep a low-rate business request running alongside the probes.
3. Check that probes remain exempt from rate limiting (`429` must not appear on
   health paths) and that probing does not mask dependency failures.
4. Record probe p50/p95/p99, status mix and readiness `dependencies` values.

### S2 — Analytics read mix (primary read workload)

1. Use dataset tiers B, C and D in separate runs (79,887; ~159,774; ~798,870
   rows are **PROPOSED** tiers; only 79,887 is an AGREED input row count).
2. Use a fixed mix of `POST /api/v1/analytics`: no body; hotel filter; country
   filter; year + month range; `is_canceled` filter; and a combined filter.
3. Run one **cold-cache** phase (invalidated cache or fresh backend) and one
   **warm-cache** phase; do not mix them in one percentile.
4. Vary concurrency tiers C0→C3; hold each steady long enough to collect a
   percentile (PROPOSED window: at least a few minutes per tier).
5. Record p50/p95/p99 by filter and cache state, error rate by status code,
   achieved RPS, DB connections/waits, cache hit rate, and row counts returned.
6. Compare with the `EXPLAIN` recipe in
   [`../PERFORMANCE.md`](../PERFORMANCE.md); attach the plans, do not assume an
   index was used.

### S3 — Comparisons

1. `POST /api/v1/compare` with a representative mix of `kind` values:
   period-over-period, `hotel`, `country`, `segment`; vary `metric` across
   revenue, cancellation, ADR, lead time and stay (as supported by the schema).
2. Repeat across dataset tiers and concurrency tiers as in S2; use the same
   filters as S2 so the two paths can be compared.
3. Record p50/p95/p99, error rate, achieved RPS, DB connections and cache hits.

### S4 — Ask / RAG (model-backed)

1. Requires the `ollama` profile and `RAG_ENABLED=true` (section 2.2).
2. `POST /api/v1/ask` with supported questions from the versioned eval set;
   reuse a session id for part of the run and create fresh sessions for the rest
   (bounded per-session history affects tail latency).
3. Do **not** mix unsupported/ambiguous questions into the latency sample: they
   short-circuit by design. Test them separately as a correctness check.
4. Record end-to-end p50/p95/p99, error/timeout rate, model-call counts,
   errors, estimated tokens (quota is wired into `/ask` via the `backend/rag.py`
   quota decision when enabled) and Ollama CPU/memory. PROPOSED p95 target:
   ≤ 15 s — **not measured**.
5. Note that offline Recall@k figures in
   [`../RETRIEVAL_EXPERIMENTS.md`](../RETRIEVAL_EXPERIMENTS.md) are proxies, not
   latency or quality evidence for this run.

### S5 — Export

1. `POST /api/v1/export` for `csv` and `html` with the same filters as S2.
2. Vary filter selectivity from narrow to broad; the endpoint caps row count and
   rendered byte size — record the actual sizes, do not bypass the cap.
3. Record p50/p95/p99 by format, error rate, achieved RPS, response bytes and DB
   connections. PROPOSED p95 target: ≤ 5 s — **not measured**.

### S6 — Imports (single-writer workflow)

1. Use synthetic CSVs within the upload ceiling (5 MiB configured, effective cap
   is `min(MAX_REQUEST_BODY_BYTES, MAX_UPLOAD_BYTES, endpoint cap)`).
2. Sequence per run: `POST /api/v1/imports/preview` → `POST /api/v1/imports` →
   `GET /api/v1/imports` → `POST /api/v1/imports/{id}/rollback` (rollback is
   idempotent). Keep the measured latency of each step separate.
3. Do **not** run concurrent commits against the same table: imports write and
   change cached data; cache invalidation on data change is wired into
   `backend/imports.py` and `backend/data_gen.py` after data mutations (see
   [`../CACHING.md`](../CACHING.md)). Concurrency belongs in preview/read paths.
4. Record p50/p95/p99, validation row counts (`rows_skipped`), commit latency,
   rollback latency, error rate and DB connections. PROPOSED p95 targets: preview
   ≤ 5 s, commit ≤ 30 s — **not measured**.
5. Correlate each import with its audit line (`action: "import"`/`"rollback"`,
   `request_id`, `target_id`) from `docker compose -p hotel-capacity logs backend`.

### S7 — Abuse-limit boundary (behaviour check, not a capacity target)

1. In the disposable stack only, set low provisional limits (for example
   `RATE_LIMIT_REQUESTS_PER_MINUTE` and `RATE_LIMIT_BURST`) and restart the
   backend.
2. Drive one synthetic identity past the burst and sustained windows; expect
   `429` with `code: "rate_limited"` and a `Retry-After` header.
3. Confirm denied checks do not consume slots, and that health/docs paths remain
   exempt. Record the observed status mix; do not treat `429` as a capacity pass
   or failure until verified identity exists (ADR-0002 matrix approved
   2026-11-26; enforcement is opt-in and off by default pending D1).

### S8 — Soak / error-budget observation

1. Hold one AGREED-representative tier at a steady PROPOSED concurrency for a
   longer window (PROPOSED: tens of minutes; exact window requires sign-off).
2. Record availability from readiness/liveness probe results and business
   requests, p50/p95/p99 drift, connection growth, cache evictions, memory and
   dead-letter/job counters (if any worker is wired).
3. Compare with the 99.9% monthly availability roadmap target; this scenario can
   only produce evidence for it, never a monthly result.

## 4. What to record

Store raw per-request rows plus a summary per scenario. Leave result columns
empty until a run exists; no values are pre-filled here.

| Field | Why |
|---|---|
| Timestamp (UTC), tier, concurrency tier, profile, config snapshot, row count, tool version | Makes any result reproducible and prevents mixing tiers |
| Endpoint, method, filter/body class, cache state (cold/warm) | Percentiles are only comparable within the same class |
| Latency per request: p50, p95, p99 (and max) | Required by the plan; compute from raw samples, never from estimates |
| Status-code counts / error rate (separate 4xx, 5xx, 429, injected 503) | Distinguishes abuse limits and expected degradation from real failures |
| Achieved RPS and in-flight count | Output, not a preset target; compare with the PROPOSED concurrency tiers |
| `X-Request-ID` and error-body `request_id` for failures | Correlates with `[request_id=...]` backend logs and audit lines |
| DB active/idle connections, waits, slow queries, `EXPLAIN (ANALYZE, BUFFERS)` | Validates the expected index paths in `docs/PERFORMANCE.md` |
| Cache hit rate, entries, evictions, invalidations from `/metrics` | `/metrics` and `/api/v1/metrics` are exposed by `backend/main.py`; `cache.stats()` in a harness remains a labelled in-process source |
| HTTP, readiness, model, retrieval and job counters from `/metrics` | `backend/observability.py` defines these signals and `backend/main.py` exposes them via `/metrics` and `/api/v1/metrics` |
| Model latency/errors/estimated tokens and Ollama resource use | Needed to approve `/ask` budgets and cost policy |
| Job enqueue/start/completion times, retries, dead letters, queue depth | Inputs for a future D8 broker decision; process-local today (ADR-0005 accepts the in-process boundary for v1) |
| Host CPU/RAM/disk for `db`, `backend`, `ollama` | Required to attach results to agreed hardware |

## 5. After each run

1. Record raw data and the summary with the tier/config snapshot; mark every
   numeric budget as **PROPOSED** until the plan's sign-off is complete.
2. Check logs for unexpected `[request_id=...]` exceptions and any
   `[correlation_id=...]` listener/rebuild failures.
3. Restore the disposable stack to a known state (reseed the intended tier); do
   not reuse a mutated dataset for the next scenario.
4. Tear down only the disposable project, e.g.
   `docker compose -p hotel-capacity down -v`, after preserving results. Never
   run that command against another project name.
5. File gaps (missing `/metrics`, missing baselines, unexpected saturation) as
   findings for the plan's sign-off list; do not silently relax a target.
