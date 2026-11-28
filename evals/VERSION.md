# Retrieval evaluation versions

## v1 — 2026-11-25

**Scope.** `evals/v1/eval_set.jsonl` contains 110 unique, versioned question
cases (`v1-001` … `v1-110`). The set is tied to the golden analytics fixture in
`tests/fixtures/golden_bookings.csv` (12 rows) and its hand-checked aggregates
in `tests/fixtures/golden_expected.json`. It is used to check deterministic
classification behavior offline and to prepare a later, human-reviewed model
run; it is **not** itself a model-quality result.

### Categories

| Category | Cases | What they probe |
|---|---:|---|
| `revenue` | 15 | Period revenue, dataset totals, revenue trend, month/year/hotel/country/cancellation-slice sums |
| `cancellation` | 13 | Per-period and overall cancellation rate, cancellation counts, hotel/country/year slices |
| `adr` | 11 | Per-hotel ADR distribution, mean ADR, minimum ADR, hotel/country/cancellation/year slices |
| `lead_time` | 11 | Per-period mean lead time, dataset mean, longest period, hotel/cancellation slices |
| `stay` | 10 | Per-hotel week/weekend/total nights, zero-stay handling, cancellation slices |
| `geography` | 10 | Country counts, blank-country exclusion, hotel and year slices |
| `monthly` | 9 | Twelve-month calendar series, zero-filled months, hotel and year slices |
| `filters` | 12 | Combined hotel/country/year/month/cancellation filters, case-sensitive hotel match |
| `ambiguous` | 10 | Period-only, vague comparison/superlative and dimension-only questions |
| `unsupported` | 9 | Out-of-domain requests with no analytics signal |

Every case has: `id`, `question`, `category`, `expected_classification`,
`expected_metrics`, `expected_filters`, `expected_period`, `expected_source`,
`acceptable_answers`, and `mechanical_check_passed`.

- `expected_classification` (`supported` / `ambiguous` / `unsupported`) matches
  the deterministic keyword rules in `backend/safety.py`. All 110 labels were
  verified by calling `safety.classify_question` on the exact question text.
- `expected_metrics` and `expected_source` use the insight metric names emitted
  by `backend/rag.py` (`total_revenue`, `cancellation_rate`, `adr`, `total_stay`,
  `avg_lead_time`, `bookings`) plus the aggregate/row reference in the golden
  fixture. `source` values starting `hotel_bookings:` point at the source table
  and aggregate; `#` suffixes identify a period, row or fixture key. Filtered
  cases are computed by applying the documented `AnalyticsFilters` contract
  (`backend/filters.py`, `backend/schemas.py`) to the golden CSV before the
  aggregate; blanks are excluded and hotel matching is case-sensitive.
- `expected_period` is a `YYYY`, `YYYY-MM`, `YYYY-MM..YYYY-MM` or `YYYY..YYYY`
  string, or `null` when the question is unbounded. It is metadata for a later
  retrieval run; it is not a license to answer from a different period.
- `acceptable_answers` holds 1–3 concrete, safe answers or patterns. All numbers
  were computed from the golden fixture with the shared metric definitions; no
  figure was invented. `ambiguous` cases accept the fixed clarification message
  from `safety.clarification_message()`, and `unsupported` cases accept the fixed
  refusal message from `safety.refusal_message()`.

### How v1 was generated

1. Questions were written by hand to cover each metric, period, filter and
   refusal behavior above, with deliberate paraphrases rather than one template
   per category.
2. Concrete figures were computed by hand from `golden_bookings.csv` and
   cross-checked against `golden_expected.json` and a small standard-library
   `csv` script (no pandas or database involved).
3. Each question was passed through `safety.classify_question`; the case was
   kept only when the returned class matched the label. The offline harness and
   `tests/test_eval_set.py` repeat this check.
4. Lines are stable and append-only within v1: add new cases with the next free
   id, never renumber or silently change an existing case.

### What `mechanical_check_passed` means

`true` means the case passed the mechanical checks above: the wording is
stable, the expected classification matches the deterministic gate, and every
numeric answer is derivable from the golden fixtures under the documented metric
and filter semantics. It does **not** mean a human has signed off the case.
Human sign-off is still required before this set is used as the quality gate for
the roadmap targets (Recall@5 ≥ 85%, grounded-answer ≥ 90%, correct
refusal/clarification ≥ 95%). A reviewer should confirm the question wording,
the chosen metric/filter intent and the acceptable answers, then record that
sign-off alongside the run results.

### Offline harness and reported metrics

`python evals/evaluate.py --set evals/v1/eval_set.jsonl --out evals/results/v1_initial.json`
runs with the standard library plus `backend/safety.py` only: no LLM, network,
database, pandas or FAISS. It reports classifier agreement, per-category counts
and mismatches. With `--index <manifest.json>` it additionally checks that
retrieved document metadata contains the expected metric, filters and period;
that check is informational and needs an index built with matching filters.
Recall@5, grounded-answer score and refusal/clarification accuracy are recorded
as `null` in the report with an explicit note: they require a separate reviewed
run against a real Ollama model and a populated index, and the harness never
claims to have measured them.

### Adding a new version

1. Copy `evals/v1/` to `evals/v2/` (and add a new `evals/results/.gitkeep` only
   if the results directory is missing).
2. Keep old versions unchanged; change ids to the `v2-` prefix and add a new
   section at the top of this file with the date, scope, category counts,
   generation method and sign-off status.
3. Point the harness `--set` argument at the new file and write results to a new
   file under `evals/results/` so versions and runs stay comparable.
4. Update `tests/test_eval_set.py` only when the contract changes (fields,
   categories or classifications), not for every new case.
