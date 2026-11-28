# Authentication (Phase 4 P0)

**Status: scaffold — no token is accepted or verified yet.** See
[ADR-0001](adr/0001-authentication.md), whose deferral was recorded by owner
decision D1 (2026-11-26). This document describes the configuration and code
seams wired today and the implementation prerequisites in `DECISIONS.md` that
must be met before the API can be called authenticated.

## Opt-in default

`AUTH_ENABLED=false` by default. Local development and the existing test suite
need no identity provider and behave exactly as before: `GET /api/v1/auth/me`
returns an anonymous context and no route is gated. Setting `AUTH_ENABLED=true`
does **not** make the API secure in this revision — the verifier deliberately
fails closed (see below). Do not deploy with the assumption that auth is
enforced.

## Configuration

All variables are validated in `backend/config.py`; `.env.example` contains
placeholders only, never credentials. There is no client-secret setting: secret
handling is part of the ADR-0001 decision.

| Variable | Default | Validation | Purpose |
|---|---|---|---|
| `AUTH_ENABLED` | `false` | boolean | Master opt-in. Every other `OIDC_*` value is ignored for enforcement while false. |
| `OIDC_ISSUER_URL` | unset | required, absolute `https` URL when enabled | Expected token issuer. |
| `OIDC_AUDIENCE` | unset | required, non-empty when enabled | Expected token audience. |
| `OIDC_CLIENT_ID` | unset | required, non-empty when enabled | Interactive client id (PKCE/public-client handling is a human decision). |
| `OIDC_JWKS_URL` | unset | required, absolute `https` URL when enabled | Public signing-key set location. |
| `OIDC_ALLOWED_ALGORITHMS` | `["RS256"]` | non-empty list; `none` rejected | Algorithms the future verifier may accept. |
| `OIDC_CLAIM_SUBJECT` | `sub` | non-empty string | Claim used as the stable subject. |
| `OIDC_CLAIM_ROLES` | `roles` | non-empty string | Claim used to populate roles. |
| `OIDC_CLOCK_SKEW_SECONDS` | `60` | `0`–`300` | Future exp/nbf tolerance. |
| `AUTH_OPTIONAL_PATHS` | health/docs/metrics | absolute paths | Paths that stay public once auth is on; now honored by the identity dependency and the opt-in route guards. Built-in health, docs and metrics paths for `API_PREFIX` are always added by validation. |

Validation errors name fields only; OIDC values and tokens are never logged.
Health (`/api/v1/health`, `/health/live`, `/health/ready`), docs and metrics
remain public.

## What is implemented

- `backend/identity.py` defines `IdentityContext` (subject, roles, a filtered
  subset of allowlisted claims, token id and an `authenticated` flag) and
  `to_dict()`, which exposes only non-sensitive fields. Emails, names and
  arbitrary provider claims are filtered out.
- A `TokenVerifier` protocol describes the seam for a real verifier.
  `NoopVerifier` is used only while auth is disabled; `JWKSVerifier` holds the
  configured settings and **always raises** `AuthError` with the fixed message
  `OIDC verifier requires a JWT library; install and configure one before enabling auth`.
  No cryptography, JWKS download or token parsing is performed.
- `verify_bearer_token()` fails closed when auth is disabled and otherwise
  delegates to the active verifier. `set_verifier()` allows a future
  library-backed verifier (or a hermetic test double) to be installed.
- `current_identity` is a FastAPI dependency: it parses exactly one
  `Bearer <token>` header, returns the anonymous context without blocking while
  auth is disabled, and raises a unified `401` with a fixed detail when a token
  is missing or invalid. `main.py` renders `HTTPException` through the existing
  `ErrorResponse` handler, so errors keep `detail`, `code`, `request_id` and
  `X-Request-ID`. Tokens and exception text are never echoed.
- `require_roles(*roles)` is a dependency factory for future role checks: it
  denies by default when auth is enabled and is an explicit **no-op returning
  the anonymous context** when disabled. It is not used to gate any current
  route.
- `GET /api/v1/auth/me` is a new read-only endpoint returning `to_dict()`. It is
  additive: no existing endpoint's behavior or authorization changed. CORS now
  permits the `Authorization` header so browser clients can call it; credentials
  remain disallowed.

## What is NOT implemented

- **Signature verification.** There is no JWT dependency in the declared
  requirements, and none was added. Decoding a token without verifying its
  signature, issuer, audience, expiry and `nbf` (with the configured skew) would
  be fake security, so `JWKSVerifier` rejects every token.
- **MFA enforcement.** MFA is delegated to the identity provider per ADR-0001.
  The application cannot confirm an MFA assertion until a provider, its claim
  contract and its policy are chosen as inputs to D1.
- **Provider registration / discovery.** No IdP URL, tenant, client id, secret
  store, redirect URI, PKCE flow or login endpoint is configured. `.env.example`
  uses `.invalid` placeholders; none are usable.
- **Global route protection.** Except for `/auth/me` and the owner-resolution helper
  (`sessions.current_owner()`, used by `/ask`, saved views, conversations and feedback), no endpoint
  calls `current_identity` directly; with auth on, that helper resolves the verified subject and
  fails closed on an invalid token. Opt-in authorization/tenant middleware exists in
  `backend/route_guards.py` but `AUTHORIZATION_ENFORCED` and
  `TENANT_ISOLATION_ENFORCED` default to `false`; it must never be enabled
  without a verified identity. Provisional `X-User-ID` / `X-User-Role` headers
  remain unverified and are ignored for ownership decisions once auth is on; see
  [ABUSE_CONTROLS.md](ABUSE_CONTROLS.md).
- **Authorization and tenant scoping.** The ADR-0002 matrix is approved but
  enforcement is opt-in/off by default (D2); ADR-0003 decided single-tenant v1
  with inert seams (D3). Neither is active until D1 supplies verified claims.

## Human sign-off checklist

Before `AUTH_ENABLED=true` may be considered safe, a human owner must:

1. Accept or amend ADR-0001 (add a named decider and sign-off date) and choose
   OIDC vs. a managed identity provider.
2. Choose a maintained JWT/JWKS verification library, add it to the declared
   dependencies, and implement `TokenVerifier.verify` (signature, issuer,
   audience, expiry, `nbf`, algorithm allowlist, JWKS caching and key rotation).
3. Supply the real issuer, audience, client id, JWKS URL and secret-storage
   strategy for each environment; decide public PKCE client vs. confidential
   client. Never commit a secret.
4. Confirm the IdP enforces MFA, for which roles, and the token/session lifetime.
5. Decide which paths stay public and attach `current_identity` / `require_roles`
   to the routes that need them (a separate authorization task).
6. Add negative tests for tampered, expired, wrong-issuer, wrong-audience and
   wrong-algorithm tokens, plus a sign-in integration test against the chosen
   IdP, and re-run CI.
