# Authorization and roles (Phase 4 P0)

**Status: matrix APPROVED by the repository owner on 2026-11-26; enforcement
remains opt-in and is OFF by default.** This documents the authorization layer
in `backend/authorization.py`, the approved role matrix it implements, and the
opt-in middleware wiring in `backend/route_guards.py`. No route is gated while
`AUTHORIZATION_ENFORCED=false` (the v1 default), and roles are taken only from
verified identity claims once `AUTH_ENABLED=true`. See
[ADR-0002](adr/0002-authorization-and-roles.md),
[DECISIONS.md](../DECISIONS.md) and [AUTHENTICATION.md](AUTHENTICATION.md).

## Why deny by default

In the default (`AUTH_ENABLED=false`) mode there is no verified user: every `/api/v1` route is open
and the `X-User-ID` / `X-User-Role` headers are client-supplied and spoofable. With auth enabled,
owner checks use the verified subject instead; permission enforcement remains opt-in/off (D1/D2).
The layer therefore:

- grants nothing to an unknown role, an unknown permission, an unknown owner
  or a missing caller;
- matches role and permission names exactly (case-insensitive after trimming),
  so `"administrator,viewer"`, `"viewer admin"` or overlong values cannot
  escalate privileges;
- returns one fixed client message (`"Insufficient role for this operation"`)
  for denials. `main.py`'s existing `StarletteHTTPException` handler maps a 403
  to `code: "forbidden"` inside the unified `ErrorResponse` shape;
- never logs or interpolates header values, tokens, claims or exception text;
- when `AUTH_ENABLED=true`, ignores `X-User-Role` completely and derives roles
  only from the verified `identity.current_identity` context. If auth is on but
  the identity module cannot be imported, every protected request fails closed.

## Roles and permissions

### Role matrix (APPROVED 2026-11-26)

| Permission | viewer | analyst | administrator |
|---|:---:|:---:|:---:|
| `analytics:read` | ✓ | ✓ | ✓ |
| `compare:read` | ✓ | ✓ | ✓ |
| `ask:use` | ✓ | ✓ | ✓ |
| `views:read` | ✓ | ✓ | ✓ |
| `conversations:read` | ✓ | ✓ | ✓ |
| `conversations:write` | ✓ | ✓ | ✓ |
| `feedback:write` | ✓ | ✓ | ✓ |
| `export:create` | — | ✓ | ✓ |
| `import:create` | — | ✓ | ✓ |
| `views:write` | — | ✓ | ✓ |
| `views:share` | — | ✓ | ✓ |
| `import:rollback` | — | — | ✓ |
| `data:generate` | — | — | ✓ |
| `feedback:review` | — | — | ✓ |
| `admin:audit` | — | — | ✓ |

Conservative decisions in the approved matrix:

- **Analyst** gets exports, CSV imports (including dry runs) and creation,
  editing, duplication and sharing of *their own* saved views, as ADR-0002
  describes. They do **not** get rollback, synthetic-data generation, feedback
  review or audit views.
- **Administrator** has every allowlisted permission and may mutate any
  shared object (`enforce` override), including deleting another user's
  conversation or saved view. This is the one object-override in the design.
- **Viewer** may read dashboards/comparisons, use chat, read own/shared saved
  views and manage their own conversations, but cannot export, import or
  change a shared object's visibility.
- `admin` is accepted as an exact alias for `administrator` because ADR-0001's
  scaffold uses that short name. It is still an exact token match, not a
  substring or a prefix.

`permissions_for(role)` returns an immutable set (empty for unknown roles),
`has_permission(role, permission)` is the pure check, and
`enforce(role, permission, resource_owner, caller_id)` adds the ownership rule:

> A named resource is mutable only by its exact owner or an administrator.
> A blank/unknown owner or caller denies. `permission=None` performs an
> ownership-only check; omitting `resource_owner` performs a permission-only
> check. A permission not held always denies.

`enforce` is pure (no I/O, no logging, bool result only), so it can be used in
services and tests without FastAPI.

## Provisional header caveat

`current_principal()` resolves the caller:

| `AUTH_ENABLED` | Source of role | Source of caller id |
|---|---|---|
| `false` (default) | `X-User-Role`; blank → anonymous **viewer** | `X-User-ID`; blank → `anonymous` |
| `true` | verified `identity.current_identity` roles only; `X-User-Role` ignored | verified `subject`; `X-User-ID` ignored |

With auth disabled, a client can send `X-User-Role: administrator` and obtain
administrator permissions. **This is a development convenience only and is not
authentication.** Do not expose the service to an untrusted network with
`AUTH_ENABLED=false`. With auth enabled, the identity scaffold currently
rejects every token (no JWT verifier exists yet), so protected routes return a
unified 401 until ADR-0001 is implemented — that is deliberate fail-closed
behavior, not a regression.

## Shipped opt-in wiring

`backend/route_guards.py` holds the `(method, path) → permission` map for every
registered route (unknown paths deny). `backend/main.py` installs an
authorization middleware that calls `authorization.current_principal()` and
`require_permission()` before the handler runs. It is active only when
`AUTHORIZATION_ENFORCED=true`; with the v1 default (`false`) it calls
`call_next` immediately and no endpoint behavior changes.

- With `AUTH_ENABLED=true`, roles/caller come **only** from verified identity
  claims via `current_principal()`. The `X-User-Role` header is ignored for
  authorization decisions and cannot escalate privileges.
- With `AUTH_ENABLED=false` and `AUTHORIZATION_ENFORCED=false`, the header selects a provisional development role;
  this is explicitly not production security and must not be exposed to an
  untrusted network. The reverse pair (`AUTHORIZATION_ENFORCED=true` with
  `AUTH_ENABLED=false`) is rejected at startup; if flags are changed at runtime,
  the guard ignores both identity headers and pins the caller to viewer/anonymous
  rather than granting a spoofed role.
- Health, docs, OpenAPI, metrics, observability status and `/auth/me` remain
  public to the guard.
- The existing `SYNTHETIC_DATA_ENABLED` check in `data_gen.py` remains a second
  gate after `data:generate`.

To enable after D1 is implemented (verified identity): set `AUTH_ENABLED=true` with a working JWT
verifier and `AUTHORIZATION_ENFORCED=true`, then run the negative tests in
`tests/test_route_guards.py` (spoofed role, wrong role, missing identity,
public probes) before exposing the service.

### Endpoint → permission mapping

Prefix below is `settings.api_prefix` (`/api/v1`). "Object rule" means an
additional `enforce(...)` call with the stored owner. All paths not marked
public are protected.

| Method and path | Permission | Object rule / notes |
|---|---|---|
| `GET /docs`, `/redoc`, `/openapi.json` | public | unchanged |
| `GET /metrics`, `/observability/status`, `/api/v1/metrics`, `/api/v1/observability/status` | public | observability endpoints |
| `GET /api/v1/health`, `/health/live`, `/health/ready` | public | orchestration probes |
| `GET /api/v1/auth/me` | identity only | existing `current_identity` dependency |
| `POST /api/v1/analytics` | `analytics:read` | viewer; results still scoped per ADR-0003 |
| `POST /api/v1/compare` | `compare:read` | viewer |
| `POST /api/v1/chat-sources` | `ask:use` | viewer; citation table inspection |
| `POST /api/v1/ask` | `ask:use` | viewer; owner check for `session_id` wired via `current_owner()` (permission enforcement opt-in/off in v1 — D1/D2) |
| `POST /api/v1/export` | `export:create` | analyst |
| `POST /api/v1/imports/preview` | `import:create` | analyst; dry run |
| `POST /api/v1/imports` | `import:create` | analyst |
| `POST /api/v1/imports/{import_id}/rollback` | `import:rollback` | administrator only |
| `GET /api/v1/imports`, `GET /api/v1/imports/{import_id}` | `admin:audit` | audit history admin-only under the approved matrix (no `import:read` permission exists) |
| `POST /api/v1/generate-data` | `data:generate` | administrator; **keep** `SYNTHETIC_DATA_ENABLED` gate |
| `GET /api/v1/views`, `GET /api/v1/views/{view_id}` | `views:read` | store already limits to own + shared |
| `POST /api/v1/views` | `views:write` | analyst |
| `PUT /api/v1/views/{view_id}` | `views:write` | `enforce(role, p, resource_owner=view.owner, caller_id=principal.caller_id)` |
| `POST /api/v1/views/{view_id}/duplicate` | `views:write` | source must be own or shared (existing store check) |
| `PATCH /api/v1/views/{view_id}/share` | `views:share` | owner or administrator |
| `DELETE /api/v1/views/{view_id}` | `views:write` | owner or administrator |
| `POST /api/v1/conversations` | `conversations:write` | viewer |
| `GET /api/v1/conversations` | `conversations:read` | viewer |
| `PATCH /api/v1/conversations/{session_id}` | `conversations:write` | owner or administrator |
| `DELETE /api/v1/conversations/{session_id}` | `conversations:write` | owner or administrator |
| `DELETE /api/v1/conversations` | `conversations:write` | own conversations only (store already scopes) |
| `DELETE /api/v1/sessions/{session_id}` | `conversations:write` | owner check wired; unknown/foreign ids give 404 |
| `POST /api/v1/sessions/cleanup` | `conversations:write` | maintenance |
| `POST /api/v1/feedback` | `feedback:write` | viewer |
| `PATCH /api/v1/feedback/{id}/redact` | `feedback:write` | existing audit-key check plus owner/administrator |
| `DELETE /api/v1/feedback/{id}` | `feedback:write` | existing audit-key check plus owner/administrator |
| `GET /api/v1/feedback`, `GET /api/v1/feedback/summary` | `feedback:review` | administrator; privacy-sensitive review |

Example for a shared object (inside a handler, after the store returns the
view's owner):

```python
if not enforce(
    principal.role, Permission.VIEWS_SHARE, resource_owner=view.owner, caller_id=principal.caller_id
):
    raise HTTPException(status_code=403, detail="Insufficient role for this operation")
```

Keep the existing 404-for-private / 403-for-foreign-owner behavior in
`views.py`, `sessions.py` and `feedback.py`: existence must not be inferred
from a successful write.

## Expected behavior changes after wiring

With `AUTH_ENABLED=false` and no `X-User-Role` header, every request resolves to
viewer. Existing tests and frontend calls will therefore start receiving 403
for analyst-only and administrator-only endpoints until they send the
provisional header (`X-User-Role: analyst` / `administrator`) or real auth lands.
In particular, saved-view create/update/duplicate/share/delete, exports,
imports, import rollback, synthetic generation, feedback review and audit
history change from "open" to "analyst/admin only". `analytics`, `compare`,
`ask`, conversations, feedback submission and public probes keep working for
viewers. The parent must update any route-level tests that assert the old
open behavior.

## What remains unwired or opt-in

- **Route enforcement is opt-in.** The middleware in `backend/main.py` plus the
  map in `backend/route_guards.py` implement the table above, but
  `AUTHORIZATION_ENFORCED` is `false` in v1, so all routes remain open by
  default until D1 supplies verified roles.
- **CORS** already allows `X-User-Role` for the provisional development mode;
  that header is ignored for decisions whenever `AUTH_ENABLED=true`.
- **Object ownership on `/ask` and the legacy `DELETE /sessions/{id}` is now wired**:
  `sessions.current_owner()` resolves the caller (verified subject when auth is on, header
  otherwise) and `get_or_create` / `get_history` / `add_message` / `delete_session` enforce it;
  foreign ids return 404. Tenant keys remain deferred by D3 and permission enforcement stays opt-in
  (D2).
- **Role claim mapping from the IdP**: no group/claim name is signed off; the
  scaffold's verifier rejects all tokens. The admin role has no assignment
  process yet.
- **Tenant/property scoping** (ADR-0003): permissions do not scope data. Caches,
  indexes, conversations and exports still need tenant keys.
- **Denial auditing is wired** (`access_denied` events for 401/403 via
  `abuse.audit_action`); the Streamlit client's safe 403 state is still not implemented.
- **Production policy for `generate-data`**: approved (D2/ADR-0002) —
  administrator-only while the endpoint is enabled, with
  `SYNTHETIC_DATA_ENABLED=false`, and disabled entirely in production.
- **Verified roles (D1):** the ADR-0002 matrix is approved; the only remaining
  dependency is verified identity roles from D1 (below).

## Remaining dependency (from ADR-0002)

The three roles and the matrix above were approved by the repository owner on
2026-11-26, including who may delete another user's conversation or saved view
(owner or administrator only), and the `generate-data` policy (administrator
while enabled, disabled in production). Matrix sign-off is no longer pending.
The only remaining dependency is D1 (verified identity claims):
`AUTHORIZATION_ENFORCED` stays `false` until real, verified roles are available.
Before enabling enforcement:

1. Supply the source of role claims (IdP group claim name vs local mapping) and
   name who assigns the administrator role (D1 / ADR-0001).
2. With D1 implemented, add allowed-role and denied-role tests for every
   protected route, including cross-user and cross-tenant attempts (v1.0 exit
   criteria).
