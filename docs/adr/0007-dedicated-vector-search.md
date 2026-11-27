# ADR-0007: Dedicated vector search

- **Status:** proposed — not approved; no scale-out in v1 per D6 (2026-11-27)
- **Date:** 2026-11-26
- **Deciders:** human owner required (for any future flip)
- **Roadmap reference:** Phase 4 "Scale-out options" (P2); Phase 5 extension candidates

> **Decision note (D6, 2026-11-27):** no scale-out was approved for v1; local FAISS remains in
> force. All gate thresholds below remain **PROPOSED** and are not approved numbers. A future flip
> requires Gate 0 + Gate 1 evidence and a new/superseding ADR to ADR-0004.

## Context

Retrieval currently uses one local FAISS index in the backend process.
`backend/rag.py` builds documents from the shared metric layer, embeds them with
local Ollama (`nomic-embed-text:latest`), writes to a temporary `.faiss-*`
directory and atomically swaps it into `settings.faiss_index_dir` (default
`faiss_index`, gitignored) under a process-wide lock; reads see either the old or
the new index, never a half-written one. `docker-compose.yml` has no vector
database service, credentials, or backup job for one.

ADR-0004 accepts local FAISS for v0.2/v0.3 and defines re-evaluation triggers.
The only retrieval numbers in the repository come from
`docs/RETRIEVAL_EXPERIMENTS.md`, which explicitly states that they are offline
proxies, NOT real-embedding results: the "vector" strategy is token overlap and
the perfect metadata scores use oracle metadata and golden-fixture aggregates.
`docs/PERFORMANCE.md` records no performance measurements at all. The eval set
in `evals/VERSION.md` still requires human sign-off. There is therefore no
measured evidence that a dedicated vector store is needed.

The full baseline, trigger signals and required measurements are in
[docs/scaleout/EVALUATION.md](../scaleout/EVALUATION.md); the measurable gates
are in [docs/scaleout/DECISION_GATES.md](../scaleout/DECISION_GATES.md).

## Decision

Proposed default: **keep local FAISS and do not introduce a dedicated vector
database.** This option is **NOT implemented** and requires measurement plus
human sign-off.

If the owner confirms that Gate 0 and Gate 1 in `DECISION_GATES.md` have passed,
the change must be approved by a **new, superseding ADR to ADR-0004** before any
code, configuration, Compose service, credential, or migration work starts
(ROADMAP section 9). No product, provider, or deployment choice is made here.

## Consequences

- Local FAISS keeps the stack small: no new service, credential, or
  backup/restore path, and the existing atomic swap/lock behavior is preserved.
- Full rebuilds and in-process indexing remain a scaling limit until the gates
  are met; concurrency protection and corruption/stale recovery must stay in
  place regardless of the eventual store.
- A dedicated store would add operational cost and a failure mode that must
  fail readiness rather than serve evidence-free answers.
- Score semantics may differ from the L2 distance assumed by the current
  relevance gate (`RAG_SCORE_IS_DISTANCE=true`); this must be verified, not
  assumed.
- Any embedding-model change changes vector dimensions and requires a full
  rebuild plus a real-embedding evaluation before rollout.

## Re-evaluation trigger

Revisit when all Gate 0 prerequisites and every Gate 1 condition are satisfied
with recorded evidence: latency/rebuild/footprint need, real-embedding quality
non-regression, citation equivalence, tenant isolation and loud failure on
outage. The offline proxy numbers alone never trigger a change.

## Human input required

- Named owner and sign-off date.
- Confirmation or replacement of every **PROPOSED** threshold in Gate 1.
- Approved latency/rebuild budgets, agreed dataset size and concurrency target,
  and the real-embedding evaluation result on the signed-off eval set.
- Decision on whether a managed or self-hosted store is acceptable at all,
  including backup/restore, credential and cost ownership.

## Alternatives considered

- **Keep local FAISS:** current accepted baseline; retained until measured need
  exists.
- **Dedicated vector database (managed or self-hosted):** potentially better
  filtering and scale-out, but unmeasured need and significant operational cost;
  deferred.
- **PostgreSQL vector extension:** co-locates vectors with bookings but still
  needs migration and measurement; not justified by current load.

## Status note

Nothing in this ADR authorises implementation. Until it is signed by a named
owner, the roadmap checkbox remains open and local FAISS remains in force under
ADR-0004.
