# ADR-0002: Authorization and roles (viewer / analyst / admin)

- **Status:** matrix accepted — enforcement deferred until ADR-0001 supplies verified roles
- **Date:** 2026-11-25 (matrix accepted 2026-11-26)
- **Deciders:** repository owner (matrix approved 2026-11-26)
- **Roadmap reference:** Phase 4, "Authorization" (P0); Phase 3, "Data management"

## Context

Today there is no concept of a user or a role. Any caller can invoke every
endpoint. In particular, `POST /api/v1/generate-data` (development-only booking
generation) is an unguarded mutation, and `POST /api/v1/ask`, `/analytics`, and
the session-delete endpoints are all open. The roadmap requires viewer,
analyst, and administrator roles with permissions enforced on every query,
export, mutation, and shared object, plus Phase 3's requirement to protect
mutation endpoints with authorization.

Role assignment must follow authentication (ADR-0001): roles come from verified
identity claims (or a local mapping of verified subjects), never from
client-supplied request fields. Exports are not yet implemented. Saved views
are implemented provisionally for Phase 3 using a client-supplied `X-User-ID`
header that defaults to `anonymous`: reads allow the owner plus explicitly
shared views, while rename/update/share/duplicate/delete deny other owners.
This is a placeholder rather than authentication and must be replaced by the
signed-off identity and role decisions below before production use.

## Decision

Adopt three roles, enforced **deny by default** at a central authorization
layer, checked on every protected request:

- **viewer** — read-only access to dashboards, analytics, and chat answers;
  no exports, mutations, or shared-object changes.
- **analyst** — everything a viewer can do, plus exports, CSV imports, and
  creation/editing of saved views and conversations.
- **admin** — everything an analyst can do, plus data-source management,
  synthetic/mutation endpoints, user-role assignment, and administrative
  audit/monitoring views.

Enforcement points:

- **Query/answer endpoints** (`/analytics`, `/ask`): require at least viewer;
  results are scoped to the caller's authorized data (see ADR-0003).
- **Export endpoints** (planned): require analyst; export payloads carry the
  same provenance and filters as the on-screen view.
- **Mutation endpoints** (`/generate-data`, future imports/seed operations):
  require admin. Development-only generation must not be exposed to lower
  roles or to unauthenticated callers.
- **Shared objects** (saved views, conversations, future reports): require the
  owner or admin for read/modify/delete; deny by default when ownership or a
  role mapping is missing.

Authorization decisions must include negative tests for cross-user and
cross-tenant attempts, per the roadmap's v1.0 exit criteria. Anonymous callers
are denied all protected endpoints; health/liveness remains public.

The matrix above was approved by the repository owner on 2026-11-26
(see [DECISIONS.md](../../DECISIONS.md), D2). Enforcement is still opt-in and
deferred until ADR-0001 provides verified roles; the `X-User-Role` header is
not a production identity source.

## Consequences

- Adding a role check to every endpoint increases test surface; each protected
  route needs at least an allowed-role and a denied-role test.
- A deny-by-default rule means a missing or unknown claim fails closed, which
  can break clients until claims are correctly configured.
- Role names must be mapped from IdP groups/claims (ADR-0001); if the IdP does
  not supply groups, a local mapping must be maintained.
- Object-level ownership checks require persisting ownership metadata for
  sessions/saved views. Saved views now carry a provisional in-memory owner
  from the `X-User-ID` header; sessions remain in-memory with no owner field,
  and neither mechanism satisfies the signed-off authorization model yet.
- The Streamlit frontend must handle 403 responses with a safe message.

## Human input required

- **Role matrix sign-off:** confirm the three roles and the allowed operations
  for query, export, mutation, and shared objects (including who may delete
  another user's conversation or saved view).
- Which role, if any, may use the development-only `generate-data` endpoint in
  each environment, and whether that endpoint should be disabled in production.
- Source of role claims (IdP group claim name vs local mapping) and who assigns
  the admin role.
- Named owner and sign-off date.

## Alternatives considered

- **Two roles (reader/editor):** simpler but cannot separate administrative
  duties from analytical work; rejected because the roadmap names three roles.
- **Attribute-based access control:** more expressive for tenant/property
  rules, but far more complex; can be layered later if the signed-off matrix
  proves insufficient.
- **Client-side role checks only:** rejected; authorization must be enforced on
  the server on every request, never trusted from the frontend.
