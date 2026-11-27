# ADR-0003: Tenant isolation and scoping

- **Status:** accepted — single-tenant for v1; multi-tenancy out of scope
- **Date:** 2026-11-25 (scope decided 2026-11-26)
- **Deciders:** repository owner (2026-11-26)
- **Roadmap reference:** Phase 4, "Tenant isolation" (P0); success metric "0 cross-tenant exposure incidents"

## Context

The prototype is effectively single-tenant. It reads one booking table
(`hotel_bookings`, identified in `backend/config.py` by `DATASET_SOURCE`, default
`hotel_bookings`, and `DATASET_VERSION`, default `dev`). The read layer
(`backend/repository.py`) applies only analytical filters (hotel, country, year,
month, cancellation) from `AnalyticsFilters`; there is no organization or
property scope. Chat history is in-process and keyed only by a random
`session_id`, with no owner or tenant. There is one local FAISS index in
`faiss_index/` shared by all callers. There is an in-process, filter/scope-aware
result cache and provisionally exported reports; neither is tenant-scoped.

The roadmap makes tenant isolation conditional — "if multiple properties or
organizations share a deployment" — and requires scoping in database queries,
caches, indexes, conversations, and exports. Because changing every query and
the index layout later is expensive, the schema should be made tenant-ready
even if multi-tenant is not enabled now.

## Decision

Decision (accepted 2026-11-26, D3): **ship single-tenant for v1, keeping the
schema and data path ready for a `tenant_id` (organization/property).**

- Add a tenant scope to the data model/migrations so `tenant_id` can be added
  without a redesign; apply it as a mandatory filter in every repository query
  from the moment it exists.
- Derive the tenant from the authenticated identity (ADR-0001), never from a
  client request parameter; combine with authorization (ADR-0002) so a user
  cannot select another tenant's scope.
- Scope every surfaced layer to the same tenant: analytical queries, future
  result caches (with explicit invalidation), the FAISS index (metadata filter
  or per-tenant index), conversations (owner + tenant key), and future exports.
- Add negative tests that attempt cross-tenant access on each layer; these are
  part of the v1.0 exit criteria.

Multi-tenancy is out of scope for v1 (D3), so the implementation stays
single-tenant but keeps the tenant-aware seams (mandatory scope argument in the
read layer, tenant metadata in provenance/citations) so enabling it later is a
contained change rather than a rewrite.

This decision is recorded ([DECISIONS.md](../../DECISIONS.md), D3): multi-tenancy
is out of scope for v1. Migration `0004` and `tenancy.py` remain inert seams and
`TENANT_ISOLATION_ENFORCED` stays `false`. A future multi-tenant flip requires a
new/superseding ADR and verified tenant claims (D1); it is not enabled here.

## Consequences

- Tenant-aware queries require the scope to be threaded from authentication
  through the API, repository, index, cache, and export layers.
- The current single FAISS index cannot safely serve multiple tenants without a
  tenant filter or index-per-tenant; this adds index management complexity.
- In-memory sessions keyed only by `session_id` need an owner/tenant key and
  ownership checks before they can be shared in a multi-tenant deployment.
- If no tenant exists yet, a default single-tenant scope must be defined and
  applied consistently so the code path is exercised from day one.
- Exports and caches must never cross tenant boundaries; the roadmap explicitly
  forbids caching one user's authorization decision for another.

## Decision recorded; inputs for any future multi-tenant change

Single-tenant for v1 was decided by the repository owner on 2026-11-26
([DECISIONS.md](../../DECISIONS.md), D3); no scope or sign-off is pending today.
If a future decision reopens multi-tenancy, it must supply:

- The identifier format (e.g. UUID vs slug), how a user's tenant(s) are
  assigned, and whether one user may belong to multiple tenants.
- Whether cross-tenant comparison/benchmarking (a Phase 5 extension) is planned,
  which affects whether shared aggregates need a separate, governed path.
- Which layer owns the tenant scope in verified identity claims (D1).
- A named owner and a recorded superseding decision plus cross-tenant negative
  tests; none of these gates is passed today.

## Alternatives considered

- **Fully multi-tenant from v1.0:** strongest isolation, but large up-front cost
  and a requirement the roadmap marks conditional; rejected as premature.
- **Deployment-per-tenant (separate stacks):** simplest isolation with no
  `tenant_id` in code, but higher operational overhead and no shared
  benchmarking; acceptable only if the owner confirms one tenant per deployment.
- **Tenant id accepted from the request:** rejected; it must come from verified
  identity to prevent cross-tenant access.
