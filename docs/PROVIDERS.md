# Model provider configuration (ADR-0006)

## Scope and status

**Ollama is the only implemented model provider.** `LLM_PROVIDER` accepts only
`ollama`; any other value is rejected at startup with a clear error instead of
being silently ignored or substituted. **Non-Ollama providers are NOT
implemented** in this codebase. Adding one requires policy sign-off and an
explicit decision in [ADR-0006](adr/0006-model-provider-abstraction.md); no
integration is implied by the existence of `LLM_PROVIDER`.

All settings below are read from environment variables (copy `.env.example` to
`.env`) and validated by `backend/config.py` when the backend starts. Invalid
values fail fast with an explicit error naming the variable. No source edit or
package change is needed to tune any of them.

## Settings

| Environment variable | Default | Valid values | Where it applies |
|---|---|---|---|
| `LLM_PROVIDER` | `ollama` | only `ollama` (case-insensitive) | Selects the provider; other values are rejected (ADR-0006). |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | absolute http(s) URL string | Both embeddings and generation clients. |
| `OLLAMA_EMBEDDING_MODEL` | `nomic-embed-text:latest` | model tag string | Embedding client; changing it changes the vector space. |
| `OLLAMA_LLM_MODEL` | `phi4:latest` | model tag string | Generation client. |
| `OLLAMA_EMBEDDING_DIMENSIONS` | unset (`None`) | positive integer or unset | **Validated but currently has no runtime effect (metadata only).** Ollama derives dimensions from the model and the pinned SDK has no constructor field for them. |
| `OLLAMA_TEMPERATURE` | `0.0` | finite number `0..2` | Passed to both clients. `0.0` is deterministic; Ollama's implicit default was higher before this was configurable. |
| `OLLAMA_REQUEST_TIMEOUT_SECONDS` | `120.0` | finite number `> 0`, at most `3600` | Forwarded to `langchain_ollama==1.2.0` through `client_kwargs["timeout"]` on both clients, so a stalled Ollama host cannot hang `/ask`. |
| `OLLAMA_MAX_RETRIES` | `2` | integer `0..5` | Bounded retries for transient generation failures at the `/ask` chain-invocation boundary (the SDK has no retry constructor field). |
| `OLLAMA_MAX_TOKENS` | unset (`None`) | positive integer or unset | Generation `num_predict` (maximum generated tokens). Unset keeps the provider default. |
| `OLLAMA_KEEP_ALIVE` | unset (`None`) | non-blank string (for example `5m`, `1h`) or unset/blank | Generation only: passed to `OllamaLLM`; blank means "use the Ollama default". `OllamaEmbeddings` has no `keep_alive` field, so it is never forwarded to embeddings. |
| `RAG_RETRIEVAL_K` | `4` | integer `1..20` | Number of insights retrieved for answer context and citations. `/ask` passes the single gated result to the stuff-documents chain, so no second retriever can replace it; the history-aware retriever remains only as a fallback when no context is supplied. |

`rag.py` constructs the clients through `_build_embeddings()` and
`_build_llm()`. Each helper forwards **only** an explicit allowlist of kwargs
that are valid for the pinned `langchain_ollama==1.2.0` API: `model`, `base_url`,
`temperature` and `client_kwargs` (carrying the request timeout) for embeddings,
plus `keep_alive`, `num_predict` and `client_kwargs` for generation. Bounded
retries are applied at the `/ask` invocation boundary; embedding dimensions and
`keep_alive` for embeddings remain traceability-only because the SDK derives
them or forbids them. Removing an optional line from `.env` (or leaving it
unset) uses the provider default.

## Changing settings without code edits

```bash
cp .env.example .env
# edit .env, for example:
#   OLLAMA_TEMPERATURE=0.2
#   OLLAMA_MAX_TOKENS=1024
#   OLLAMA_KEEP_ALIVE=10m
#   RAG_RETRIEVAL_K=6
```

Restart the backend: settings are loaded once per process from the environment
and `.env`. Analytics-only deployments should keep `RAG_ENABLED=false`; the
provider settings then have no effect.

Changing the **embedding model** (or its configured dimensions) changes the
vector space: treat it as a full index rebuild and re-run evaluation before
rollout. The default `RAG_INDEX_RECOVERY_MODE=rebuild` recovers a missing or
stale index, but a deliberate model change should be planned, not left to
recovery. Generation-only changes (temperature, token limit, keep-alive) reuse
the existing index. The timeout is forwarded to both Ollama clients and retries
bound transient generation failures at `/ask`; embedding dimensions remain
traceability metadata because the SDK derives them from the model.

## Versioned prompt, model and index traceability

- The prompt is currently an inline template in
  `backend/rag.py::_build_qa_chain()`. It is **not yet externalized or
  versioned**; ADR-0006 retains prompt versioning as future work requiring
  sign-off. Do not describe the current prompt as versioned.
- Structured provenance (`backend/provenance.py`) already carries dataset
  version, source, filters, metric/dimension names, period, UTC generation time
  and app version on RAG documents and citations. It does **not** yet carry
  provider/model/prompt versions; keep provider versions in the release and
  evaluation records described below rather than claiming provenance covers
  them.
- Record the following manually with every evaluation run, release note and
  index artifact so results stay comparable and rollbacks are possible (the app
  does not emit provider settings automatically):
  `LLM_PROVIDER`, `OLLAMA_EMBEDDING_MODEL`,
  `OLLAMA_EMBEDDING_DIMENSIONS`, `OLLAMA_LLM_MODEL`, `OLLAMA_TEMPERATURE`,
  `OLLAMA_MAX_TOKENS`, `OLLAMA_KEEP_ALIVE`, `RAG_RETRIEVAL_K`, the FAISS index
  directory/version and the prompt revision (currently the source commit of
  `backend/rag.py`). Add them to `evals/VERSION.md` and the JSON result file.
- Any change to those values is a model/config change: run the reviewed eval
  set, compare with the previous record, and keep the previous values ready for
  rollback. `evals/results/*.json` is informational only until a human signs
  off the set as a quality gate (see the README's "Retrieval evaluation").
- The relevance gate assumes L2 distance by default
  (`RAG_SCORE_IS_DISTANCE=true`). Provider-specific scores must be verified
  before they are used for evidence filtering.

## Requirements before any future provider

Non-Ollama providers are **not implemented** and require policy sign-off
(ADR-0006). Before one may be enabled, all of the following must be satisfied
and recorded in the ADR:

1. **Policy sign-off:** named decider, allowed data classifications, budget /
   token quotas, rate limits, and whether Ollama remains a mandatory local
   fallback.
2. **Redaction and privacy review:** prove that no secrets, credentials, guest
   PII or unnecessary booking content reach prompts or context; document
   transport, retention, deletion and network-egress rules. Never send secrets
   or unnecessary personal data to a provider.
3. **Evaluation:** run the reviewed evaluation set with the new provider,
   record the provider/model/prompt/index versions alongside the results, and
   show no regression in grounding, citation and refusal/clarification scores.
   Offline proxy results are not a substitute for a model-backed run.
4. **Behavioral invariants:** the deterministic safety gate (no model call for
   unsupported or ambiguous questions), response schema and citations,
   per-session isolation, atomic index replacement and explicit failure
   propagation must remain unchanged. A provider outage must not produce a
   healthy response with invented figures.
5. **Rollback:** a documented, tested path back to Ollama and the previously
   recorded index/model versions.

Until these are met, `LLM_PROVIDER` is the only provider-selection surface and
it accepts `ollama` alone.
