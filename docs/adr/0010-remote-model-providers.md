# ADR-0010: Remote model providers

- **Status:** proposed — not approved; remote providers not permitted (D5) and no scale-out in v1 (D6, 2026-11-27)
- **Date:** 2026-11-26
- **Deciders:** human owner required (for any future flip)
- **Roadmap reference:** Phase 5 "Optional managed AI providers" (P2);
  Phase 2 "Provider abstraction"; ADR-0006

> **Decision note (D5/D6):** remote providers are not permitted for v1 and no scale-out was
> approved (2026-11-27); ADR-0006 remains accepted for local Ollama. All gate thresholds below
> remain **PROPOSED** and are not approved numbers. A future flip requires Gate 0 + Gate 4 evidence
> and a new/superseding ADR.

## Context

`backend/config.py` accepts only `LLM_PROVIDER=ollama` and fails fast on any
other value. `backend/rag.py` builds `OllamaEmbeddings` (`nomic-embed-text:latest`)
and `OllamaLLM` (`phi4:latest`) from `settings.ollama_base_url`; the optional
Compose `ollama` profile keeps models in `ollama_data`. Provider settings are
configurable without code edits; timeout and retries are enforced at runtime
while embedding dimensions remain traceability metadata (see `docs/PROVIDERS.md`).

ADR-0006 is accepted for v1 as local Ollama only; by owner decision 2026-11-26
remote providers are not permitted. It lists the governance, redaction,
evaluation, behavioral-invariant and rollback requirements that are not yet
satisfied for any remote option. The eval set in `evals/VERSION.md` needs human
sign-off, and `docs/RETRIEVAL_EXPERIMENTS.md` explicitly says its proxy numbers are NOT
real-embedding results. No remote provider has been approved, contacted, or
configured, and no credential or endpoint is recorded anywhere.

The baseline and required measurements are in
[docs/scaleout/EVALUATION.md](../scaleout/EVALUATION.md); the measurable gates
are in [docs/scaleout/DECISION_GATES.md](../scaleout/DECISION_GATES.md).

## Decision

Proposed default: **keep local Ollama and do not enable any remote provider.**
This option is **NOT implemented** and requires measurement plus human sign-off.

If the owner confirms that Gate 0 and Gate 4 have passed, this decision must be
approved through ADR-0006 (or a superseding record) before any integration,
dependency, endpoint, credential, or provider-specific prompt change is made.
`LLM_PROVIDER` must not be broadened before that sign-off. No provider, model,
price, or data-processing agreement is selected here.

## Consequences

- Ollama stays the mandatory local baseline and fallback; no prompt or context
  currently leaves the machine, and there is no new egress or provider bill.
- A remote provider could improve quality, latency or cost profiles, but only
  if a real-model run on the signed-off eval set shows no regression in
  grounding, citations and refusal/clarification behavior.
- Governance risk is the strongest constraint: secrets, credentials, guest PII
  and unnecessary booking content must never reach a provider; retention,
  deletion and transport rules need a named approver.
- Provider scores may not be L2 distances, so the relevance gate
  (`RAG_SCORE_IS_DISTANCE`) must be verified; different embedding dimensions
  force a full index rebuild.
- Provider/model/prompt/index versions must be recorded with evaluation runs
  and releases; the prompt is currently an inline template and is not versioned.

## Re-evaluation trigger

Revisit when Gate 0 is complete and Gate 4 shows a real quality/latency/cost
benefit, with provider policy approval, redaction review, no evaluation
regression, and a tested rollback to Ollama. Offline proxy numbers never qualify.

## Human input required

- Named owner and sign-off date for any change to the ADR-0006 policy; v1 is
  Ollama-only by owner decision 2026-11-26, with no remote providers allowed.
- Confirmation or replacement of every **PROPOSED** threshold in Gate 4.
- Redaction, retention and egress policy approval, budget/token quotas, rate
  limits, and whether Ollama must remain a mandatory fallback.
- Rollback owner and drill date.

## Alternatives considered

- **Keep Ollama only:** current baseline; retained until policy and measurement
  justify a change.
- **Adopt a managed provider as default:** conflicts with "local-first,
  provider-flexible" and has no governance sign-off; rejected for now.
- **Abstract generation only:** rejected because embeddings change index
  dimensions and retrieval quality and need the same versioning discipline.

## Status note

Nothing in this ADR authorises implementation. ADR-0006 is accepted for v1 as
Ollama-only; until this record is signed by a named owner,
`LLM_PROVIDER=ollama` remains the only setting and remote providers are not
permitted.
