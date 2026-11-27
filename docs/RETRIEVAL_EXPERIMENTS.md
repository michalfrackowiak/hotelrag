# Retrieval experiments (offline proxy)

This report records the Phase 2 retrieval comparison. The harness
[`evals/retrieval_experiments.py`](../evals/retrieval_experiments.py) measures
Recall@k for four strategies on the 91 `supported` cases of the versioned eval
set (`evals/v1/eval_set.jsonl`) against a deterministic 36-document corpus built
from `tests/fixtures/golden_expected.json`.

> **These are offline proxy measurements, NOT real-embedding results.** The
> `vector` strategy is a token-overlap stand-in for Ollama embeddings, the
> corpus is golden-fixture aggregates rather than a populated FAISS index, and
> the metadata-aware strategies use the eval set's *expected* metric/filters/
> period as an oracle. The numbers show the shape of the trade-off; they are
> not evidence about production retrieval quality. Final configuration **must**
> be confirmed with real Ollama embeddings (`nomic-embed-text`) on the approved
> eval set before changing production retrieval in `backend/rag.py`.

## Measured Recall@k (hits / 91 supported cases)

| Strategy | Recall@1 | Recall@3 | Recall@5 | Recall@10 |
|---|---:|---:|---:|---:|
| `vector` (lexical PROXY) | 0.8462 (77) | 0.8901 (81) | 0.9011 (82) | 0.9231 (84) |
| `metadata_filtered` (oracle) | 1.0000 (91) | 1.0000 (91) | 1.0000 (91) | 1.0000 (91) |
| `hybrid` | 1.0000 (91) | 1.0000 (91) | 1.0000 (91) | 1.0000 (91) |
| `hybrid_reranked` | 1.0000 (91) | 1.0000 (91) | 1.0000 (91) | 1.0000 (91) |

Relevance is "at least one document whose `metadata.metric` is in
`expected_metrics`". `expected_filters` and `expected_period` drive the
metadata filter, the hybrid boost and the exact-match rerank stage. The full
measurements, including the per-category breakdown, are in
[`evals/results/retrieval_comparison.json`](../evals/results/retrieval_comparison.json).

### Per-category Recall@5

| Category | Cases | `vector` | Metadata-aware strategies |
|---|---:|---:|---:|
| revenue | 15 | 0.8000 | 1.0000 |
| cancellation | 13 | 1.0000 | 1.0000 |
| adr | 11 | 0.8182 | 1.0000 |
| lead_time | 11 | 0.9091 | 1.0000 |
| stay | 10 | 0.9000 | 1.0000 |
| geography | 10 | 1.0000 | 1.0000 |
| monthly | 9 | 1.0000 | 1.0000 |
| filters | 12 | 0.8333 | 1.0000 |

## What the numbers say

- **Best measured Recall@5 is 1.0000 (91/91)**, shared by `metadata_filtered`,
  `hybrid` and `hybrid_reranked` — a three-way tie that also holds at k=1, 3
  and 10. This is an oracle upper bound, not an achievable production result.
- The lexical-only proxy reaches **0.9011 at k=5** and **0.9231 at k=10**, so it
  already clears the roadmap's ≥85% Recall@5 proxy target, but the weakest
  slices are revenue (0.80), adr (0.8182) and combined filters (0.8333). Those
  are the slices to watch when the run is repeated with real embeddings.
- **k:** going from k=1 to k=5 gains 5.5 points for the proxy (0.8462 → 0.9011);
  going from k=5 to k=10 gains another 2.2 points. The metadata-aware
  strategies are already at 1.0 at k=1. **Recommend a default k of 5**: it
  captures most of the proxy gain without doubling the context size, and no
  strategy in this measurement benefits from k=10. This is a recommendation
  only — `RAG_RETRIEVAL_K` in `backend/rag.py` is unchanged.
- **Metadata filtering:** the oracle filter adds 9.9 points at k=5 over the
  lexical proxy (0.9011 → 1.0000) and fixes every per-category gap. It is worth
  *testing* in production, but only if query metadata can be derived reliably;
  the harness assumes perfect metadata, which a real query parser will not
  have.
- **Reranking:** `hybrid_reranked` matches `hybrid` exactly at every k, giving
  **0 additional measured recall**. On these numbers there is no evidence to
  enable a reranking stage; it needs a real-embedding run with harder cases
  before it can be justified.

## Data-quality guard

The harness exits nonzero when fewer than 100 **total** evaluation cases are
present, matching the roadmap's "at least 100 reviewed questions" requirement.
Version 1 has 110 total cases (91 `supported`), so the documented command
succeeds and prints a note about the supported-case count. Model-quality gates
(Recall@5/grounding/refusal) still require human-reviewed sign-off and a real
embedding run; the guard can be tightened with `--min-total-cases`.

## Regenerate

```bash
python evals/retrieval_experiments.py --set evals/v1/eval_set.jsonl --out evals/results/retrieval_comparison.json
```

The command is standard-library only: no LLM, network, database, pandas or
FAISS. `tests/test_retrieval_experiments.py` checks determinism, Recall@k
bounds, that metadata filtering never decreases recall, and the report schema.
