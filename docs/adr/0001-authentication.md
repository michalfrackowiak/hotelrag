# ADR-0001: Authentication (OIDC / OAuth2 integration)

- **Status:** proposed — deferred by owner 2026-11-26; `AUTH_ENABLED=false` until IdP details and a JWT/JWKS library are chosen
- **Date:** 2026-11-25
- **Deciders:** human owner required (deferral recorded 2026-11-26)
- **Roadmap reference:** Phase 4, "Identity" (P0)

## Context

The current API has no authentication. All `/api/v1` endpoints (`/ask`,
`/analytics`, `/generate-data`, session deletion and cleanup, health) are open
to any caller that can reach the service. CORS is restricted to the origins in
`CORS_ORIGINS` and credentials are not allowed, which limits browser abuse but
is not authentication. `backend/config.py` contains no identity-provider
settings, and `docker-compose.yml` deploys only PostgreSQL, the backend, the
frontend, and optional Ollama — no identity provider or auth proxy is present.

The roadmap (Phase 4) requires integrating OIDC/OAuth2 or a managed identity
provider, with MFA handled by the provider. Doing this before role enforcement
(ADR-0002) and tenant scoping (ADR-0003) matters because those decisions depend
on identity claims (subject, groups, tenant).

## Decision

Adopt **OIDC (OpenID Connect) as the authentication protocol**, with OAuth2
authorization-code flow plus PKCE for interactive clients, and validate ID
tokens (signature, issuer, audience, expiry) in the backend on every protected
request. MFA is delegated to the identity provider rather than implemented in
the application. The application itself stores no passwords.

Design for a **pluggable provider** configured by environment (issuer/discovery
URL, client id, expected audience), so a managed IdP and a self-hosted OIDC
provider can be swapped without code changes. Keep health probes
(`/api/v1/health/live`, `/health`) unauthenticated for orchestration, and
protect the analytical, chat, mutation, and administrative endpoints.

This is a proposed default only; it is not implemented and must not be treated
as an approved design until a human owner signs off and supplies the inputs
below.

## Implemented scaffold

Phase 4 P0 added configuration and code seams only; the status above is
unchanged and the decision is **still proposed**.

- `backend/config.py` accepts `AUTH_ENABLED` (default `false`) plus required
  OIDC settings; enabling auth without valid issuer, audience, client id and
  https JWKS URL fails fast. No client secret is accepted or logged.
- `backend/identity.py` defines `IdentityContext`, a `TokenVerifier` protocol,
  a disabled-mode `NoopVerifier`, a `JWKSVerifier` that intentionally fails
  closed, and the `current_identity` / `require_roles` dependencies. It performs
  no cryptography and no network calls.
- `GET /api/v1/auth/me` returns only safe identity fields; no other route's
  authorization changed. Health, docs and metrics stay public.
- `docs/AUTHENTICATION.md` records the opt-in default, the exact boundary
  between scaffold and implementation, and the human sign-off checklist.

No token is accepted today: with `AUTH_ENABLED=true` the verifier returns a
fixed error until a maintained JWT library is chosen and implemented. MFA
enforcement and IdP registration also await the human inputs below.

## Consequences

- Every request to a protected endpoint gains an authentication dependency;
  tests and the Streamlit client must be updated to supply tokens.
- Provider outage affects sign-in; readiness behavior and a documented degraded
  mode are needed (the current readiness probe already distinguishes dependency
  failures).
- Token validation adds configuration surface (issuer, audience, JWKS) and new
  failure modes that need negative tests, per the roadmap's definition of done.
- Delegating MFA to the IdP means the application cannot enforce MFA policy
  locally; it can only require a token and inspect its claims.
- Client secrets must never be committed or logged; the repo already requires
  secrets in `.env` / environment and uses secret scanning in CI.

## Human input required

- **Tenant IdP URL / issuer (discovery endpoint)** and expected audience for
  each environment — these are deployment-specific and are not in the repo.
- **Client id and client-secret handling:** decide whether this is a public
  client (PKCE, no secret) or a confidential client, and where a secret would be
  stored (managed secret store vs environment). No credentials exist in the
  repository today and none should be added.
- **MFA policy:** confirm that MFA is enforced by the IdP, whether it is
  required for all roles or only analysts/admins, and the session/token lifetime
  expectations.
- Named owner and sign-off date for this decision.

## Alternatives considered

- **Managed identity provider (e.g. hosted OIDC SaaS):** less operational
  burden and easier MFA, but introduces a vendor dependency, cost, and data
  governance review. Viable with the same OIDC design if policy allows it.
- **Self-hosted OIDC provider:** full control and no external vendor, but the
  team must operate, patch, and back it up — significant for a small project.
- **OAuth2-only without OIDC:** authorization alone does not provide a standard
  identity token or user/role claims; rejected because Phase 4 needs a
  verifiable user identity and claim-based roles.
- **Basic/auth in the application:** rejected; no password storage is desired
  and MFA is an explicit roadmap requirement.
