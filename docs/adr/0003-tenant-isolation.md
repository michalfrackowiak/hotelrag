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
`faiss_index/` shared by all callers, and no result cache or export feature yet.

The roadmap makes tenant isolation conditional — "if multiple properties or
organizations share a deployment" — and requires scoping in database queries,
caches, indexes, conversations, and exports. Because changing every query and
the index layout later is expensive, the schema should be made tenant-ready
even if multi-tenant is not enabled now.

## Decision

Proposed default: **ship single-tenant first, but make the schema and data path
schema-ready for a `tenant_id` (organization/property) from the start.**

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

If multi-tenancy is confirmed out of scope, the implementation stays
single-tenant but keeps the tenant-aware seams (mandatory scope argument in the
read layer, tenant metadata in provenance/citations) so enabling it later is a
contained change rather than a rewrite.

This is a proposed default and must not be implemented as a multi-tenant
feature until the human inputs below are supplied and signed off.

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

## Human input required

- **Is multi-tenant in scope?** Confirm whether multiple properties or
  organizations will share one deployment, or whether each deployment serves a
  single organization.
- If multi-tenant: the identifier format (e.g. UUID vs slug), how a user's
  tenant(s) are assigned, and whether one user may belong to multiple tenants.
- Whether cross-tenant comparison/benchmarking (a Phase 5 extension) is planned,
  which affects whether shared aggregates need a separate, governed path.
- Which layer owns the tenant scope in the identity claims (ADR-0001).
- Named owner and sign-off date.

## Alternatives considered

- **Fully multi-tenant from v1.0:** strongest isolation, but large up-front cost
  and a requirement the roadmap marks conditional; rejected as premature.
- **Deployment-per-tenant (separate stacks):** simplest isolation with no
  `tenant_id` in code, but higher operational overhead and no shared
  benchmarking; acceptable only if the owner confirms one tenant per deployment.
- **Tenant id accepted from the request:** rejected; it must come from verified
  identity to prevent cross-tenant access.
