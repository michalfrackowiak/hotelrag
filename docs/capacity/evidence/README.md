# Capacity and fault-injection evidence (manual records)

This directory holds **operator-recorded** output from the staged U2.2
fault-injection and capacity drills. It is **not** a benchmark result set and it
is **not** evidence that any exercise has already been performed.

- **No fault injection or load test has been run or recorded here.** A file
  appears only when an operator runs a drill and commits its record.
- Records are YAML files named `<UTC timestamp>-<drill>-<compose-project>.yaml`,
  written by `scripts/drills/failure_injection.*` and
  `scripts/drills/capacity_runner.*`.
- The skeleton `capacity_runner` does not generate traffic or invent samples.
  Without `DRILL_SAMPLES_FILE` it writes `p50/p95/p99: null`, `sample_count: 0`
  and `final_status: not_run`. With a real raw sample file it computes
  nearest-rank percentiles, status-based error rates and the observation window
  from those rows only.
- All budgets in [`../CAPACITY_PLAN.md`](../CAPACITY_PLAN.md) remain
  **PROPOSED and unmeasured** until a named owner approves them (D4). A record
  here is evidence for review, never approval and never a SLO claim.
- Credentials, raw response bodies and guest data must not appear in records.
  Probes print only status, error code, `request_id` and readiness dependencies.
- Reviewer checklist before committing: confirm the disposable target, confirm
  the observation window and sample source, confirm no fabricated values, and
  confirm every PROPOSED number is still labelled as such.

Related: [`../../scripts/drills/README.md`](../../scripts/drills/README.md),
[`../LOAD_TEST_SCENARIOS.md`](../LOAD_TEST_SCENARIOS.md) and
[`../FAILURE_INJECTION.md`](../FAILURE_INJECTION.md).
