# Scale-out decision gates (Phase 4 P2 extension planning)

> **Status:** Proposed process. Every threshold below is **PROPOSED** and must
> be confirmed or replaced by a named human owner before it is used. All four
> options are **NOT implemented** and require measurement plus human sign-off.
>
> **No benchmark or load test was executed for this evaluation.** This document
> defines what evidence would be required; it does not report observations.
>
> **Roadmap reference:** Phase 4 "Scale-out options" (P2), Phase 4 "Capacity
> validation" (P1), and section 9 "Delivery workflow and definition of done".
>
> **Decision note (D6, 2026-11-27):** no scale-out was approved for v1 — local
> FAISS, a single Postgres primary, named Docker volumes and Ollama remain in
> force. These gates and every threshold below stay **PROPOSED** and are
> actionable only under a future superseding decision after Gate 0 and the
> relevant Gate 1–4 evidence is recorded.

Gates are pass/fail checks, not suggestions. A gate is passed only when the
evidence exists, the value is recorded with its context (dataset version,
hardware, concurrency, timestamp), and the named owner signs the decision
record below. An unmeasured cell stays empty; a PROPOSED threshold is never
reported as a fact or as a completed test. The baseline and rationale for each
option are in [EVALUATION.md](EVALUATION.md).

## Gate 0 — prerequisites (all options)

Every option must pass all of these before its specific gates are considered:

| # | Gate | Evidence required | Status |
|---|---|---|---|
| G0.1 | Named owner and decision record | Owner name, date and this template filled in | NOT implemented — open |
| G0.2 | Capacity baseline exists | Capacity-validation output for the agreed dataset/hardware/concurrency, collected under Phase 4 P1. No such output is assumed here. | NOT implemented — open |
| G0.3 | Quality baseline exists | Human sign-off of the eval set (`evals/VERSION.md`) and a real-embedding run. The offline proxy in `docs/RETRIEVAL_EXPERIMENTS.md` is NOT real embeddings. | NOT implemented — open |
| G0.4 | ADR workflow started | New/superseding ADR per ROADMAP section 9, status "proposed — requires decision" until signed | NOT implemented — open |
| G0.5 | Rollback and runbook | Documented, tested return to the current local stack (local FAISS / single Postgres / named volumes / Ollama) | NOT implemented — open |
| G0.6 | Security and governance review | Data classification, redaction/retention, credentials handling and no new secrets in code or logs | NOT implemented — open |

## Gate 1 — Dedicated vector search

| Gate | Measurable condition | PROPOSED threshold (requires sign-off) | Evidence |
|---|---|---|---|
| G1.1 | Retrieval latency budget exceeded | p95 `/api/v1/ask` retrieval time **> 300 ms** at **20 concurrent** requests for **15 min**, with `k = 4` and a fixed index | Recorded latency distribution + concurrency/hardware/index version |
| G1.2 | Index rebuild budget exceeded | Full rebuild **> 10 min** or incremental merge **> 60 s** on the agreed dataset | Timed rebuild/merge logs, before and after change |
| G1.3 | Index footprint | Resident index **> 2 GiB** or disk footprint growing past the agreed maintenance window | `du`/memory observation at the agreed dataset size |
| G1.4 | Quality non-regression | Real-embedding Recall@5 **≥ 85%**, grounding **≥ 90%**, refusal/clarification **≥ 95%** on the signed-off eval set, with no slice regression | Real-embedding evaluation record (not the offline proxy) |
| G1.5 | Equivalence and isolation | Identical citations/provenance under tenant filters; zero cross-tenant exposure in tests | Negative tests per ADR-0003 |
| G1.6 | Failure behavior | Readiness fails loudly on store outage; no healthy answer without evidence | Integration test + runbook |

**Decision rule:** all of G0 and G1.1–G1.6 must pass; G1.1–G1.3 are evidence of
need, G1.4–G1.6 are safety conditions. Passing them still requires human
sign-off and a superseding ADR to ADR-0004 before any switch. Current status:
**NOT implemented — requires measurement + human sign-off.**

## Gate 2 — Read replicas

| Gate | Measurable condition | PROPOSED threshold (requires sign-off) | Evidence |
|---|---|---|---|
| G2.1 | Single-DB contention | Writer CPU **> 70%** sustained **15 min**, or connection slots **> 80%** of max, or p95 analytics/import latency above the agreed budget at **20 concurrent** users | `pg_stat_activity`, wait events, recorded latency |
| G2.2 | Read-heavy mix | Reads **> 5×** writes by endpoint count over a representative week, and a recorded correlation with write delays | Request logs + `EXPLAIN (ANALYZE, BUFFERS)` per `docs/PERFORMANCE.md` |
| G2.3 | SQL-path attribution | Opt-in `*_sql` helpers matched against Pandas outputs on golden fixtures before blaming the database | Golden-equivalence record |
| G2.4 | Staleness tolerance | Replica lag **< 5 s** at p95 under the same load, or an approved "reads may be stale" policy | Lag observation + product sign-off |
| G2.5 | Consistency of answers | Charts and citations agree on dataset version/filters after routing a read to a replica | Integration test |
| G2.6 | Backup distinction | Restore drill still passes on the primary; replica explicitly not counted as a backup | `docs/resilience/backup-and-restore.md` drill record |

**Decision rule:** G2.1 and G2.2 must show need; G2.3–G2.6 must pass;
G2.4's tolerance is a product decision and cannot be inferred from a number.
A new ADR is required before adding routing or a Compose service. Current
status: **NOT implemented — requires measurement + human sign-off.**

## Gate 3 — Object storage

| Gate | Measurable condition | PROPOSED threshold (requires sign-off) | Evidence |
|---|---|---|---|
| G3.1 | Backup size | `pg_dump` output **> 10 GiB**, or volume usage growing **> 20% per month** | Backup/volume observations with dates (CSV file sizes are not backup measurements) |
| G3.2 | Restore objective missed | Restore drill **> 4 h** or failing the agreed recovery-time objective | `docs/resilience/` drill record |
| G3.3 | Artifact volume | Generated exports/indexes/evaluation artifacts **> 50 GiB** or requiring sharing across sites | Inventory with sizes and retention classes |
| G3.4 | Data-policy approval | Named classification, encryption, retention, deletion and egress rules approved; no secrets or unnecessary PII in stored objects | Signed policy + `docs/DATA_PROTECTION.md` / `docs/RETENTION.md` |
| G3.5 | Restore verification | Candidate store restore drill passes with checksums/verification queries | Drill record |
| G3.6 | Cost and access control | Monthly cost and access model approved by owner | Signed decision record |

**Decision rule:** G3.1–G3.3 establish need; G3.4–G3.6 are mandatory. Named
volumes remain the storage path until every gate passes. Current status:
**NOT implemented — requires measurement + human sign-off.**

## Gate 4 — Remote model providers

| Gate | Measurable condition | PROPOSED threshold (requires sign-off) | Evidence |
|---|---|---|---|
| G4.1 | Provider policy approval | Named decider, allowed providers, allowed data classifications, budgets/quotas and rate limits recorded | Signed policy required by ADR-0006 / `docs/PROVIDERS.md` |
| G4.2 | Quality comparison | Real-model run on the signed-off eval set with grounding **≥ 90%**, Recall@5 **≥ 85%**, refusal/clarification **≥ 95%**, and no regression versus Ollama | Versioned evaluation record (offline proxy excluded) |
| G4.3 | Latency/error budget | p95 answer latency **≤ 3 s** and error rate **< 1%** at **20 concurrent** requests, with bounded timeouts/retries | Recorded latency and error distribution |
| G4.4 | Cost ceiling | Cost per 1,000 answered questions **≤ 5 USD equivalent** at agreed token limits (currency and rate source must be recorded) | Quota/cost record |
| G4.5 | Redaction and egress | Zero secrets, credentials, guest PII or unnecessary booking content in prompts/context; retention/deletion rules approved | Redaction review + test evidence |
| G4.6 | Behavioral invariants | Safety gate, citations/provenance, session isolation, atomic index behavior and explicit failure propagation unchanged; tested fallback to Ollama | Integration tests + rollback drill |
| G4.7 | Score semantics and versions | Provider score direction verified against the relevance gate; prompt/model/index/provider versions recorded | Evaluation record |

**Decision rule:** G4.1 and G4.5 are hard blockers even if performance gates
pass; G4.2–G4.4 show benefit; G4.6–G4.7 must pass. `LLM_PROVIDER` currently
accepts only `ollama`, and ADR-0006 is accepted for v1 as local Ollama only
(D5, 2026-11-26). Current status:
**NOT implemented — requires measurement + human sign-off.**

## Decision record template

Copy this into a new file under `docs/scaleout/records/` (or into the relevant
ADR once signed) and fill in every field. Leave cells empty until evidence
exists; do not paste PROPOSED thresholds into the result column.

```markdown
# Decision record: <DR-NNN> — <option>

- **Status:** proposed — requires decision
- **Option:** dedicated vector search / read replicas / object storage / remote model providers
- **Owner (named human):** <name>
- **Date opened / date signed:** <YYYY-MM-DD> / <blank until signed>
- **Related ADR:** <ADR number and file, or "to be written">
- **Roadmap item:** Phase 4 "Scale-out options" (P2)

## Gate results

| Gate | PROPOSED threshold (source + version) | Recorded value | Dataset / hardware / concurrency / timestamp | Pass? | Evidence link |
|---|---|---|---|---|---|
| Gx.y | <threshold, marked PROPOSED> | <empty until collected> | <context> | <empty> | <path> |

## Hypothesis

What problem is this option expected to solve, and what is the current
baseline? Link `docs/scaleout/EVALUATION.md`.

## Benefits, risks and rollback

- Expected benefit: <...>
- Risks and mitigations: <...>
- Rollback procedure and last successful drill date: <...>

## Sign-off

- [ ] All Gate 0 prerequisites passed with evidence
- [ ] All option-specific gates passed with evidence
- [ ] Owner has confirmed or replaced every PROPOSED threshold
- [ ] ADR workflow completed (see below) and decision recorded
- [ ] Definition of done rechecked (ROADMAP section 9)

**Decision:** approve / reject / defer — <one sentence>
**Signed by:** <name> **Date:** <YYYY-MM-DD>
```

## Required workflow (ROADMAP section 9)

1. **Create the issue from the checklist item.** Use the roadmap's labels:
   priority `priority/p2`, release `release/v1.1` (or the next extension
   release), area `area/ops` or `area/rag` as appropriate, and type
   `type/research` while the option is under evaluation (`type/improvement`
   once approved).
2. **Write an ADR before changing architecture.** Section 9 explicitly requires
   an ADR before changing authentication, tenancy, vector storage,
   background-job infrastructure, or model-provider architecture. The same
   record-first rule applies here to database routing (read replicas) and
   storage location (object storage). Use a new ADR or a superseding record;
   keep existing ADRs unchanged. Proposed records for this evaluation are
   `docs/adr/0007-dedicated-vector-search.md`, `0008-read-replicas.md`,
   `0009-object-storage.md`, and `0010-remote-model-providers.md` — all are
   "proposed — requires decision" and authorise no implementation.
3. **Collect and record evidence.** Run the agreed measurements under the
   Phase 4 capacity-validation work; store outputs with dataset/hardware/
   concurrency/timestamp and link them from the decision record. Never
   substitute the offline retrieval proxy for a real-embedding run, and never
   write an estimate into a result cell.
4. **Get human sign-off.** The owner confirms or replaces each PROPOSED
   threshold, signs the decision record and the ADR, and records the date.
   Until then the roadmap checkbox stays open and no code/config/Compose
   changes are made.
5. **Apply the definition of done** (section 9) to any approved change:
   1. Acceptance criteria and relevant documentation updated.
   2. Unit/integration tests and CI checks pass; security-sensitive paths
      include negative tests.
   3. Analytics changes pass golden-data checks; RAG changes record evaluation
      results.
   4. Configuration, migration, observability and rollback impacts addressed.
   5. User-facing changes include accessible loading, empty, error and success
      states.
   6. No secrets or unnecessary personal data enter logs, test fixtures,
      evaluation data or commits.
6. **Follow the review cadence.** Per pull request: correctness, security,
   tests and documentation. Per release: demonstrate exit criteria and compare
   evaluation/performance results with the previous release. Monthly:
   reprioritize P1/P2 work from feedback, incidents and measured value.
   Quarterly: review the roadmap, SLOs, data governance and provider costs.

## Sign-off summary

| Option | Current status | What must be signed off |
|---|---|---|
| Dedicated vector search | NOT implemented | Gate 0 + G1; superseding ADR to ADR-0004; real-embedding eval and index timings |
| Read replicas | NOT implemented | Gate 0 + G2; stale-read policy and new ADR |
| Object storage | NOT implemented | Gate 0 + G3; data policy, restore drill and new ADR |
| Remote model providers | NOT implemented | Gate 0 + G4; provider policy, redaction review, eval results and ADR-0006 |

No sign-off has been recorded at the time of writing.
