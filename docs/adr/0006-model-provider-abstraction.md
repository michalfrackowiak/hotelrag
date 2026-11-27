# ADR-0006: Model-provider abstraction

- **Status:** accepted for v1 — local Ollama only; remote providers not permitted
- **Date:** 2026-11-25 (provider policy decided 2026-11-26)
- **Deciders:** repository owner (2026-11-26)
- **Roadmap reference:** Phase 2 "Provider abstraction", Phase 5 "Optional managed AI providers"

## Context

The RAG pipeline currently uses Ollama only. `backend/rag.py` instantiates
`OllamaEmbeddings` and `OllamaLLM` directly, with model names
`nomic-embed-text:latest` and `phi4:latest` and a base URL from
`settings.ollama_base_url` (default `http://localhost:11434`, set to
`http://ollama:11434` in Compose). Model names and the base URL are already
environment-configurable, but embedding dimensions, temperature, timeouts,
retries, and token limits are not. The prompt is an inline string in
`update_insights()`, and the index is fully rebuilt on each update.

Provenance is already structured: `backend/provenance.py` builds dataset
version, source, filters, metric/dimension names, period, UTC generated_at,
and app version, which RAG documents and citations carry. The eval set
(`evals/VERSION.md`) has 110 cases that pass mechanical checks; owner approval
(D4) is still required before any quality gate, and the retrieval experiments
are explicitly offline proxies, not real-model results.

The roadmap requires configuring model parameters without code changes,
versioning prompts/models/indexes/evaluations together, and — before any
managed provider is used — governance, redaction, and evaluation. Phase 5 lists
optional managed providers as a P2 candidate.

## Decision

Decision (accepted for v1, D5/D6): a **provider-abstraction configuration
surface** with **local Ollama as the only implemented and permitted provider**:
remote providers are not allowed in v1 (D5), and no scale-out is approved (D6).

- Select the provider via configuration (environment), with Ollama as the
  default; managed providers are optional and must be explicitly enabled.
- Make model name, embedding dimensions, temperature, timeouts, retries, and
  token limits configurable without code changes (extend `backend/config.py`).
- Externalize and version prompts alongside model and index versions; record
  the active prompt/model/index configuration in provenance and evaluation
  results so a change can be rolled back (per the roadmap's versioning and
  rollback requirements).
- Require a redaction/privacy review and an evaluation run on the reviewed eval
  set before enabling any managed provider that would receive prompts or
  data-derived content; never send secrets or unnecessary personal data to a
  provider.
- Keep the deterministic safety gate and citation requirements independent of
  the provider.

This decision is recorded ([DECISIONS.md](../../DECISIONS.md), D5): Ollama-only
for v1. Phase 2 P1 shipped the configuration surface only (see below); prompt
externalization and managed providers are not implemented and are barred by D5
until a new/superseding ADR and governance evidence exist.

## Implemented configuration surface (Phase 2 P1)

`backend/config.py` now exposes and validates, without code edits:

| Setting | Default | Validation |
|---|---|---|
| `LLM_PROVIDER` | `ollama` | only `ollama` accepted; other values raise a clear error naming this ADR |
| `OLLAMA_BASE_URL`, `OLLAMA_EMBEDDING_MODEL`, `OLLAMA_LLM_MODEL` | `http://localhost:11434`, `nomic-embed-text:latest`, `phi4:latest` | existing string settings, unchanged |
| `OLLAMA_EMBEDDING_DIMENSIONS` | unset | positive int or unset; validated but no runtime effect (metadata only) |
| `OLLAMA_TEMPERATURE` | `0.0` | finite, `0..2` |
| `OLLAMA_REQUEST_TIMEOUT_SECONDS` | `120.0` | finite, `> 0`, at most `3600`; validated but no runtime effect (metadata only, no constructor field in 0.2.3) |
| `OLLAMA_MAX_RETRIES` | `2` | integer `0..5`; validated but no runtime effect (metadata only) |
| `OLLAMA_MAX_TOKENS` | unset | positive int or unset |
| `OLLAMA_KEEP_ALIVE` | unset | non-blank string or unset/blank; generation only (embeddings forbid it in 0.2.x) |
| `RAG_RETRIEVAL_K` | `4` | integer `1..20` |

`backend/rag.py` centralizes client construction in `_build_embeddings()` and
`_build_llm()`. Each passes only an allowlist of kwargs known to be valid for
the pinned `langchain_ollama==0.2.3` API; settings without a supported
constructor field (`OLLAMA_EMBEDDING_DIMENSIONS`,
`OLLAMA_REQUEST_TIMEOUT_SECONDS`, `OLLAMA_MAX_RETRIES`, and `keep_alive` for
embeddings) are intentionally not forwarded, avoiding a validation error. Those
three settings are validated but currently have no runtime effect. Retrieval reads
`settings.rag_retrieval_k` instead of a hardcoded constant. Response schemas,
citations, provenance, the deterministic safety gate, sessions, atomic index
replacement and failure propagation are unchanged. Dispatch remains Ollama-only;
no provider selection logic or integration was invented.

The full setting table, change procedure and governance requirements are in
[docs/PROVIDERS.md](../PROVIDERS.md). The prompt is still an inline template in
`rag.py` and is not versioned; provider/model/prompt/index versions must be
recorded with evaluation results and releases as described there. Owner
approval is still required (D4/D5) for any managed provider, the redaction
policy and the quality-gate thresholds; no numbers are approved today.

## Consequences

- An abstraction adds an interface and tests, but avoids scattering provider
  SDK calls through `rag.py` and enables offline fakes (already used in RAG
  integration tests).
- Managed providers introduce network egress, cost, data-governance review,
  and new failure modes; timeouts/retries and degraded behavior must be
  explicit and bounded.
- Different embedding models imply different dimensions and require a full
  index rebuild; prompt/model/index changes must be versioned and evaluated
  together to avoid silently changing answers.
- Provider-specific scores may not be L2 distances; the relevance gate
  (`RAG_SCORE_IS_DISTANCE`/threshold) must be verified per provider.
- Evaluation results must include the provider/model/prompt/index version to
  stay comparable, and owner approval (D4) is still required before quality gates.

## Decision recorded; governance inputs for any future provider

D5 permits only local Ollama in v1; no provider change is pending sign-off.
A future provider requires a new/superseding ADR and these inputs:

- **Which providers are allowed by policy:** none is allowed today; a future
  decision must name providers and data classifications explicitly.
- Data-redaction and retention requirements for prompts/context sent to any
  external provider, plus who approves the policy.
- Budget/token quotas and rate limits, and whether Ollama must remain a
  mandatory local fallback during provider outages.
- Named owner and a recorded new/superseding decision before any provider flip.

## Alternatives considered

- **Keep Ollama hardcoded:** simplest, but blocks the roadmap's configurable
  parameters and optional managed providers; rejected.
- **Adopt a managed provider as the default:** better quality/latency options,
  but conflicts with "local-first, provider-flexible" and is barred by D5
  without a new/superseding ADR and governance evidence.
- **Abstract only generation, not embeddings:** rejected because embedding
  model changes affect index dimensions and retrieval quality and must be
  governed by the same versioning discipline.
