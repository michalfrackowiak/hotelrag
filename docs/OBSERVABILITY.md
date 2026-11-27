# Observability (Phase 4 P1)

> **Status:** Implemented as **in-process, stdlib-only signals**. There is no
> external collector, agent, metric store, distributed tracing backend or
> persisted dashboard in this repository. Choosing and operating any of those
> is an infrastructure decision that still needs owner sign-off.

This note is the contract for `backend/observability.py` and the two read-only
endpoints in `backend/main.py`. Use it with the
[incident response runbook](runbooks/incident-response.md) and the
[proposed alert rules](alerts.md).

## Configuration

Settings live in `backend/config.py` and are documented in `.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `OBSERVABILITY_METRICS_ENABLED` | `true` | Record HTTP counters/histograms and merge read-only cache counters into `/metrics`. When `false`, no HTTP series are recorded; endpoints still respond (with cache series omitted). |
| `OBSERVABILITY_LOG_JSON` | `true` | Replace the root logger's plain-text formatter with one JSON object per line. When `false`, the existing `[request_id=...]` text format remains. |
| `OBSERVABILITY_SLOW_REQUEST_MS` | `1000` | Emit one structured `slow_request` warning when a request takes longer than this many milliseconds. `0` disables the warning. Valid range: `0..3600000`. |

All three are validated at startup with the other settings. No new dependency
is installed; the implementation uses only the standard library plus the
existing `config` module.

## Signal inventory

| Area | Signal | Status | Where it comes from |
|---|---|---|---|
| API | `http_requests_total`, `http_request_duration_ms` | **Wired** | `observe_request` middleware in `main.py`; one observation per request, including errors |
| API errors | `status` label, `exception_type` in JSON logs | **Wired** | Response status / exception class name only; exception text is never rendered |
| Cache | `cache_hits_total`, `cache_misses_total`, `cache_entries` | **Wired (read-only)** | Merged from `cache.stats()` when `/metrics` or `/observability/status` is called; no application state is changed by the endpoint |
| Jobs | `job_enqueued_total`, `job_succeeded_total`, `job_failed_total`, `job_retried_total`, `job_dead_lettered_total`, `job_queue_depth` | **Reserved** | Names are allowlisted so `jobs.py` call sites can adopt them; `jobs.py` intentionally emits no logs today and is not instrumented here |
| Database | `readiness_failures_total` | **Reserved** | Allowlisted; readiness failures are currently logged server-side by `health.py` with a request id |
| Retrieval | `retrieval_calls_total` | **Reserved** | Allowlisted; `rag.py` retrieval is not instrumented in this task |
| Model | `model_calls_total`, `model_errors_total` | **Reserved** | Allowlisted; Ollama calls are not instrumented in this task |
| Correlation | `X-Request-ID`, `X-Trace-ID` | **Wired** | `request_id_var` in `main.py`, `trace_id_var` in `observability.py` |

Reserved names are deliberately not emitted with invented values. Wiring them
requires editing the owning modules and a decision about who consumes the
series; neither is assumed here.

## Metrics and labels

`MetricRegistry` is thread-safe (`threading.RLock`) and holds counters, gauges
and histograms. Metric **names** are allowlisted in `METRIC_TYPES`; an unknown
name raises `ValueError` rather than creating a series. Label **names** are
restricted to `method`, `path`, `status`, `outcome`; an unknown label name or an
unsafe label value is rejected.

- `path` is always the matched route **template** from the ASGI scope (for
  example `/api/v1/sessions/{session_id}`), never the raw URL. Unmatched routes
  collapse to the constant `unmatched`.
- No user id, tenant, filter value, question, answer, payload, password,
  comment, exception message or raw query string can become a label.
- A trace id is **never** a metric label: it is high-cardinality and would
  defeat bounded aggregation. Correlation happens through logs and the status
  endpoint instead.

| Metric | Type | Labels emitted today |
|---|---|---|
| `http_requests_total` | counter | `method`, `path`, `status` |
| `http_request_duration_ms` | histogram (ms) | `method`, `path`, `status`; `le` is added only for bucket lines |
| `cache_hits_total` | counter | none (process-wide cumulative count) |
| `cache_misses_total` | counter | none |
| `cache_entries` | gauge | none |
| `job_*`, `readiness_failures_total`, `retrieval_calls_total`, `model_*` | counter/gauge | reserved; no labels are emitted |

Histogram buckets (milliseconds, upper bounds inclusive): `5, 10, 25, 50, 100,
250, 500, 1000, 2500, 5000, 10000, +Inf`. `snapshot()` returns JSON-ready data;
`render_prometheus()` turns it into Prometheus text exposition (0.0.4 style)
without a third-party library. Series are process-local and vanish on restart.

## JSON log schema

When `OBSERVABILITY_LOG_JSON=true`, each line has these keys (missing values
are `null`; optional fields are omitted when absent):

```json
{"event":"slow_request","level":"WARNING","logger":"observability","message":"slow_request","request_id":"<32-hex>","trace_id":"<32-hex>","ts":"2026-11-26T12:34:56.789Z","duration_ms":1234.5,"method":"POST","path":"/api/v1/analytics","status":"200"}
```

| Field | Origin |
|---|---|
| `ts` | UTC timestamp from the log record, millisecond precision, `Z` suffix |
| `level`, `logger` | Standard `logging.LogRecord` fields |
| `event` | Allowlisted short identifier from `extra={"event": ...}`; defaults to `log`. It is never copied from free text. |
| `message` | Non-audit records only: `record.getMessage()` with whitespace collapsed, truncated to 500 characters, and heuristic secret redaction applied. No exception text or traceback. |
| `request_id` | Explicit `extra` value when supplied, otherwise `main.request_id_var` (imported lazily to avoid the startup cycle). `-` becomes `null`. |
| `trace_id` | `observability.trace_id_var`, or `null` outside a request |
| `method`, `path`, `status`, `outcome`, `duration_ms` | Only from `SAFE_EXTRA_FIELDS`; scalars, redacted, forced into `[A-Za-z0-9_{}/.:*-]`, then bounded |
| `exception_type` | Exception **class name** only when `exc_info` is present; the message and traceback text are never emitted in JSON mode |

Safety rules:

- `message` is free text supplied by the caller. It is whitespace-collapsed,
  truncated to 500 characters and passed through a **heuristic** redactor for
  `password=`, `token`, `secret`, `Authorization: Bearer` and `key=`-style
  credential patterns. **Redaction is not a guarantee**: callers must not pass
  payloads, comments, questions, answers, connection strings or personal data
  to loggers. Nested objects and lists in extra fields are always dropped.
- `exc_info` text, tracebacks and `stack_info` are never serialized; only
  `exception_type` is emitted.
- Records from the `audit` logger are a special case. A message that parses as
  a JSON object contributes **only** the documented audit fields (`ts`,
  `action`, `outcome`, `event`, `target_id`, `caller_hash`, `request_id`,
  `trace_id`); its `timestamp` is mapped to `ts`. Unknown keys are dropped and
  no `message` field is added. A malformed audit message emits neither free
  text nor a `message` field.
- With JSON logging enabled, grep for the raw request/trace id rather than the
  literal `[request_id=...]` marker from the plain-text format. Both formats
  contain the same id values.

## Trace correlation

`X-Request-ID` and `X-Trace-ID` are independent:

- **Request id** is minted by `request_id_middleware` in `main.py` for every
  HTTP response, echoed in `X-Request-ID` and repeated in the unified error
  body. It is the primary key for one request.
- **Trace id** is minted by `observe_request` from `X-Trace-ID` when the caller
  supplies a well-formed 16–64 hex token, otherwise with `uuid4().hex`. The
  response echoes it in `X-Trace-ID`; `main.error_response()` also adds the
  header to unified error bodies. A malformed incoming header is replaced with
  a fresh id, so arbitrary text never enters a log.
- Both ids are injected into JSON log lines. `GET /observability/status`
  returns the ids for the call being served, so an operator can copy one pair
  into a log query.
- Lifecycle and listener events in `main.py` still use their own
  `[correlation_id=...]` values; they are startup/shutdown correlates, not
  trace ids.

The middleware is registered after `request_id_middleware` (so it is the
outermost user middleware). CORS, the `413` body-size check, rate limiting and
all routers keep their existing relative order and are unaffected.

## Endpoints

Both endpoints are read-only, excluded from OpenAPI, and carry the same
request/trace headers as every other response. They are available at the root
and under the configured `API_PREFIX` (`/api/v1` by default):

| Path | Response |
|---|---|
| `GET /metrics` | Prometheus-style `text/plain; version=0.0.4; charset=utf-8` generated from `snapshot()` |
| `GET /observability/status` | JSON with enabled flags, current `request_id` / `trace_id`, metric names and series count |

Neither endpoint authenticates callers. Authentication (ADR-0001) is not
implemented, so do not expose them publicly; place them behind the same
network boundary as `/docs` until verified identity exists (D1).

## Dashboard example

[`docs/observability/dashboard.example.json`](observability/dashboard.example.json)
is a **static example definition**, not a running dashboard. It lists panel
queries over the `/metrics` output and the fields available from
`/observability/status`. To use it after choosing a metric store and dashboard
tool:

1. Scrape or ingest `GET /api/v1/metrics` at an interval you choose.
2. Map the JSON panel expressions to that tool's query language.
3. Import/copy the panels into the tool; commit the source JSON, not a hosted
   dashboard id.

The application does not persist dashboards, does not push metrics anywhere,
and does not ship a Grafana/Prometheus server.

## Alerts

[`docs/alerts.md`](alerts.md) proposes error-rate, p95-latency, readiness-503,
dead-letter-job and cache-hit-rate rules. Every numeric threshold is marked
**PROPOSED** and needs human sign-off; no new SLO is invented here. The only
availability target in the roadmap is **99.9% monthly API availability**, with
latency budgets to be based on Phase 1 baselines and agreed production
hardware.

## Not implemented (infrastructure decisions required)

- **External collector / metric store / scraper.** No Prometheus server, OTLP
  exporter, agent, log shipper or hosted backend is configured or installed.
- **Distributed tracing backend.** There is no span model, sampling, parent /
  child propagation beyond the single `X-Trace-ID` token, or trace UI.
- **Persistent dashboards** (no persistent dashboards are shipped). Only the static example file exists; there is no
  dashboard database or hosted URL.
- **Job, database, retrieval and model instrumentation.** Metric names are
  allowlisted, but those modules are not changed here. Adopting them requires
  owning-module edits and a consumer decision.
- **SLO enforcement and paging.** Alert thresholds are proposals; routing and
  escalation need owner sign-off. Use the runbook escalation section until
  then.
- **Cross-process aggregation.** State is per Python process; with multiple
  workers each has its own series and `/metrics` must be scraped per instance.
