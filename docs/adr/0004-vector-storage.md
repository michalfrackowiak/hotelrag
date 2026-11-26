# ADR-0004: Vector storage (local FAISS vs dedicated vector DB)

- **Status:** accepted for v0.2/v0.3, with re-evaluation trigger
- **Date:** 2026-11-25
- **Deciders:** architecture baseline; revisit with measured evidence
- **Roadmap reference:** Phase 2 "Index reliability", Phase 4 "Scale-out options" (P2)

## Context

The current retrieval stack is local FAISS via `langchain_community.vectorstores.FAISS`.
`backend/rag.py` builds documents from the shared metric layer, embeds them with
`OllamaEmbeddings` (`nomic-embed-text:latest`) and rebuilds the entire index with
`FAISS.from_texts(...)`, then persists it to `settings.faiss_index_dir` (default
`faiss_index`, gitignored) via `save_local`. The index is an `IndexFlatL2` store,
so retrieval scores are L2 distances where lower is better; `RETRIEVAL_K` is
currently 4. The in-process globals `vector_store` and `qa_chain` are cleared on
shutdown, and startup fails loudly if the index cannot be initialized.

`docs/RETRIEVAL_EXPERIMENTS.md` reports an **offline proxy** comparison on the
110-case eval set (91 supported cases): lexical vector proxy Recall@5 = 0.9011
(0.9231 at k=10); metadata-filtered, hybrid, and hybrid-reranked strategies all
reach 1.0 at every k, but that is an **oracle upper bound** built from expected
metadata and golden-fixture aggregates, not production retrieval. The report
explicitly states that these are not real-embedding results and that production
retrieval must not change until confirmed with real Ollama embeddings. The eval
set itself (`evals/VERSION.md`) still requires human sign-off before it is used
as a quality gate.

The roadmap's Phase 2 "Index reliability" item (configurable location, atomic
replacement, concurrency protection, corruption/stale recovery) is still open;
Phase 4 lists dedicated vector search as a P2 scale-out option "only when
measurements justify them."

## Decision

**Keep local FAISS for v0.2 and v0.3.** Do not introduce a dedicated vector
database. Instead, complete the reliability work on the local index:

- configurable index location (already present as `faiss_index_dir`),
- atomic index replacement (build to a temporary directory, then swap) so a
  rebuild cannot expose a half-written index,
- concurrency protection during rebuilds and reads,
- recovery behavior for corrupted or stale indexes that fails readiness rather
  than serving bad context.

Retrieval configuration improvements (metadata filtering, hybrid scoring,
`k`) remain **experiments** until a run with real `nomic-embed-text` embeddings
and a populated index confirms them on the reviewed eval set. The offline proxy
numbers are evidence of the shape of the trade-off, not a production result.

This decision is accepted for the stated releases, not permanent.

## Consequences

- Local FAISS keeps the stack small: no new service in `docker-compose.yml`, no
  separate credentials, and the same volume/filesystem assumptions as today.
- Index rebuilds are currently full rebuilds and in-process; without atomic
  replacement and locking, concurrent requests can observe an inconsistent
  index. That gap must be closed before relying on the index in production.
- The index is shared by all callers today; if ADR-0003 enables multi-tenancy,
  the index needs tenant metadata filtering or per-tenant indexes.
- A dedicated vector DB would add operational cost and a new failure mode, so
  it is deferred until measured need exists.

## Re-evaluation trigger

Revisit this ADR (and write a superseding record if the decision changes) when
**any** of the following is observed:

- A real-embedding run on the human-reviewed eval set shows retrieval quality
  below the roadmap targets (Recall@5 ≥ 85%, grounding ≥ 90%) that cannot be
  fixed with metadata filtering or hybrid scoring.
- Measured index size, rebuild time, or concurrent query load (capacity
  validation in Phase 4) exceeds what a single local index can serve.
- Multi-tenant or high-availability requirements make a shared local index
  unsafe or impractical.

## Human input required

None to keep the current local-FAISS decision for v0.2/v0.3. Human sign-off of
the eval set and a real-embedding measurement are required **before changing
production retrieval or migrating storage**, as documented in
`docs/RETRIEVAL_EXPERIMENTS.md` and `evals/VERSION.md`.

## Alternatives considered

- **Dedicated vector database (e.g. managed or self-hosted vector store):**
  offers persistence, filtering, and scale-out, but adds a new service,
  credentials, backup/restore, and cost. Deferred per the roadmap's P2
  "only when measurements justify" guidance.
- **PostgreSQL vector extension:** would co-locate vectors with bookings, but
  still requires migration and measurement; not justified by current load.
- **Enable hybrid/reranking now:** the proxy shows no recall gain from reranking
  and the metadata strategies use oracle metadata; rejected until a real
  embedding run confirms value.
