# ADR-0009: Object storage

- **Status:** proposed — not approved; no scale-out in v1 per D6 (2026-11-27)
- **Date:** 2026-11-26
- **Deciders:** human owner required (for any future flip)
- **Roadmap reference:** Phase 4 "Scale-out options" (P2), "Data protection" (P0),
  "Resilience" (P1)

> **Decision note (D6, 2026-11-27):** no scale-out was approved for v1; named Docker volumes and
> the local filesystem remain in force. All gate thresholds below remain **PROPOSED** and are not
> approved numbers. A future flip requires Gate 0 + Gate 3 evidence and a new/superseding ADR.

## Context

Persistence today is Docker named volumes (`postgres_data`, `ollama_data`), a
read-only `./Datasets` bind mount, and a gitignored local `faiss_index` folder.
There is no bucket, object-store client, lifecycle policy, or object-store
credential in the repository. The on-disk CSVs are roughly 16.7 MB (raw), 4.0 MB
(cleaned) and 0.25 MB (sample); these are file sizes, not a backup measurement.
`docs/resilience/backup-and-restore.md` currently documents `pg_dump`-based
backups and restore drills on the volume. No backup size or restore duration has
been recorded here, so there is no evidence that local persistence is the
bottleneck.

The baseline and required measurements are in
[docs/scaleout/EVALUATION.md](../scaleout/EVALUATION.md); the measurable gates
are in [docs/scaleout/DECISION_GATES.md](../scaleout/DECISION_GATES.md).

## Decision

Proposed default: **keep named Docker volumes and the local filesystem.**
This option is **NOT implemented** and requires measurement plus human
sign-off.

If the owner confirms that Gate 0 and Gate 3 have passed, a new ADR must approve
the storage topology before any bucket, SDK, credential, lifecycle rule, or
migration is introduced. No vendor, region, encryption scheme, or retention
period is chosen here, and no credential value is recorded.

## Consequences

- Named volumes keep local development simple and avoid new secrets, network
  egress and per-request object-store latency.
- Local storage remains subject to host disk limits and does not provide
  cross-site sharing; if artifact volume grows, that must be measured first
  (Gate 3.1/G3.3).
- Object storage would require key management, lifecycle/retention rules,
  versioning policy, access control and a **tested restore verification**;
  until that drill passes it is not a backup.
- Data-classification, redaction and retention rules must be approved before
  any booking-derived artifact leaves the machine
  (`docs/DATA_PROTECTION.md`, `docs/RETENTION.md`, ADR-0001/0002/0003).
- Generated FAISS indexes and evaluation results must stay versioned with the
  model/prompt/dataset versions to remain comparable.

## Re-evaluation trigger

Revisit when Gate 0 is complete and Gate 3 shows that backup size, restore
duration or artifact volume exceeds the agreed objectives, with an approved
data policy and a passing restore drill for the candidate store.

## Human input required

- Named owner and sign-off date.
- Confirmation or replacement of every **PROPOSED** threshold in Gate 3.
- Approved data classifications, encryption, retention/deletion, egress and
  access-control policy; named approver for redaction.
- Budget and operational ownership for the candidate store, including restore
  drill cadence.

## Alternatives considered

- **Named Docker volumes:** current baseline; retained until measured need.
- **Object storage:** durable, shareable artifacts and lifecycle policies, but
  new credentials/egress and an untested restore path; deferred.
- **Compress/prune backups and tighten retention first:** lower-cost option to
  evaluate before moving data off-machine.

## Status note

Nothing in this ADR authorises implementation. Until it is signed by a named
owner, the named-volume topology remains in force.
