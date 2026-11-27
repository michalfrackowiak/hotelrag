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
client-supplied request fields. Exports are shipped provisionally and must be
intersected with the approved classification allowlist — row-level `adr` and
`revenue` are not exportable (D7). Saved views are implemented provisionally
for Phase 3 using a client-supplied `X-User-ID`
header that defaults to `anonymous`: reads allow the owner plus explicitly
shared views, while rename/update/share/duplicate/delete deny other owners.
This is a placeholder rather than authentication and must be replaced by the
verified identity (D1) and the approved role matrix below before production use.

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
- **Export endpoints** (shipped): require analyst; export payloads carry the
  same provenance and filters as the on-screen view.
- **Mutation endpoints** (`/generate-data`, imports/seed operations):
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
deferred until D1 provides verified identity and roles; the `X-User-Role` header is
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
  and neither mechanism satisfies the approved authorization model yet.
- The Streamlit frontend must handle 403 responses with a safe message.

## Implementation prerequisites (decision recorded — D2)

The three roles and their allowed operations, including the admin-only
`generate-data` rule and the deny-by-default owner override, were approved by
the repository owner on 2026-11-26 ([DECISIONS.md](../../DECISIONS.md), D2).
No matrix sign-off is pending. The remaining items are implementation inputs:

- Verified identity (D1) before any role claim is trusted; `X-User-Role` must
  never be an enforcement input once the guards are on.
- Confirm the role claim name (`OIDC_CLAIM_ROLES`, default `roles`) and who
  assigns `administrator` when D1 lands.
- Wire `principal.caller_id` into owner-or-administrator checks on saved views,
  conversations, sessions and feedback; the current header comparison is a
  placeholder.
- Allowed-role/denied-role negative tests on a disposable stack, including
  `AUTHORIZATION_ENFORCED=true` with `AUTH_ENABLED=false` failing closed.

## Alternatives considered

- **Two roles (reader/editor):** simpler but cannot separate administrative
  duties from analytical work; rejected because the roadmap names three roles.
- **Attribute-based access control:** more expressive for tenant/property
  rules, but far more complex; can be layered later if the approved matrix
  proves insufficient.
- **Client-side role checks only:** rejected; authorization must be enforced on
  the server on every request, never trusted from the frontend.
