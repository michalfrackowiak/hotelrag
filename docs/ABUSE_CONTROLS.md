# Abuse controls (Phase 4 P1)

**Status: provisional.** These controls bound accidental or cheap abuse in the
current prototype. They are **not authentication and not authorization**.
Caller identity still comes from an optional, client-supplied `X-User-ID`
header (default `anonymous`) combined with the TCP client host. The header can
be spoofed, and the client host may be a proxy address. The
[ADR-0002](adr/0002-authorization-and-roles.md) matrix is approved (2026-11-26),
but auth-aware enforcement is opt-in and off by default until verified identity
exists (D1); do not rely on these limits to protect sensitive data or
administrative operations in production.

All state is process-local and in-memory: counters reset on restart and are not
shared between backend workers.

## Configuration

All settings are environment variables validated in `backend/config.py`; see
`.env.example` for the annotated defaults.

| Variable | Default | Valid range | Purpose |
|---|---:|---:|---|
| `RATE_LIMIT_REQUESTS_PER_MINUTE` | `600` | `0`–`1,000,000` | Sustained requests per caller in a rolling 60 s window. `0` disables the middleware entirely. |
| `RATE_LIMIT_BURST` | `200` | `1`–`100,000` | Maximum requests in any rolling 1 s window; must not exceed the per-minute limit when enabled. |
| `MAX_UPLOAD_BYTES` | `5242880` | `1`–`5242880` | Configured upload ceiling (5 MiB, matching `imports.MAX_UPLOAD_BYTES`). The effective cap is `min(MAX_REQUEST_BODY_BYTES, MAX_UPLOAD_BYTES, endpoint cap)`. |
| `MODEL_DAILY_TOKEN_QUOTA` | `0` | `0`–`100,000,000` | Estimated tokens allowed per caller per UTC day. `0` disables quota accounting. |
| `AUDIT_LOG_ENABLED` | `true` | boolean | Enables structured audit JSON lines. |

The defaults are deliberately generous: the existing in-process test suite
issues many rapid HTTP requests from one client, and a tight burst value would
break it. Tune them down for a real deployment after identity is trustworthy.

## Rate limiting

`backend/abuse.py` implements a thread-safe sliding-window limiter keyed by a
salted hash of `caller_identity(X-User-ID, client host)`. A denied check does
**not** consume a slot, so retries do not extend the penalty. Both windows
slide (timestamps are retained rather than bucketed):

- no more than `RATE_LIMIT_REQUESTS_PER_MINUTE` requests in the last 60 seconds;
- no more than `RATE_LIMIT_BURST` requests in the last 1 second.

Exceeding either limit returns HTTP `429` with the unified error body and a
`Retry-After` header (integer seconds, at least 1):

```json
{"detail": "Too many requests; slow down and retry later", "code": "rate_limited", "request_id": "<uuid4 hex>"}
```

Health/liveness and readiness (`/api/v1/health`, `/api/v1/health/live`,
`/api/v1/health/ready`) and the docs paths (`/docs`, `/redoc`,
`/openapi.json`, `/docs/oauth2-redirect`) are exempt. In `backend/main.py` the
rate-limit middleware is registered before the body-size middleware, so it runs
*inside* CORS and the established 413 check: request-id → CORS → 413 → rate
limit → routers. Existing routers (imports, export, feedback, views, compare,
health, RAG) are unchanged.

## Upload limits

`MAX_UPLOAD_BYTES` centralizes the upload ceiling (5 MiB). It cannot exceed the
import endpoint's own `MAX_UPLOAD_BYTES`, and the global `MAX_REQUEST_BODY_BYTES`
middleware still returns the unified `413` / `payload_too_large` response for
oversized bodies. Upload handlers should treat this setting as a documented
ceiling; no router was modified in this phase.

## Model token quotas

`estimate_tokens(prompt, answer)` uses a simple heuristic of roughly four
characters per token. It is an **estimate for cost guardrails only**: it is not
a tokenizer, not the provider's token count, and not a billing figure.

`TokenQuota.check(key, tokens)` tracks cumulative estimated tokens per caller
for the current UTC day, resets at 00:00 UTC, and never consumes tokens on a
denied check. A caller over quota receives a safe `429` with
`code: "quota_exceeded"`, built directly by `backend/rag.py::answer_question`
from `abuse.quota_error()`.

`abuse.check_model_quota()` (re-exported as `main.token_quota_decision()`) is
wired into `/ask` through the quota decision in `backend/rag.py` when
`MODEL_DAILY_TOKEN_QUOTA` is enabled (default `0` disables it). The count is an
**estimate for cost guardrails only**, not billed tokens. With a spoofable
identity the quota is trivially bypassed, so real enforcement still depends on
verified identity (D1); the ADR-0002 matrix is approved but enforcement is
opt-in and off by default.

## Audit events

`abuse.audit_action(action, ...)` (also re-exported as `main.audit_action`) emits
one JSON line to the `audit` logger for administrative/mutating actions. A
thin helper is provided rather than editing every router; feature modules can
opt in without importing the whole application.

Allowed `action` values: `create`, `update`, `upload`, `import`, `rollback`,
`delete`, `share`, `synthetic_generate`. Allowed `outcome` values: `success`,
`failure`, `denied`. Unknown values raise `ValueError` (fail closed). The
`target_id` must be an identifier-like string or integer (letters, digits,
`.`, `_`, `:`, `-`); free text raises `ValueError`, so payloads, passwords,
comments and exception text cannot enter an audit line through this helper.

Each line contains exactly these fields:

| Field | Meaning |
|---|---|
| `event` | Always `"audit"`. |
| `timestamp` | Timezone-aware UTC ISO-8601 timestamp (milliseconds, `Z`). |
| `action` | One of the allowlisted actions above. |
| `caller_hash` | Per-process salted SHA-256 of the caller identity; the raw `X-User-ID` is never logged. |
| `request_id` | Value from the active request-id contextvar when available, otherwise `null`. |
| `outcome` | One of the allowlisted outcomes above. |
| `target_id` | Validated identifier of the affected object, or `null`; never a payload or message. |

Example:

```json
{"event":"audit","timestamp":"2026-11-26T10:15:30.123Z","action":"rollback","caller_hash":"<sha256>","request_id":"<uuid4 hex>","outcome":"success","target_id":"imp-7f3a"}
```

`set_request_id_provider()` lets `main.py` supply its existing `request_id_var`
without creating a circular import. Set `AUDIT_LOG_ENABLED=false` to suppress
emission. The salt is per-process, so hashes are correlation keys within one
process only; a stable deployment salt must be designed with real identity.

## What still needs verified identity (D1)

- Verified identity and role claims in place of `X-User-ID` for rate-limit,
  quota and audit keys (no spoofable header in a security decision).
- Enabling the per-role limits and deny-by-default authorization scaffold in
  `backend/route_guards.py` on administrative routes (off by default).
- Cross-worker/centralized counters and quotas if the service is scaled out.
- Durable audit storage, retention policy and a stable caller hash.
