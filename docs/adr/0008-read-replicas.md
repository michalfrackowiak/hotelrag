# ADR-0008: Read replicas

- **Status:** proposed — requires decision
- **Date:** 2026-11-26
- **Deciders:** human owner required
- **Roadmap reference:** Phase 4 "Scale-out options" (P2), "Capacity validation" (P1)

## Context

`docker-compose.yml` defines one PostgreSQL 16 `db` service backed by the named
volume `postgres_data`. Analytics reads, row-level pagination, RAG source reads
and all writes use the same database through `backend/repository.py`; there is
no replica service and no read/write routing. `docs/PERFORMANCE.md` states that
no performance measurements have been captured yet, and the opt-in SQL
aggregate builders have not been switched into the chart callers. With no
contention evidence, a replica would add infrastructure without a demonstrated
need.

The baseline and required measurements are in
[docs/scaleout/EVALUATION.md](../scaleout/EVALUATION.md); the measurable gates
are in [docs/scaleout/DECISION_GATES.md](../scaleout/DECISION_GATES.md).

## Decision

Proposed default: **keep a single PostgreSQL primary.** This option is
**NOT implemented** and requires measurement plus human sign-off.

If the owner confirms that Gate 0 and Gate 2 have passed, a new ADR (or an
explicit update with a superseding record) must approve the topology before a
replica service, connection routing, or migration work is added. No replica
technology, cloud provider, hardware size, or routing policy is decided here.

## Consequences

- Keeping one primary avoids replication lag, routing complexity and a second
  database to back up, patch and monitor.
- Contention, if it appears, may be better addressed first by the already
  implemented SQL aggregate builders, indexes and caching; Gate 2 requires that
  comparison before adding a replica.
- A replica introduces stale-read risk: charts and cited RAG figures could
  disagree unless dataset version/filters are checked after routing.
- A replica is not a backup. Restore drills on the primary remain required by
  `docs/resilience/backup-and-restore.md`.
- Authorization/tenant scoping (ADR-0002/0003 are unsigned) must hold on every
  routed read; a replica must not bypass access control.

## Re-evaluation trigger

Revisit when Gate 0 is complete and Gate 2 shows sustained single-DB contention
and a read-heavy mix, with SQL-path alternatives ruled out and an approved
staleness tolerance. Replica lag alone is not a benefit unless reads can safely
use it.

## Human input required

- Named owner and sign-off date.
- Confirmation or replacement of every **PROPOSED** threshold in Gate 2
  (contention, read:write ratio, lag, latency budget, concurrency target).
- Product decision on acceptable stale reads for analytics and citations.
- Operational policy: who owns replica provisioning, monitoring, failover and
  backup/restore, and whether the platform permits such a service at all.

## Alternatives considered

- **Single primary:** current baseline; retained until measured contention.
- **Read replica:** useful for read-heavy workloads, but lag and routing cost
  are not justified by existing evidence.
- **Optimize SQL/Pandas path and caching first:** preferred next step under
  Gate 2.3; not a scale-out decision.

## Status note

Nothing in this ADR authorises implementation. Until it is signed by a named
owner, the single-primary Compose topology remains in force.
