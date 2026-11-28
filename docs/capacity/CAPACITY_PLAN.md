# Capacity plan (Phase 4 P1)

> **Status: PROPOSED — no measured SLO baseline exists yet.** Every numeric
> target in this plan is **PROPOSED** and requires named human sign-off before it
> becomes an SLO. Nothing in this document is a measured result, a benchmark, or
> evidence that the current stack meets a target. Load tests were **not** run to
> produce this plan. See [LOAD_TEST_SCENARIOS.md](LOAD_TEST_SCENARIOS.md) for the
> procedures that would produce the missing evidence and
> [FAILURE_INJECTION.md](FAILURE_INJECTION.md) for dependency-failure exercises.

**Evidence sources (staged, not yet executed).** The manual drill scripts live
in [`../../scripts/drills/README.md`](../../scripts/drills/README.md) and write
YAML records to [`evidence/README.md`](evidence/README.md). No fault injection
or load test has been run and no record has been committed, so every number
below stays **PROPOSED and unmeasured**. The capacity runner is a skeleton: it
computes percentiles only from raw samples supplied by an external load
generator and writes `null` values in `not_run` mode; it never fabricates a
result or approves a threshold.

## 1. Purpose and scope

This plan defines the inputs needed to validate capacity for the Compose stack in
`docker-compose.yml` (`db`, `backend`, `frontend`, optional `ollama`) and the API
under `/api/v1`. It supports the roadmap's v1.0 exit criteria:

- **99.9% monthly API availability** (a roadmap target, **not measured** here);
- latency budgets based on Phase 1 baselines and **agreed production hardware**
  (neither the baselines nor the hardware spec are available today).

The honesty constraint is deliberate. [`../PERFORMANCE.md`](../PERFORMANCE.md)
states that **no performance measurements have been captured** on the reference
dataset or hardware, and [`../RETRIEVAL_EXPERIMENTS.md`](../RETRIEVAL_EXPERIMENTS.md)
labels its Recall@k figures as offline proxy measurements, not real-model
results. The existing `EXPLAIN` notes are *expected* access paths, not observed
ones. Any target set now would be a proposal, not a validated budget.

Out of scope: choosing a broker or worker topology (ADR-0005 accepts the
in-process boundary for v1 under D8, 2026-11-27), choosing a production model
provider (ADR-0006 accepted for v1 as local Ollama only), changing authorization
(ADR-0002 matrix approved, but enforcement is opt-in and off by default pending
verified identity under D1), and declaring the v1.0 exit criteria met.

## 2. AGREED inputs vs MISSING inputs

"AGREED" below means a fact that is fixed by the repository or by the written
roadmap and can be used to design a test. It does **not** mean a validated
capacity target. "MISSING" means a human decision or a measurement that does not
exist yet; no number is invented for it.

### 2.1 AGREED (known facts, usable as test inputs)

| Input | Agreed value / source |
|---|---|
| Baseline dataset | `Datasets/hotel_bookings_cleaned.csv`: **79,887 data rows**, 10 columns (header excluded). Count reproduced with a stdlib CSV reader; it is an input, **not a measured performance result**. |
| Correctness fixture | `tests/fixtures/golden_bookings.csv`: 12 data rows. For correctness only; too small to be a capacity workload. |
| API surface | `GET /api/v1/health/live`, `GET /api/v1/health` and `GET /api/v1/health/ready`, `POST /api/v1/analytics`, `POST /api/v1/compare`, `POST /api/v1/ask`, `POST /api/v1/export`, `POST /api/v1/imports/preview`, `POST /api/v1/imports`, `GET /api/v1/imports`, `POST /api/v1/imports/{id}/rollback`. |
| Compose profiles | Core stack (analytics-only by default, `RAG_ENABLED=false`) and optional `ollama` profile pulling `phi4:latest` and `nomic-embed-text:latest`; data in named volumes `postgres_data` / `ollama_data`. |
| Config defaults | `backend/config.py`: rate limit 600 requests/minute and burst 200 (provisional, per-process), `MAX_UPLOAD_BYTES` 5 MiB, `MODEL_DAILY_TOKEN_QUOTA=0` (disabled by default; wired into `/ask` via the quota decision in `backend/rag.py` when enabled), analytics cache TTL 300 s / 128 entries, model timeout 120 s / 2 retries, index lock timeout 30 s, rebuild debounce 2 s. |
| Availability wording | Roadmap target: 99.9% monthly API availability, with latency budgets based on Phase 1 baselines and agreed production hardware. |
| Observability inventory | `backend/observability.py` defines stdlib-only HTTP, cache, job and dependency signals and a Prometheus-style renderer; the `/metrics` HTTP route is exposed by the Observability item (no measurements have been collected yet). |

### 2.2 MISSING (must be supplied or measured before approval)

| Missing input | Why it blocks sign-off | Owner |
|---|---|---|
| Production hardware / instance sizes, CPU, RAM, disk, DB version and pool size | Latency budgets are meaningless without the reference machine; roadmap explicitly requires "agreed production hardware". | Infrastructure owner — **OPEN** |
| Agreed production dataset size, tenant/property count and growth forecast | Determines which dataset tier is the real reference; 79,887 rows is the only concrete row count available. | Product/data owner — **OPEN** |
| Agreed concurrent-user and RPS targets (peak and steady state) | Concurrency tiers below are PROPOSED placeholders; abuse limits are provisional and keyed by a spoofable header. | Product owner — **OPEN** |
| Measured API p50/p95/p99 by endpoint, dataset tier and concurrency tier | No Phase 1 performance baseline was recorded in `docs/PERFORMANCE.md`. | Engineering — **OPEN** |
| Measured DB evidence (`EXPLAIN (ANALYZE, BUFFERS)`, active connections, slow queries, rows scanned) | Index use is asserted as *expected*, never observed. | Engineering — **OPEN** |
| Measured model latency/errors/tokens and cost budget for `/ask` and embeddings | Model calls dominate the tail; quota protection is wired into `/ask` but disabled by default, and no verified identity exists yet (D1). | AI/platform owner — **OPEN** |
| Worker/job volume, cadence, delivery guarantee, topology and dead-letter ownership | ADR-0005 is accepted for v1 as the in-process boundary (D8, 2026-11-27); no worker service exists in Compose and the queue is process-local. These are inputs for any future broker decision. | Named owner for future broker inputs — **OPEN** (implementation input) |
| Availability measurement window, error-budget policy and alert thresholds | 99.9% cannot be claimed without a measurement method and an observation window. | Service owner — **OPEN** |
| Dashboard/alert wiring | `/metrics` and `/api/v1/metrics` are exposed by `backend/main.py`, so cache hit rate, DB signals and job counters can be sampled; no dashboard or alerts are configured yet. | Observability owner — **OPEN** |

## 3. Dataset size tiers

Tier A is the existing fixture. Tier B is the **actual cleaned CSV row count** and
is the only dataset size grounded in the repository. Tiers C and D are PROPOSED
synthetic multipliers used to find where behaviour changes; Tier E is deliberately
left for a human to fill. Do not import production or guest data into any tier.

| Tier | Rows | Status | Use |
|---|---:|---|---|
| A — golden fixture | 12 | AGREED fixture (`tests/fixtures/golden_bookings.csv`) | Correctness checks only, never a load target |
| B — cleaned-CSV baseline | 79,887 | AGREED row count from `Datasets/hotel_bookings_cleaned.csv` | PROPOSED reference dataset for the first measured run |
| C — 2x baseline | ~159,774 | **PROPOSED** synthetic scaling | First scaling step for `/analytics`, `/compare`, `/export` |
| D — 10x baseline | ~798,870 | **PROPOSED** synthetic scaling | Tail/timeout exploration; stop if the disposable stack is unstable |
| E — agreed production size | TBD | **MISSING** — human input required | Reference tier for the actual SLO once approved |

Reproduce tier B's row count without third-party packages:

```bash
py -3 -c "import csv; f=open(r'Datasets/hotel_bookings_cleaned.csv', newline='', encoding='utf-8-sig'); r=csv.reader(f); next(r); print(sum(1 for _ in r))"
```

Larger tiers must be generated as **synthetic** CSVs and loaded only into the
disposable stack (`seed.py --dry-run` first, then `--truncate` for a clean tier).
Record the actual committed row count with `SELECT COUNT(*) FROM hotel_bookings;`
on the disposable database; do not assume the intended tier size was loaded.
There are **no measured results** for any tier in this document.

## 4. Concurrency tiers

All tiers are **PROPOSED**; none has been agreed or measured. Run them against a
disposable stack. The current abuse limits (600 requests/minute, burst 200) are
per-process and provisional, so higher sustained tiers will legitimately return
`429`; either record that explicitly or raise the limits **in the disposable
environment only** and record the values used. `X-User-ID` is a spoofable
placeholder, so these tiers measure throughput, not security.

| Tier | Concurrent virtual users (PROPOSED) | Purpose |
|---|---:|---|
| C0 | 1 | Single-request functional smoke and cold/warm cache check |
| C1 | 5 | Light interactive use |
| C2 | 20 | Small team |
| C3 | 50 | Contention / queueing exploration; stop on sustained readiness `503` |
| C4 | TBD | **MISSING** — agreed peak concurrency supplied by product owner |

Sustained request rate (RPS) is an output to record, not an agreed input. A
PROPOSED starting envelope is "measure achieved RPS at each tier rather than
driving to a preset RPS"; any RPS budget requires sign-off.

## 5. Latency and RPS targets (ALL PROPOSED — not approved, not measured)

These are **PROPOSED** draft budgets to be confirmed or replaced after the
measurements in section 6. They are not commitments and must not be pasted into
release notes as results. Model-backed and mutation endpoints need hardware and
provider decisions before their numbers can be taken seriously.

| Endpoint / class | PROPOSED p95 target | PROPOSED error ceiling | Basis / caveat |
|---|---:|---:|---|
| `GET /api/v1/health/live` | ≤ 200 ms | < 0.1% non-200 | Liveness never probes dependencies; rate-limit exempt |
| `GET /api/v1/health`, `/health/ready` | ≤ 500 ms | < 0.1% unexpected non-200/503 | `503` is expected when a dependency is down; exclude injected failures from the error budget |
| `POST /api/v1/analytics` | ≤ 1500 ms (warm cache), ≤ 3000 ms (cold) | < 0.1% 5xx | Full filtered read + Pandas path today; cache TTL 300 s |
| `POST /api/v1/compare` | ≤ 1500 ms | < 0.1% 5xx | Same shared metric layer as analytics |
| `POST /api/v1/ask` | ≤ 15 s | < 0.5% 5xx/timeouts | Model timeout is 120 s; tail needs real model + hardware data |
| `POST /api/v1/export` | ≤ 5 s | < 0.1% 5xx | Row count and byte size are capped by the endpoint |
| `POST /api/v1/imports/preview` | ≤ 5 s | < 0.1% 5xx | Validation only; 5 MiB upload ceiling |
| `POST /api/v1/imports` (commit) | ≤ 30 s | < 0.1% 5xx | Single writer; commits and changes cached data |
| Aggregate availability | 99.9% monthly | — | Roadmap target; **not measured** and no measurement window agreed |

"Error ceiling" excludes intentional `4xx` (`422`, `413`, `400`, `429`, `503`
during injected failures). All percentages and durations above are **PROPOSED**.
No RPS number is approved; the only RPS figures that may be published are
measured outputs attached to a signed-off hardware/config snapshot.

## 6. What must be measured before targets are approved

Every row below is currently **not measured**. Record raw observations with
dataset tier, concurrency tier, config snapshot, timestamps and tool version;
leave result cells empty until a run exists. Never paste estimates as
measurements.

| Area | Measurements required | Source / method | Status |
|---|---|---|---|
| API | p50, p95, p99 (and max) per endpoint, per tier; status-code counts; achieved RPS; `X-Request-ID` for every error | Load-tool per-request timings plus `http_requests_total` / `http_request_duration_ms` from `/metrics` (exposed by `backend/main.py`) | **not measured** |
| Readiness / availability | Probe success ratio over a full observation window, time to recover from `503`, error-budget burn | `/health`, `/health/live`, `/health/ready`, `readiness_failures_total` from `/metrics` | **not measured** |
| Database | Active/idle connections and wait events, slow queries, rows scanned, `EXPLAIN (ANALYZE, BUFFERS)` plans for the representative predicates | `pg_stat_activity`, `EXPLAIN` recipe in [`../PERFORMANCE.md`](../PERFORMANCE.md) against a disposable DB | **not measured** |
| Model | `/ask` end-to-end and model-call latency distribution, timeouts, retries, error rate, estimated tokens, concurrency saturation, embedding/rebuild cost | `model_calls_total` / `model_errors_total` from `/metrics` (exposed by `backend/main.py`); Ollama logs; harness timings | **not measured** |
| Worker / jobs | Enqueue-to-start and completion latency, retry counts, dead-letter rate, queue depth, index rebuild duration, restart behaviour | `job_*` signals from `/metrics`; `backend/jobs.py` queue state in the harness; rebuild logs with `[correlation_id=...]` | **not measured** |
| Cache | Hit/miss ratio, entries, evictions, invalidation latency, duplicate work on a cold key | `cache_hits_total` / `cache_misses_total` / `cache_entries` from `/metrics` (exposed by `backend/main.py`); `cache.stats()` in-process | **not measured** |
| Host resources | CPU, memory, disk I/O for `db`, `backend`, `ollama` during each tier | Docker stats / host monitoring on the disposable stack | **not measured** |

A target is approved only when: (1) a named owner has supplied the missing
inputs in section 2.2, (2) the measurements above exist for the agreed tier and
hardware, (3) the failure exercises in
[FAILURE_INJECTION.md](FAILURE_INJECTION.md) have been performed, and (4) the
result has been reviewed against the roadmap's v1.0 exit criteria. Until then
this document is a plan, not a capability claim.

## 7. Decisions requiring human sign-off

1. Production hardware spec and the dataset tier that represents production.
2. Concurrency and RPS targets (replacing the PROPOSED tiers above).
3. Latency p95 targets and the availability measurement window/error-budget policy.
4. Model/provider choice, token/cost budget and whether `/ask` latency is an SLO.
5. Worker delivery guarantee, topology and dead-letter ownership (ADR-0005).
6. Whether abuse-limit defaults may be tuned and identity trusted (ADR-0002).
7. Owners and sign-off dates for each item; no checkbox in `ROADMAP.md` is
   changed by this plan.

## 8. Related documents

- [LOAD_TEST_SCENARIOS.md](LOAD_TEST_SCENARIOS.md) — tool-agnostic run procedures.
- [FAILURE_INJECTION.md](FAILURE_INJECTION.md) — dependency and worker fault checklist.
- [`../../scripts/drills/README.md`](../../scripts/drills/README.md) — staged drill scripts and safety contract.
- [evidence/README.md](evidence/README.md) — manual evidence records (none committed yet).
- [`../PERFORMANCE.md`](../PERFORMANCE.md) — SQL/Pandas paths and profiling recipe.
- [`../resilience/README.md`](../resilience/README.md) and
  [`../runbooks/incident-response.md`](../runbooks/incident-response.md) — health
  semantics and incident correlation.
