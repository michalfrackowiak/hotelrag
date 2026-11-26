# Authorization and roles (Phase 4 P0)

**Status: PROPOSED — ADR-0002 is not signed off.** This documents the
central authorization layer in `backend/authorization.py`, the default role
matrix it implements, and the exact changes the application must make to use
it. No route is gated until the wiring below is applied. See
[ADR-0002](adr/0002-authorization-and-roles.md) and
[AUTHENTICATION.md](AUTHENTICATION.md) for the identity prerequisite.

## Why deny by default

There is no verified user today: every `/api/v1` route is open and the
`X-User-ID` / `X-User-Role` headers used by existing features are
client-supplied and spoofable. The layer therefore:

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

### Role matrix (PROPOSED)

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

Conservative decisions made here for ADR-0002 sign-off:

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

## Integration instructions (for the parent agent)

1. In `backend/main.py`, add `"X-User-Role"` to `CORSMiddleware.allow_headers`
   (next to `"X-User-ID"` and `"Authorization"`), otherwise browsers cannot
   send the provisional header. `Authorization` is already allowed.
2. Import the dependency factories in each router module (or in `main.py` for
   the comparison route):

   ```python
   from authorization import Permission, current_principal, enforce, require_permission

   principal_dep = current_principal()
   ```

3. Add `dependencies=[Depends(require_permission(Permission.X))]` to each
   route decorator (import `Depends` from `fastapi`). FastAPI resolves the
   dependency before the handler runs, so a denial already produces the
   unified 403 and no handler logic executes. Handlers that need the caller
   key should instead add `principal: Principal = Depends(principal_dep)` and
   call `enforce(...)` with the object's stored owner.
4. Do **not** change the existing `SYNTHETIC_DATA_ENABLED` check in
   `data_gen.py`: keep it as a second gate after `data:generate`.
5. Leave health, docs and metrics public; `auth/me` keeps only its existing
   `current_identity` dependency (it reports identity, it does not authorize
   an operation).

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
| `POST /api/v1/ask` | `ask:use` | viewer; owner check for `session_id` still unwired |
| `POST /api/v1/export` | `export:create` | analyst |
| `POST /api/v1/imports/preview` | `import:create` | analyst; dry run |
| `POST /api/v1/imports` | `import:create` | analyst |
| `POST /api/v1/imports/{import_id}/rollback` | `import:rollback` | administrator only |
| `GET /api/v1/imports`, `GET /api/v1/imports/{import_id}` | `admin:audit` | audit history proposed as admin-only (no `import:read` permission exists) |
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
| `DELETE /api/v1/sessions/{session_id}` | `conversations:write` | legacy route has no owner check — see "Unwired" |
| `POST /api/v1/sessions/cleanup` | `conversations:write` | maintenance |
| `POST /api/v1/feedback` | `feedback:write` | viewer |
| `PATCH /api/v1/feedback/{id}/redact` | `feedback:write` | existing audit-key check plus owner/administrator |
| `DELETE /api/v1/feedback/{id}` | `feedback:write` | existing audit-key check plus owner/administrator |
| `GET /api/v1/feedback`, `GET /api/v1/feedback/summary` | `feedback:review` | administrator; privacy-sensitive review |

Example for a shared object (inside a handler, after the store returns the
view's owner):

```python
if not enforce(principal.role, Permission.VIEWS_SHARE,
               resource_owner=view.owner, caller_id=principal.caller_id):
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

## What remains unwired

- **All route decorators.** `authorization.py` is self-contained; until
  `Depends(require_permission(...))` is added to the routes above, nothing is
  enforced. The parent agent owns `main.py` and should apply the mapping.
- **CORS** does not yet allow `X-User-Role` (see step 1).
- **Object ownership on `/ask` and the legacy `DELETE /sessions/{id}`**:
  sessions are created by `X-User-ID`, but these two endpoints do not check an
  owner. Verified ownership needs session metadata to carry the issuer/subject
  (ADR-0001) and tenant (ADR-0003).
- **Role claim mapping from the IdP**: no group/claim name is signed off; the
  scaffold's verifier rejects all tokens. The admin role has no assignment
  process yet.
- **Tenant/property scoping** (ADR-0003): permissions do not scope data. Caches,
  indexes, conversations and exports still need tenant keys.
- **Denial auditing and frontend 403 states**: no audit event is emitted on a
  permission denial, and the Streamlit client does not yet show a safe message.
- **Production policy for `generate-data`**: a decision is needed on whether
  to disable the endpoint outright outside development.
- **ADR-0002 sign-off** (below).

## Sign-off checklist (from ADR-0002)

A human owner must:

1. Approve or amend the three roles and the matrix above, including who may
   delete another user's conversation or saved view (this design: owner or
   administrator only).
2. Decide which role, if any, may use `generate-data` in each environment and
   whether it is disabled entirely in production (this design: administrator
   while the endpoint is enabled).
3. Supply the source of role claims (IdP group claim name vs local mapping) and
   name who assigns the administrator role.
4. Record a named decider and sign-off date on ADR-0002, then remove the
   "PROPOSED" labels from this document and the module.
5. After wiring, add allowed-role and denied-role tests for every protected
   route, including cross-user and cross-tenant attempts (v1.0 exit criteria).
