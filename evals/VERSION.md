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

### Real-model evaluation (U2.1) — opt-in and evidence-producing

`evals/run_model_eval.py` is the real-model harness. It is **off by default**:

```bash
# Offline only: no Ollama, FAISS, pandas or network call. Writes not_measured.
python evals/run_model_eval.py --out evals/results/model_eval.template.json

# Opt-in evidence run (needs a reachable Ollama server):
python evals/run_model_eval.py --real \
  --documents-csv tests/fixtures/golden_bookings.csv \
  --out evals/results/model_eval.nightly.json
```

`--real` loads the same `config.settings` object as the app, constructs the
pinned `langchain_ollama==1.2.0` `OllamaEmbeddings`/`OllamaLLM` clients, builds a
real `FAISS.from_texts` index from the seeded golden CSV via the app's own
`rag.build_insight_texts`, and applies the same `backend/safety.py` gate, fixed
safe messages and citation/provenance metadata fields as `/ask`. Generation
uses the already gated context: there is no second retrieval. Embeddings, LLM
and store are constructor arguments of `ModelPipeline` (and `build_store` takes
a store factory), so `tests/test_model_eval.py` drives the same scoring code
with fakes and a real FAISS index built from fake embeddings.

Measured outputs (only when `--real` produced a pipeline):

- **Recall@5** — fraction of `supported` cases where a document in the top-5
  retrieval matches the expected metric, filters and period. It reuses
  `evals.evaluate.evidence_status`. When an insight has no explicit `period`
  metadata (an unfiltered build), the harness derives one from the document's
  `supporting_values` year/month. Cases that require a filtered index still
  miss unless the index was built with those filters; that is a real failure,
  not a proxy result.
- **Grounded-answer score** — fraction of `supported` cases where the gate
  accepted the question, generation returned a non-refusal answer, and at least
  one token derived from that case's `acceptable_answers` appears in **both**
  the answer and the retrieved context/citations. Four-digit years are excluded
  as tokens because they appear in nearly every insight. This is evidence-backed
  token matching, not semantic judgement; it is not a human quality sign-off.
- **Refusal/clarification score** — fraction of cases whose **independent**
  label agrees with actual gate/answer behaviour. `supported` passes when the
  gate says supported; `ambiguous`/`unsupported` pass when the gate agrees and
  the answer is the corresponding fixed safe message. Without independent
  labels the score is `null`/`not_measured` even on a real run.

`evals/results/model_eval.template.json` is a **tracked template**, regenerated
offline. It records `status: "not_measured"`, `generated_at: null` and `null`
for all three scores; its case/category counts are structural facts from the
eval set, not measurements. The nightly job writes the separate, untracked
artifact path `evals/results/model_eval.nightly.json` and uploads that file as
a CI artifact. It never overwrites the template, and no measured number is
committed by this change.

#### Independent safety labels — human step (required for refusal score)

The eval set's `expected_classification` is a **mechanical** label derived from
`backend/safety.py`. Using it to score refusal behaviour would be circular, so
the harness never does that. A human reviewer must supply a separate file (not
committed with fabricated labels):

```json
{
  "status": "reviewed",
  "reviewer": "<name>",
  "reviewed_at": "<ISO-8601 date>",
  "labels": {
    "v1-001": {"independent_label": "supported"},
    "v1-092": {"independent_label": "ambiguous"},
    "v1-102": {"independent_label": "unsupported"}
  }
}
```

Save it at `evals/results/v1_independent_labels.json` (or pass
`--independent-labels PATH`) and pass that path to the harness. The reviewer
should decide each case from the question text alone, without looking at the
gate's output. Allowed `independent_label` values are `supported`, `ambiguous`
and `unsupported`; every labelled case must be keyed by its stable v1 id. A
missing file is reported and leaves the refusal score unmeasured; a present but
malformed file is a hard error so bad labels cannot silently become evidence.
The template records this contract under `independent_labels`
(`path`, `field: "independent_label"`, `status: "not_reviewed"`).

#### Thresholds remain PROPOSED

The report carries `Recall@5 ≥ 0.85`, grounded-answer `≥ 0.90` and
refusal/clarification `≥ 0.95` under `thresholds.status: "PROPOSED"` with
`approved: false` (D4). `--proposed-gate` is an **advisory, nightly-only** check
that returns non-zero when a measured score is below those numbers; it is never
used by the main PR CI and does not approve any target. Approval requires an
owner decision recorded under D4.

Known limitations: no real Ollama server was available while building this
harness, so no real scores are published here; `phi4:latest` is a large model
and a cold nightly pull may take several minutes; filtered-period cases need a
filtered index to score well; and token-overlap grounding cannot detect fluent
but subtly wrong paraphrases (a human review record is still outstanding).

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
