# Scale-out options evaluation (Phase 4 P2 extension planning)

> **Status:** Evaluation only. All four options below are **NOT implemented** and
> each requires measurement plus human sign-off before any code, configuration,
> or infrastructure changes.
>
> **Roadmap reference:** Phase 4 "Scale-out options" (P2), Phase 5 "Optional
> managed AI providers" (P2), and section 9 "Delivery workflow and definition of
> done" (ADR before changing vector storage, background-job infrastructure, or
> model-provider architecture).
>
> **No benchmark or load test was executed for this evaluation.** Nothing in
> this document is an observation from a new run; the only numbers quoted are
> figures already recorded in this repository, and each is labelled with its
> source and its limitation.

This document compares four possible scale-out options against the current
prototype. Gate thresholds are **PROPOSED** and require a named owner's
sign-off; they live in [DECISION_GATES.md](DECISION_GATES.md), together with the
decision-record template and the required ADR workflow. The purpose here is to
state what we know, what would have to be measured, and why each option stays
closed for now — not to recommend immediate work.

## Current baseline (verified against the repository)

| Area | Current state | Source |
|---|---|---|
| Vector search | Local FAISS via `langchain_community.vectorstores.FAISS`; `FAISS.from_texts(...)` builds the store and `save_local` writes `index.faiss` / `index.pkl` to `settings.faiss_index_dir` (default `faiss_index`, gitignored). The default flat store uses L2 distance (lower is better); retrieval depth `RAG_RETRIEVAL_K` defaults to 4. | `backend/rag.py`, `backend/config.py`, ADR-0004 |
| Index reliability | Rebuilds are serialized by a process-wide lock, written to a temporary `.faiss-*` directory and atomically renamed into place with `os.replace`, keeping the previous index as a backup. `NOTIFY` bursts are debounced; incremental updates merge only documents whose period identity is known. Recovery mode is `rebuild` (or `fail`). | `backend/rag.py`, `backend/config.py`, README "Index reliability" |
| Database | One PostgreSQL 16 `db` service backed by the named Docker volume `postgres_data`; no read replica, no pooling service, no separate analytics database. SQL aggregates exist as opt-in builders but chart callers have not been switched over. | `docker-compose.yml`, `docs/PERFORMANCE.md` |
| Storage/artifacts | Named Docker volumes only (`postgres_data`, `ollama_data`). The read-only `./Datasets` bind mount supplies CSVs. On-disk CSV sizes are roughly 16.7 MB (raw), 4.0 MB (cleaned) and 0.25 MB (5k sample); these are file sizes, **not** backup or volume measurements. No object-store service or SDK is present. | `docker-compose.yml`, `README.md`, `Datasets/` |
| Model providers | Local Ollama only. `LLM_PROVIDER` accepts only `ollama`; `nomic-embed-text:latest` for embeddings and `phi4:latest` for generation. A Compose `ollama` profile is optional and its models persist in `ollama_data`. Provider settings are configurable, but some are validated metadata only. | `backend/config.py`, `backend/rag.py`, `docs/PROVIDERS.md`, ADR-0006 |
| Retrieval evidence | `docs/RETRIEVAL_EXPERIMENTS.md` reports an **offline proxy** comparison on the 110-case set (91 supported): lexical vector proxy Recall@5 = 0.9011; metadata-filtered, hybrid and hybrid-reranked all reach 1.0, but those use **oracle** expected metadata and golden-fixture aggregates. These are **explicitly NOT real-embedding results**: the corpus is not a populated FAISS index and the proxy is token overlap, not `nomic-embed-text`. Production retrieval is unchanged, and `evals/VERSION.md` still requires human sign-off before the set is used as a quality gate. | `docs/RETRIEVAL_EXPERIMENTS.md`, `evals/VERSION.md`, ADR-0004 |
| Performance evidence | `docs/PERFORMANCE.md` states that **no performance measurements have been captured** on the reference dataset/hardware; it offers an `EXPLAIN (ANALYZE, BUFFERS)` recipe and marks every index usage note as expected/unmeasured. Phase 4 "Capacity validation" is expected to record capacity-test results; no such numbers are available in this evaluation. | `docs/PERFORMANCE.md`, ROADMAP Phase 4 |

Because the retrieval figures are proxies and the performance figures do not
exist yet, none of the four options can be justified by the evidence currently
in the repository.

## Option 1 — Dedicated vector search

**Current baseline.** One local FAISS index in the backend process/filesystem,
built from the shared metric layer and swapped atomically (see the table
above). ADR-0004 accepts this choice for v0.2/v0.3 and defines re-evaluation
triggers; no vector database service or credentials exist in Compose.

**Trigger signals to look for.**

- Retrieval p95 latency, at an agreed concurrency and dataset size, exceeds the
  agreed answer-latency budget while `k` and the eval set are held constant.
- Index rebuild time or resident index size grows beyond what one in-process
  index can refresh within the agreed maintenance window.
- Concurrency or tenant-isolation requirements make a single shared index
  unsafe (ADR-0003 decided single-tenant for v1; multi-tenancy is out of scope).
- Real-embedding evaluation shows retrieval below the roadmap targets and
  metadata filtering / hybrid scoring cannot close the gap.

**Required measurements (all still to be collected).**

1. Recorded retrieval latency distribution (p50/p95/p99) at defined `k` and
   concurrency, with the hardware, dataset version and index version recorded.
2. Index build time and peak memory/disk footprint for a full rebuild and for
   an incremental merge, plus the failure/rollback time.
3. Real `nomic-embed-text` Recall@5, grounding and refusal/clarification scores
   on the human-signed-off eval set; the offline proxy numbers are not a
   substitute.
4. A canary comparison against the same queries on the local index, including
   citation/provenance equivalence and tenant-filter behavior.

**Expected benefits.** Managed persistence and filtering, independent scaling
of search from the API process, and potential latency headroom at high query
volume.

**Risks.** A new service, credentials, backup/restore and upgrade burden; a new
failure mode that must not be reported as healthy; different score semantics
(the current relevance gate assumes L2 distance); index/model version coupling;
and the risk of "solving" a quality problem that is actually an eval-set or
embedding-model problem.

**Status: NOT implemented — requires measurement + human sign-off.** Keep local
FAISS. Any switch must first satisfy the gates in
[DECISION_GATES.md](DECISION_GATES.md) and be recorded as a superseding ADR to
ADR-0004 (ROADMAP section 9).

## Option 2 — Read replicas

**Current baseline.** A single PostgreSQL 16 service in Compose with one named
volume (`postgres_data`). All reads — analytics, row-level pagination and the
RAG source read — and all writes share that primary; no replica or read/write
routing exists.

**Trigger signals to look for.**

- Single-DB contention: sustained writer CPU/connection saturation, lock waits,
  or analytics p95 above the agreed budget under the agreed concurrent-user
  target.
- A measured read-heavy ratio where read workloads measurably delay imports,
  notification-driven rebuilds or Analytics writes.
- Backup/restore or maintenance windows that cannot be met with one database
  (but note that a replica is **not** a backup; restore drills remain required).

**Required measurements.**

1. Query mix and read:write ratio by endpoint, plus recorded p50/p95/p99 for the
   analytics and import paths at agreed concurrency.
2. PostgreSQL signals: `pg_stat_activity` connection counts, wait events/lock
   waits, buffer hit ratio, and `EXPLAIN (ANALYZE, BUFFERS)` output using the
   recipe in `docs/PERFORMANCE.md`.
3. A test of the opt-in SQL aggregate helpers versus the current Pandas path
   before attributing cost to the database alone.
4. Expected replication lag under the same load and the application's tolerance
   for stale reads (analytics charts and RAG documents must not silently
   disagree).

**Expected benefits.** Offload read-heavy analytics from the writer, isolate
reporting spikes, and provide a warmer failover candidate if the platform
supports promotion.

**Risks.** Replication lag producing stale citations or chart values, read/write
routing complexity in `backend/repository.py`, extra database instances and
backups, and no guarantee of correctness until authorization enforcement is
enabled with verified claims (ADR-0002 matrix approved, off by default pending
D1) and single-tenant scoping is preserved (ADR-0003 accepted).

**Status: NOT implemented — requires measurement + human sign-off.** Keep the
single primary. Add an ADR before introducing replica routing, even if the
application code change looks small.

## Option 3 — Object storage

**Current baseline.** Persistence is the named Docker volumes `postgres_data`
and `ollama_data`, plus a read-only `./Datasets` bind mount and a gitignored
local `faiss_index` directory. There is no bucket, object-store client,
lifecycle policy, or object-store credential anywhere in the repository.

**Trigger signals to look for.**

- Backup size and restore duration exceed the agreed recovery-time objective;
  the backup/restore procedure in `docs/resilience/` becomes impractical on a
  single volume.
- Dataset, export, index-artifact or evaluation-artifact volume grows beyond
  what local disks and the current image/build workflow can hold.
- Multi-site or team-wide artifact sharing is required with access control that
  named volumes cannot provide.

**Required measurements.**

1. Actual `pg_dump` size and restore drill duration, plus volume usage growth
   over time (the CSV file sizes above are not a backup measurement).
2. Count and size of generated artifacts (exports, indexes, evaluation runs)
   and their retention/legal-hold requirements.
3. Measured cost, throughput and failure behavior of a candidate store in a
   staging environment, including restore verification.
4. Confirmation that data-classification and encryption/retention requirements
   (ADR-0001/0002/0003, `docs/DATA_PROTECTION.md` and `docs/RETENTION.md`)
   permit leaving the
   machine.

**Expected benefits.** Durable, versioned artifacts independent of container
lifecycles, easier sharing and lifecycle policies, and a path to offloading
large datasets/exports.

**Risks.** New credentials/secrets and network egress, eventual consistency,
hidden cost, a new restore path that must be drilled, and accidental exposure
of booking or guest data if redaction and retention rules are missing.

**Status: NOT implemented — requires measurement + human sign-off.** Keep named
volumes. Any migration needs a new ADR plus a tested restore drill before it is
treated as a backup.

## Option 4 — Remote model providers

**Current baseline.** Ollama is the only implemented provider:
`LLM_PROVIDER=ollama` is the sole accepted value and any other value fails
fast. Embeddings use `nomic-embed-text:latest`, generation uses `phi4:latest`,
and the optional Compose profile keeps models in `ollama_data`. ADR-0006 is
accepted for v1 as local Ollama only; remote providers are not permitted by
owner decision 2026-11-26. `docs/PROVIDERS.md` lists the policy, redaction,
evaluation, behavioral-invariant and rollback requirements for any remote
option, which are **not yet satisfied**. The provider abstraction is a
configuration surface, not a second integration.

**Trigger signals to look for.**

- A recorded quality, latency or cost gap against the reviewed eval set that
  local Ollama cannot close on the agreed hardware.
- Confirmed policy approval for sending prompts/context off-machine, with named
  allowed data classifications and budgets.
- A requirement for provider diversity during local-model outages, with an
  agreed fallback policy.

**Required measurements.**

1. A model-backed evaluation run on the human-signed-off eval set (not the
   offline proxy) comparing grounding, citation, and refusal/clarification
   scores against the current Ollama baseline.
2. Recorded p95 end-to-end answer latency and error rate at agreed concurrency,
   including timeout/retry behavior.
3. Cost per 1,000 answered questions under expected token limits and quotas,
   with the provider/model/prompt/index versions attached to the results.
4. Evidence that no secrets, credentials, guest PII or unnecessary booking
   content leave the machine, plus a tested rollback to Ollama.

**Expected benefits.** Alternative quality/latency/cost profiles and a possible
fallback during local-model outages.

**Risks.** Data-governance violations, recurring cost, network egress and new
failure modes; provider-specific score semantics breaking the L2-based evidence
gate; different embedding dimensions forcing a full index rebuild; and silent
answer drift if prompts/models/indexes are not versioned together.

**Status: NOT implemented — requires measurement + human sign-off.** Keep local
Ollama: ADR-0006 is accepted for v1 as Ollama-only, and remote providers are not
permitted by owner decision 2026-11-26. Any change requires a superseding ADR and
the gates in [DECISION_GATES.md](DECISION_GATES.md) to pass.

## Evidence and sign-off rules

1. **No proxy as proof.** The `docs/RETRIEVAL_EXPERIMENTS.md` figures are
   explicitly offline proxies and are NOT real-embedding results. A real
   Ollama-backed run on the human-signed-off eval set is required before
   retrieval or provider claims are treated as measurements.
2. **No estimates as measurements.** Follow `docs/PERFORMANCE.md`: record
   dataset size, hardware, filter mix and timestamp alongside every number;
   leave unmeasured cells empty.
3. **ADR first.** ROADMAP section 9 requires an ADR before changing vector
   storage, background-job infrastructure, or model-provider architecture.
   The same discipline applies to database routing and storage location; see
   the proposed records in `docs/adr/` (0007–0010) and the workflow in
   [DECISION_GATES.md](DECISION_GATES.md).
4. **One owner, one record.** The named owner records the decision, evidence,
   thresholds and sign-off date in the decision template, then (if approved)
   in an ADR; until then the option stays closed.

## No changes made

This evaluation adds documentation and a documentation contract test only. No
application code, configuration, Compose service, dependency, ADR decision,
roadmap checkbox or benchmark result was changed or produced.
