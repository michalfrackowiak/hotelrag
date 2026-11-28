# Tenant isolation (Phase 4 P0)

> **Status: OUT OF SCOPE FOR v1 — NOT ENABLED.** The repository owner decided on
> 2026-11-26 that v1 is single-tenant; [ADR-0003](adr/0003-tenant-isolation.md)
> records that decision. `backend/tenancy.py`, the `0004` migration and an opt-in
> request guard in `backend/main.py` exist as seams, but
> `TENANT_ISOLATION_ENFORCED=false` is the v1 default and no endpoint is scoped
> in the default configuration. A multi-tenant deployment must not be enabled
> without the decision record and the negative tests in
> `tests/test_route_guards.py`.

## 1. What is true in the repository today

`backend/tenancy.py` is a stdlib-only helper module. It validates tenant/property
identifiers, resolves provisional request headers, scopes cache keys, denies
cross-tenant object access, and reports the *current* state of each layer. It
does **not** change any query, cache call, index, conversation, view, feedback
record or export. `backend/schemas.py` has no tenant fields and
`backend/models.py` has no tenant columns (migration `0004` below is schema
preparation only).

`backend/tenancy.py::tenant_scope_report()` is the authoritative, code-checked
snapshot. `tests/test_tenancy.py` re-derives every status from the source files
and fails if this table drifts from the code.

| Layer | Status today | Factual evidence |
|---|---|---|
| Database queries | **NOT IMPLEMENTED** | `repository.apply_filters_to_select()` applies only `AnalyticsFilters` predicates (hotel, country, year/month, cancellation, segment, dataset version). `models.HotelBooking` has no `tenant_id` / `property_id` column; no read takes a mandatory scope argument. |
| Cache keys | **PARTIAL** | `cache.build_key()` hashes a normalized `X-User-ID` scope (client-supplied, defaults to `anonymous`). No verified tenant/property is in the key; `scope_cache_key()` / `assert_same_tenant()` are called by the opt-in guard in `backend/main.py` via `backend/route_guards.py` only when `TENANT_ISOLATION_ENFORCED=true` (off by default). |
| FAISS index documents | **NOT IMPLEMENTED** | `rag.build_insight_texts()` attaches provenance metadata only (metric, source, dataset version, filters, period, dimensions, supporting values). One index directory from settings is shared; `store.as_retriever()` has no tenant metadata filter and there is no per-tenant index. |
| Conversations | **PARTIAL** | `sessions.current_owner()` resolves the caller (verified subject when auth is on, header otherwise) and `get_or_create` / `get_history` / `add_message` / `delete_session` enforce it, including `/ask` and `DELETE /sessions/{id}`; foreign ids return 404. No tenant key exists (D3). |
| Exports | **NOT IMPLEMENTED** | `export.export_report()` accepts only `ExportRequest`; rows come from the unscoped repository read and provenance carries no tenant. |
| Saved views | **PARTIAL** | `views._visible()` exposes an owner's own plus shared views by provisional `X-User-ID`. There is no tenant key, so a shared view can cross tenant boundaries. |
| Feedback | **PARTIAL** | `feedback.FeedbackStore` gates delete/redact on a salted `X-User-ID` audit hash, but `list_review()` and `summary()` return all records and no tenant field exists. |

`cache_keys`, `conversations`, `saved_views` and `feedback` are **PARTIAL**, not
enforced: a spoofable header is not an identity, and an owner key is not a
tenant key.

## 2. Provisional header caveat

```python
from tenancy import TENANT_HEADER, PROPERTY_HEADER, TENANT_ID, resolve_tenant

tenant = resolve_tenant(headers)  # headers: e.g. request.headers
```

* `TENANT_HEADER = "X-Tenant-ID"`, `PROPERTY_HEADER = "X-Property-ID"`.
* `TENANT_ID = "default"` is the provisional compatibility scope for existing
  single-tenant rows. **It is not real isolation.**
* `resolve_tenant()` accepts case-insensitive header keys. Missing, blank,
  overlong, malformed or path-like values collapse to `TENANT_ID`; an invalid
  property header invalidates the whole pair. Values are validated as bounded
  slugs (`[A-Za-z0-9][A-Za-z0-9._:-]{0,63}`, no `/`, `\`, `.` or `..`).
* Header values are **never logged, echoed in an exception, or embedded in a
  cache key**. Only a SHA-256 digest of the scope reaches cache keys.
* Every context returned by `resolve_tenant()` has `source="header"`. Only a
  trusted identity layer, after ADR-0001 verification, may construct
  `TenantContext(..., source="verified_claim")`.
* **Do not treat these headers as authorization.** They are client-controlled
  and satisfy only the roadmap's "make the seam exercisable from day one"
  requirement. If multi-tenancy is confirmed, the tenant must come from
  verified claims (ADR-0001) and be checked against roles (ADR-0002).

## 3. Helper contract (for the wiring parent)

```python
from tenancy import (
    TenantContext,
    assert_same_tenant,
    resolve_tenant,
    scope_cache_key,
    scope_filters,
)

tenant = resolve_tenant(request.headers)

# 1. Analytics / export / saved-view filter path: FAIL CLOSED on partial scope.
result = scope_filters(request.filters, tenant)
if not result.complete:
    # single-tenant compatibility mode only; in a multi-tenant deployment
    # raise a 403/503 instead. Never proceed with an unscoped filter set.
    filters = result.filters
assert_same_tenant(view.tenant_id, tenant)  # object access
key = scope_cache_key(cache.build_key(filters), tenant)
```

* `TenantContext(tenant_id, property_id=None, source="header"|"verified_claim")`
  is frozen and validated.
* `ScopeResult` reports `applied_fields`, `unsupported_fields`,
  `consumer_layers_unscoped`, `reason` and a `complete` property. Today the
  schema lacks both fields, so `complete` is `False` for every call. Ignoring
  that flag would be **silent partial isolation** and is forbidden.
* `scope_cache_key(base_key, tenant)` returns an opaque derived key; identical
  scopes share a key, different tenants/properties never do.
* `assert_same_tenant(resource_tenant, caller, require_verified=False)` raises
  `CrossTenantAccessError` (a `PermissionError`) unless both tenant **and**
  property match exactly; unknown/malformed owners are denied. Set
  `require_verified=True` in multi-tenant mode so a header-derived caller is
  rejected.
* `tenant_scope_report()` returns `{"status", "evidence", "blocked_by"}` for
  each of the seven layers above.

## 4. ADR-0003 decisions (recorded — multi-tenancy out of scope for v1)

ADR-0003 is accepted with a single-tenant decision for v1; multi-tenancy is out
of scope. The questions below were the human inputs to that decision and are
recorded here for reference — none is a pending sign-off, and no multi-tenant
behaviour ships in v1. If a future decision reopens multi-tenancy, a named owner
must answer all of them and record the sign-off in a superseding ADR (see
ADR-0003 "Human input required"):

1. **Is multi-tenant in scope?** Decided: no — single-tenant for v1. One
   deployment serving several properties / organizations, or one organization
   per deployment (deployment-per-tenant is an accepted alternative), remain
   hypothetical alternatives for any future decision.
2. **Identifier format:** UUID vs slug; how a user's tenant(s) are assigned;
   whether one user may belong to several tenants.
3. **Which identity claim owns the scope** (ADR-0001), and how it is verified;
   no request parameter may select a tenant.
4. **Cross-tenant comparison / benchmarking** (a Phase 5 extension): if planned,
   shared aggregates need a separate, governed path.
5. **Index layout:** one FAISS index with a tenant metadata filter, or an
   index per tenant, including rebuild and invalidation ownership.
6. **Property scope semantics:** exact match vs tenant-wide access; how a
   tenant-wide principal is represented.
7. **Named owner and sign-off date** recorded in ADR-0003 for the single-tenant
   decision; reopening multi-tenancy requires a new named owner and date.

ADR-0002's role matrix is approved; enforcement of permissions on every query,
export, mutation and shared object is opt-in via `AUTHORIZATION_ENFORCED` and
deferred until D1 supplies verified roles.

## 5. Schema preparation: migration `0004`

`migrations/versions/0004_tenant_scope.py` (revision `0004`, down-revision
`0003`) adds nullable `tenant_id` and `property_id` String columns to
`hotel_bookings` with `server_default="default"`, plus
`ix_hotel_bookings_tenant_property` on `(tenant_id, property_id)`. The
downgrade drops the index first, then both columns. The index is justified
because every future scoped read filters on `tenant_id`, often with
`property_id`.

**This does not isolate anything by itself.** It is a reversible schema seam.
Until the model and call sites are updated, the columns are inert.

Model sync notes (parent owns `backend/models.py`; this task did not edit it):

* Add `tenant_id` and `property_id` `Mapped[str | None]` columns with
  `String`, `nullable=True`, `default="dev"`-style Python default and
  `server_default="default"` to `HotelBooking`.
* Add `Index("ix_hotel_bookings_tenant_property", "tenant_id", "property_id")`
  to `HotelBooking.__table_args__` so model and migration stay in sync.
* Add both columns to `repository.ANALYTICAL_COLUMNS` only if they are to be
  surfaced in provenance; never expose them as client-selectable filters.
* Stamp them on every write path (`seed.py`, `imports.py`, generated-data
  endpoint) from the verified tenant, not from CSV input or a request header.

## 6. Integration checklist — exact call sites

Each item must either enforce the scope or fail closed. A partial wiring that
leaves one path unscoped is a vulnerability, not a step completed.

| File / symbol | Required change |
|---|---|
| `backend/main.py` (parent worker) | Wire verified identity; derive `TenantContext(source="verified_claim")` from claims for every tenant-bearing route; pass it as a dependency, never read tenant headers in business modules. |
| `backend/config.py` / `.env.example` (parent workers) | Multi-tenancy is decided out of scope for v1 (ADR-0003 accepted); add the tenant claim name and index-layout settings only if a future ADR reopens multi-tenancy. |
| `backend/schemas.py::AnalyticsFilters` | Prefer an internal scoped filter model over public `tenant_id` / `property_id` fields. If fields are added, overwrite them server-side from the verified context so a client cannot select a tenant. Until then, `scope_filters()` reports unsupported fields; callers must check `ScopeResult.complete`. |
| `backend/repository.py::apply_filters_to_select`, `build_booking_select`, `build_sample_select`, `build_count_select`, all `build_*_aggregate_select` helpers | Add mandatory `tenant_id` predicate (and `property_id` when set) using `bindparam` on **every** statement; thread the scope through every `fetch_*` / `*_sql` function; no unscoped query path. |
| `backend/models.py::HotelBooking` | Add columns and index from section 5. |
| `backend/filters.py::apply_filters` | Defense in depth: if the filter schema gains tenant fields, apply exact-match tenant/property filtering to the in-memory frame; otherwise do not claim a scope. |
| `backend/analytics.py::generate_analytics` | Resolve tenant, call `scope_filters()` and fail closed when incomplete; `key = scope_cache_key(cache.build_key(...), tenant)`; pass the same tenant scope to `cache.set()` / `invalidate()`. |
| `backend/cache.py::build_key`, `AnalyticsCache.set`, `invalidate` | Consume the scoped key/scope from analytics; never cache authorization decisions, feedback, conversations or `/ask` answers (already true). |
| `backend/export.py::export_report`, `_load_filtered_rows`, `_metadata_pairs` | Accept tenant context, scope filters with `scope_filters()` (fail closed), read only tenant-scoped rows, and record the tenant in provenance. |
| `backend/imports.py::execute_import`, `_insert_records`, `import_history.rollback`, `_invalidate_analytics_cache` | Stamp verified tenant/property on inserted rows; store tenant in history; `assert_same_tenant()` before rollback; invalidate only the affected scope. |
| `backend/seed.py`, `backend/data_gen.py` | Generated rows carry the default/verified tenant; generated-data endpoint is authorized by ADR-0002. |
| `backend/rag.py::build_insight_texts`, `_full_rebuild`, `_incremental_update`, `_document_identity`, `_search_with_scores`, `answer_question`, `_citations_from` | Add tenant/property to document metadata and identity; rebuild/search per tenant (metadata filter or per-tenant index per ADR-0003); pass verified tenant into `/ask`; citations must never contain another tenant's document. |
| `backend/sessions.py::ChatSession`, `_get_or_create_locked`, `get_history`, `add_message`, `list_sessions`, `rename`, `delete`, `delete_session`, `answer_question` call site | Key sessions by tenant + owner + id, store tenant on the session, call `assert_same_tenant()` on all reads/mutations, and keep (then tenant-extend) the owner checks already wired into these paths, including `delete_session()`. |
| `backend/views.py::SavedView`, `_visible`, `create`, `list_for`, `get`, `update`, `duplicate`, `delete`, `set_shared` | Add tenant to each view; require tenant match **before** owner/shared visibility (shared views must not cross tenants); assert tenant on mutations. |
| `backend/feedback.py::_FeedbackEntry`, `submit`, `list_review`, `summary`, `delete`, `redact` | Store tenant on submit; filter review/summary by tenant; assert tenant on delete/redact; gate review roles on ADR-0002. |
| `backend/provenance.py::build_provenance`, `schemas.Provenance` | Add tenant metadata to charts and citations so provenance identifies the scope; keep raw header values out of logs. |
| `migrations/env.py` / Alembic history | Apply `0004` before wiring scoped queries; document rollback in the runbook. |

## 7. Test and regression expectations

`tests/test_tenancy.py` (this task) covers identifier validation, default-mode
fallback, case-insensitive headers, no header values in logs, cache-key scoping,
cross-tenant denial, `ScopeResult` reporting for supported/unsupported schemas,
and a ground-truth check of `tenant_scope_report()` against the source files.
It is hermetic: no database, network, Ollama, FAISS or custom pytest marker.
Full verification now runs in the pinned 3.11 environment (715 passed, 5 optional skips;
`ruff check`, `ruff format --check` and `mypy backend` clean).

Before claiming the roadmap checkbox, add negative tests for **each** wired
layer (parent owns their files):

1. A caller from tenant A cannot read a booking row, chart, export row or
   citation produced from tenant B's data.
2. A caller from tenant A cannot hit tenant B's cache entry (distinct keys) and
   cannot invalidate another tenant's scope.
3. A tenant-B session id/view id/feedback id returns 404 or 403 for a tenant-A
   caller, including via the unguarded legacy paths.
4. A client-supplied tenant header/body field cannot elevate scope when verified
   identity is enabled.
5. `tenant_scope_report()` and this document are updated in the same commit
   that enforces a layer; the ground-truth test is updated with it.
6. Cross-tenant attempts never log header values, tenant data or exception
   text, and no authorization decision is cached.

**Full multi-tenant isolation is out of scope for v1 by the accepted ADR-0003
(single-tenant) and is intentionally not implemented — it is not pending
sign-off. The exact call sites above and these negative tests apply only if a
future decision reopens multi-tenancy.**
