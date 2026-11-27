# Proposed alert rules (Phase 4 P1 observability)

> **All thresholds on this page are PROPOSED.** None is an agreed SLO or an
> active alert. Every rule needs human sign-off on the threshold, the
> observation window, the data source and the routing/escalation path before it
> is enabled. Where a number is shown, it is a starting point for discussion,
> not a commitment. No SLO beyond the roadmap is invented here.

Source signals are described in [OBSERVABILITY.md](OBSERVABILITY.md):
Prometheus-style text from `GET /api/v1/metrics` and correlation fields from
`GET /api/v1/observability/status`. This repository does **not** ship an alert
manager, a metric store, a scraper or a notification channel. A **dead-letter**
job alert is specified below pending the Background-work instrumentation. These rules are a
specification for a future operator to implement after those choices are made.

## Rules

| # | Rule | PROPOSED expression | Window / for | Why | Sign-off needed |
|---|---|---|---|---|---|
| 1 | API error rate | `sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m])) > 0.01` | 5m, sustained 10m | Detect systemic 5xx before users report it. | Error budget and burn-rate policy; which statuses count as errors. |
| 2 | API p95 latency | `histogram_quantile(0.95, sum by (le, path) (rate(http_request_duration_ms_bucket[5m]))) > <PROPOSED_MS>` | 5m, sustained 10m | Detect slow analytics/model paths. | `<PROPOSED_MS>` must come from Phase 1 baselines measured on agreed production hardware. **Do not pick a number from this document.** |
| 3 | Readiness failures | `increase(http_requests_total{path=~"/api/v1/health(/ready)?",status="503"}[5m]) > 0` | 5m, sustained 2 probes | Readiness 503 means a dependency (database or RAG) is unavailable. | Confirm whether `RAG_ENABLED=false` degraded mode should page or only notify; see the runbook. |
| 4 | Dead-letter jobs | `increase(job_dead_lettered_total[15m]) > 0` | 15m | A job exhausted retries and needs human attention. | **`job_dead_lettered_total` is currently reserved, not emitted.** Requires a new/superseding D8 decision (ADR-0005 accepts the in-process boundary for v1) and wiring `jobs.py` before this rule can work. Alert routing/owner. |
| 5 | Cache hit rate (cache hit ratio) | `sum(rate(cache_hits_total[15m])) / (sum(rate(cache_hits_total[15m])) + sum(rate(cache_misses_total[15m]))) < <PROPOSED_RATIO>` | 15m, sustained 30m | A sustained drop may mean invalidation storms or a changed filter mix. | `<PROPOSED_RATIO>` from measured workload; note that low traffic makes the ratio noisy and that `analytics_cache_enabled=false` invalidates the rule. |

Notes:

- Expression syntax is Prometheus-like **illustration only**; it must be
  translated to the chosen query language after a metric store is selected.
- Rule 2 cannot be enabled until p95 budgets are agreed. The roadmap says
  latency budgets are based on Phase 1 baselines and production hardware, and
  no such measurement is recorded in this repository.
- Rules 4 and 5 depend on series that are respectively reserved/read-only;
  see the signal inventory in `OBSERVABILITY.md`.
- Exclude synthetic probes from error-rate calculations if the chosen probe
  policy differs from real user traffic; document the exclusion when signing off.

## Relationship to the SLO

The roadmap's only availability target is **99.9% monthly API availability**.
Rules 1–3 are candidate contributing signals for that SLO; none of them alone
proves or disproves it. Availability measurement, error-budget policy and any
paging policy require owner approval and are not configured here. Use
[the incident response runbook](runbooks/incident-response.md) for manual
escalation until alerts are signed off.

## Correlation when an alert fires

1. Copy `request_id` / `trace_id` from `/observability/status` or from the
   failing client response header (`X-Request-ID`, `X-Trace-ID`).
2. Find the matching JSON log line by id; with `OBSERVABILITY_LOG_JSON=true`,
   grep for the raw id rather than the literal `[request_id=...]` marker.
3. Follow the runbook triage order (liveness, readiness, dependency, mitigation,
   verification) and record the incident against the SLO as described there.
4. Do not paste payloads, passwords, connection strings or customer data into
   the alert ticket.
