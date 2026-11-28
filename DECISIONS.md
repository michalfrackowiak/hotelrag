# Human decision packet — remaining production gates

> **Documentation only.** This packet does not change application code, settings, requirements,
> ROADMAP.md checkboxes, or records any commit. All eight decisions are **DECIDED** — five
> (D1–D5) on 2026-11-26 and three (D6–D8) on 2026-11-27. Capacity/SLO, Gate and other numeric
> values remain **PROPOSED** unless explicitly approved: the D7 retention values were approved
> 2026-11-27, while SLO/Gate/capacity numbers remain PROPOSED and must be confirmed or replaced by
> a named owner. No new credentials, tenants, provider accounts, or SLO numbers are introduced.
> Placeholders use `<ANGLE_BRACKETS>`.

## 1. One-page summary

**What is already shipped and safe.** Phases 0–3 and most Phase 4 *scaffolds* are present: validated
environment configuration with placeholder-only `.env.example`; restricted CORS, request limits,
unified error bodies, `X-Request-ID`, and separate liveness/readiness probes; shared metric layer,
golden fixtures, bounded filter-aware analytics cache, provenance/citations, deterministic refusal
gate, and isolated in-memory sessions; local FAISS with atomic directory swap, process lock,
debounced incremental updates, and explicit recovery mode; Ollama-only provider configuration;
in-process observability and hermetic docs/eval harnesses; stdlib-only policy modules for
authorization, tenancy, data protection, retention, and jobs. These are real, tested seams — but
they are **not** enforcement.

**What U0–U2 actually implemented (verified, but not a flag flip).** The RAG path now uses one
gated retrieval result for the answer and its citations, with a dedicated standalone-question prompt
for follow-ups; sessions and `/ask` resolve an owner from the same identity source as
`/conversations`; histogram buckets are cumulative and DB credentials are URL-encoded; the approved
export allowlist is applied to row-level exports and chat sources; enforcement flags fail closed
without verified identity; object ownership is checked in views/sessions/feedback; abuse keys use
the verified subject, body limits count streamed bytes, quota denial returns the unified 429,
denials are audited, and secrets are validated at startup. CI now fails on a configured-but-dead DB,
exercises Alembic up/down, and runs against a full hashed lock with a clean `pip-audit`. Verification
is 715 passed / 5 optional skips with `ruff check`, `ruff format --check` and `mypy backend` clean.
U2 staged an opt-in nightly real-Ollama eval gate (nothing measured; thresholds still PROPOSED),
manual drill scripts with empty evidence directories (no drill has passed or been recorded), and
Compose hardening (analytics-only default, Ollama profile with healthcheck, hashed frontend pins
from the lock). None of this enables a deferred control.

**What is flagged-only (enabled nowhere).** `AUTH_ENABLED=false`; `JWKSVerifier` rejects every
token (no JWT library); MFA and IdP registration absent; `authorization.py` is called by the
opt-in middleware in `backend/main.py` via `backend/route_guards.py`, but `AUTHORIZATION_ENFORCED`
defaults to `false`; `tenancy.py` headers are client-supplied and the migration `0004`
columns are inert; `backend/jobs.py` is an in-memory queue with persistence off and no broker or
worker; `LLM_PROVIDER` accepts only `ollama`; remote providers, read replicas, object storage,
dedicated vector search, TLS, encryption at rest, secret-manager integration, automated deletion,
and legal hold are unimplemented; all capacity targets, scale-out thresholds, and the eval set's
quality-gate status are unapproved. Roadmap Phase 4 boxes record scaffolding and approved policy,
not production readiness; the associated ADRs are a mix — ADR-0002/0003/0006 accepted, ADR-0001
proposed/deferred — and the boxes are not evidence of enforcement.

**All decisions recorded; implementation prerequisites remain.** All eight items in section 2
were decided by the repository owner (five on 2026-11-26, three on 2026-11-27). The distinction
after U0–U2 is:

- **Implemented and verified:** scaffolds, guards, owner checks, abuse/audit/secret-validation
  wiring, CI integrity, safe default flags and the verification suite listed above.
- **Still deferred by decision, not by an open question:** real OIDC/JWKS verification, enabling
  `AUTH_ENABLED`, `AUTHORIZATION_ENFORCED` or `TENANT_ISOLATION_ENFORCED`, tenant scoping,
  secrets-management/TLS/backup-encryption/retention-deletion implementation, a durable broker,
  scale-out, and approval of any PROPOSED SLO/capacity/quality number.

Those deferred items are IMPLEMENTATION prerequisites — no JWT verifier or IdP values, no measured
SLOs, no secret manager/TLS/backup encryption implemented, no broker, plus the listed negative
tests — not open decisions:
- **D1 + D7** block `AUTH_ENABLED=true` (no verifier, no IdP values, no managed secret injection).
- **D2** is decided (matrix approved): wiring exists in the `backend/main.py` middleware via
  `backend/route_guards.py`, but `AUTHORIZATION_ENFORCED` is off by default; `X-User-Role` is a
  spoofable development header, never used for real enforcement until D1 supplies verified roles.
- **D3** is decided: single-tenant for v1, with multi-tenancy out of scope by owner decision
  (2026-11-26); no multi-tenant enablement is planned.
- **D4 + D7** block the v1.0 exit criteria (documented/monitored SLOs, encrypted transport/backups,
  managed secrets) — no measurements exist.
- **D5 + D6** bar any non-Ollama provider or scale-out flip in v1; a future flip needs governance,
  eval, and Gate 0 + 1–4 evidence plus a new/superseding decision.
- **D8** keeps the in-process job boundary for v1; durable-job enablement (and the Phase 5
  connectors/reports foundation) awaits volume/SLO inputs and a broker decision.

Production is not enabled by flipping a single flag: each flip below has mandatory negative tests.

## 2. Decision register (all recorded)

| ID | Area | Decision addressed | Recommended default (accepted where noted) | Human input (implementation / future flips) | ADR link | Blocking? | Status |
|---|---|---|---|---|---|---|---|
| D1 | Identity | JWT/JWKS library, IdP issuer/audience/client id, MFA enforcement, PKCE vs confidential client, token lifetimes | OIDC auth-code + PKCE public client, backend JWKS verification, MFA at IdP; `AUTH_ENABLED=false` until signed | Named owner; `<ISSUER_URL>`, `<AUDIENCE>`, `<CLIENT_ID>`, `<JWKS_URL>`, library choice, MFA scope, token TTLs | [ADR-0001](docs/adr/0001-authentication.md) | Yes — `AUTH_ENABLED` | DECIDED — deferred; `AUTH_ENABLED=false` until IdP details exist |
| D2 | Authorization | viewer/analyst/admin matrix, role claim name, admin assigner, `generate-data` exposure | Keep approved 3-role deny-by-default matrix; admin-only `generate-data`, disabled in prod | Matrix sign-off received; role claim name; who assigns admin; delete-other-user rule | [ADR-0002](docs/adr/0002-authorization-and-roles.md) | Yes — route gating | DECIDED — matrix approved; enforcement deferred until D1 |
| D3 | Tenancy | Multi-tenancy in scope? tenant claim, property semantics, cross-tenant benchmarking | Single-tenant now, tenant-ready schema seam; no header-derived scope | Scope decision; `<TENANT_CLAIM>`, ID format, property semantics, benchmarking plan, index layout | [ADR-0003](docs/adr/0003-tenant-isolation.md) | Yes if multi-tenant | DECIDED — single-tenant for v1; multi-tenancy out of scope |
| D4 | Capacity / SLO | Production hardware, dataset size, concurrency/RPS, latency budgets, 99.9% error-budget window, load-test owner | Keep current stack; approve inputs and confirm/replace **PROPOSED** budgets only after measured runs | Hardware spec, dataset tier, peak concurrency/RPS, latency budgets, observation window, named load-test owner | No ADR — [CAPACITY_PLAN.md](docs/capacity/CAPACITY_PLAN.md), [DECISION_GATES.md](docs/scaleout/DECISION_GATES.md) | Yes — v1.0 exit criteria | DECIDED — keep all targets PROPOSED; no numbers approved |
| D5 | Providers | Allowed model providers, prompt redaction/retention, token/cost quotas, fallback providers | Ollama-only for v1 (ADR-0006 accepted, D5); keep Ollama mandatory fallback | Allowed providers & classifications, redaction approver, quotas/rate limits, fallback requirement | [ADR-0006](docs/adr/0006-model-provider-abstraction.md), [ADR-0010](docs/adr/0010-remote-model-providers.md) | Yes for any remote provider | DECIDED — local Ollama only; remote providers not permitted |
| D6 | Storage / scale-out | Dedicated vector DB threshold, replica stale-read tolerance, object-storage classification/egress, remote-provider policy | Keep local FAISS / single Postgres / named volumes; no scale-out until gates pass | Confirm/replace Gate 1–4 thresholds; stale-read policy; data/egress policy; ops owners | [ADR-0004](docs/adr/0004-vector-storage.md), [ADR-0007](docs/adr/0007-dedicated-vector-search.md), [ADR-0008](docs/adr/0008-read-replicas.md), [ADR-0009](docs/adr/0009-object-storage.md), [ADR-0010](docs/adr/0010-remote-model-providers.md) | No scale-out flip in v1 | DECIDED — Option A accepted 2026-11-27: no scale-out for v1; gates stay PROPOSED |
| D7 | Data protection | Retention values (PROPOSED at review; approved 2026-11-27), legal-hold owner, secret manager, TLS/termination, backup encryption | Approve (or replace) PROPOSED retention, managed secret store, TLS at edge and to Postgres, encrypted backups | Retention approvers per category, legal owner, secret manager + rotation/break-glass, TLS owner, key manager | No ADR — [DATA_PROTECTION.md](docs/DATA_PROTECTION.md), [RETENTION.md](docs/RETENTION.md) | Implementation pending | DECIDED — Option A accepted 2026-11-27; PROPOSED retention values approved |
| D8 | Background jobs | Broker choice, job volume/SLO, delivery guarantees, dead-letter owner/retention | Keep in-process job boundary; choose broker only after volume/SLO inputs; at-least-once + idempotency + dead letter | Broker/service policy, volumes & latency targets, delivery guarantee, dead-letter owner/retention, payload data class | [ADR-0005](docs/adr/0005-background-jobs.md) | No broker in v1 | DECIDED — Option A accepted 2026-11-27: in-process boundary; broker after volume/SLO inputs |

### 2.1 Recorded decisions (2026-11-26 and 2026-11-27, repository owner)

| ID | Decision | Consequence |
|---|---|---|
| D1 | Defer real OIDC until issuer/audience/client ID and a JWT/JWKS library are chosen. | `AUTH_ENABLED` stays `false`. `JWKSVerifier` continues to reject every token; no unverified token is ever accepted. |
| D2 | Approve the proposed viewer / analyst / administrator matrix. | Matrix is authoritative in `docs/AUTHORIZATION.md`. `AUTHORIZATION_ENFORCED` stays `false` until D1 provides verified roles, so the spoofable dev header is never used for real enforcement. |
| D3 | Single-tenant for v1; multi-tenancy out of scope. | `TENANT_ISOLATION_ENFORCED` stays `false`; migration `0004` and `tenancy.py` remain inert seams. No tenant/property scoping is claimed. |
| D4 | Keep all capacity/SLO targets PROPOSED; approve no numbers yet. | No SLO is monitored as an agreed target; capacity docs keep their "not measured" disclaimers. |
| D5 | Local Ollama only; remote model providers not permitted. | `LLM_PROVIDER=ollama` remains the only accepted value; ADR-0006/0010 stay gated. |
| D6 | No scale-out for v1: local FAISS (atomic swap + lock), single Postgres primary, named Docker volumes, Ollama (recommended Option A accepted 2026-11-27). | Gate 0 is open and no evidence of need exists; the offline retrieval proxy is not real-embedding evidence. Gate thresholds stay PROPOSED. Any future flip requires Gate 0 + relevant Gate 1–4 evidence and a new/superseding ADR. |
| D7 | Approve the PROPOSED retention values and require a managed secret store, TLS at the edge/ingress and to Postgres (`sslmode=verify-full` with trusted CA), and encrypted backups (recommended Option A accepted 2026-11-27). | Approved POLICY values: `analytics_raw=1095 days`, `feedback=180 days`, `audit=365 days`, `sessions=30 days`, `derived_indexes=rebuild-only`. Implementation is NOT done — no secret manager/TLS/backup encryption, legal-hold workflow, deletion job, or ingestion timestamp column yet. Concrete vendor/key/owner placeholders remain implementation inputs. |
| D8 | Keep the in-process job boundary for v1; select a broker only after volume/SLO inputs (recommended Option A accepted 2026-11-27). | No broker service now. A future durable worker must provide at-least-once delivery + idempotency keys + bounded backoff + dead-letter handling while preserving D2/D3 scope and provenance. |

## 3. Detailed decisions

Options are ordered with the recommendation first. D1–D5 were decided on 2026-11-26; D6–D8
were decided on 2026-11-27. For D6–D8 the accepted Option A is marked below and the other options
are retained as context only (not chosen). Their sign-off placeholders are replaced by recorded
decision lines; earlier sign-off lines are kept for provenance.

### D1 — Identity (ADR-0001)

- **Option A — Recommended: OIDC authorization-code + PKCE public client, backend JWKS verification, MFA at IdP.** No client secret to store or rotate; matches the existing scaffold
  (`OIDC_CLAIM_SUBJECT=sub`, `OIDC_CLAIM_ROLES=roles`, RS256 allowed, health/docs/metrics public).
  Choose and add a maintained JWT/JWKS library (e.g. `PyJWT` + `PyJWKClient`, or `Authlib`) and
  implement signature, issuer, audience, `exp`, `nbf`, algorithm allowlist, JWKS caching/rotation.
  Example values: `OIDC_ISSUER_URL=https://<ISSUER_HOST>/<TENANT>`,
  `OIDC_AUDIENCE=<API_AUDIENCE>`, `OIDC_CLIENT_ID=<CLIENT_ID>`,
  `OIDC_JWKS_URL=https://<ISSUER_HOST>/<TENANT>/.well-known/jwks.json`. Token lifetimes to be
  supplied by owner: `<ACCESS_TOKEN_TTL>`, `<SESSION_TTL>`; MFA scope: all roles or analysts+admins.
- **Option B — Confidential client with a managed-secret-store client secret.** Valid if policy
  requires server-held secrets; secret injected per D7, never committed or logged.
- **Option C — Managed/hosted OIDC provider.** Same OIDC contract, lower operations burden; needs
  vendor/data-governance review and a named account owner.
- **Option D — Keep `AUTH_ENABLED=false` (development only).** Not acceptable for production.

**Sign-off:** Owner `<NAME>` / Date `<YYYY-MM-DD>` / Decision `________________`

### D2 — Authorization (ADR-0002)

- **Option A — Recommended: keep the three roles and the approved matrix in `docs/AUTHORIZATION.md`,
  deny by default, owner-or-administrator object override, roles from verified claim `roles`.**
  `viewer`: read/chat/own conversations; `analyst`: + export/import/own saved views; `administrator`:
  + rollback, `data:generate`, feedback review, audit, and override on shared objects. Keep
  `SYNTHETIC_DATA_ENABLED=false` and disable `generate-data` entirely in production.
- **Option B — Two roles (reader/editor).** Simpler, but cannot separate admin duties; roadmap names
  three roles.
- **Option C — Local verified-subject → role mapping** if the IdP cannot supply groups; owner of the
  mapping must be named and mapping reviewed.
- **Option D — Attribute-based access control later**, layered on after the matrix proves insufficient.

Confirm: who assigns `administrator` (`<ADMIN_ASSIGNER>`), which role may delete another user's
objects, and the exact role claim name (`OIDC_CLAIM_ROLES`, default `roles`).

**Sign-off:** Owner `<NAME>` / Date `<YYYY-MM-DD>` / Decision `________________`

### D3 — Tenancy (ADR-0003)

- **Option A — Recommended: single-tenant now, tenant-ready seams.** Keep the inert migration `0004`
  columns and `TENANT_ID=default` compatibility scope; keep client headers non-authoritative; wire
  scope only from a verified claim if multi-tenancy is later approved. No multi-tenant flip on the
  strength of `tenancy.py` or migration `0004`.
- **Option B — Multi-tenant from v1.0.** Tenant from `<TENANT_CLAIM>` only (`source="verified_claim"`);
  mandatory scope on every repository query, cache, index, conversation, view, feedback, export, and
  job; index layout = tenant metadata filter or per-tenant index (`<INDEX_LAYOUT>`).
- **Option C — Deployment-per-tenant (separate stacks).** Strong isolation, no tenant claim needed;
  acceptable only with an explicit one-tenant-per-deployment decision; no shared benchmarking.

Confirm: identifier format (`<TENANT_ID_FORMAT>`), whether a user may belong to multiple tenants,
property semantics (exact match vs tenant-wide principal), whether cross-tenant benchmarking is
planned (needs a separate governed aggregates path), and which layer owns the tenant claim.

**Sign-off:** Owner `<NAME>` / Date `<YYYY-MM-DD>` / Decision `________________`

### D4 — Capacity / SLO (CAPACITY_PLAN.md, DECISION_GATES.md)

- **Option A — Recommended: supply missing inputs, run the documented load/failure procedures on an
  agreed hardware + dataset snapshot, then confirm or replace the PROPOSED budgets and approve the
  SLO.** Roadmap target is 99.9% monthly availability (unmeasured); owner must set the
  `<OBSERVATION_WINDOW>` and error-budget/alert policy. Only 79,887 rows (cleaned CSV) is an agreed
  input; tiers C/D and concurrency tiers C0–C3 are PROPOSED placeholders. Name the load-test owner.
- **Option B — Adopt the PROPOSED budgets as written.** Not defensible without measurements; would
  publish estimates as results.
- **Option C — Defer any SLO claim until evidence exists** and keep v1.0 exit criteria explicitly
  unmet; production enablement remains blocked.

Confirm/replace every PROPOSED threshold, latency budget, and error ceiling; agree peak
concurrency/RPS and whether `/ask` latency is an SLO. No RPS number is approved today.

**Sign-off:** Owner `<NAME>` / Date `<YYYY-MM-DD>` / Decision `________________`

### D5 — Providers (ADR-0006 / ADR-0010, Gate 4)

- **Option A — Recommended: Ollama-only; no remote provider (ADR-0006 accepted for v1, D5).**
  Keep `LLM_PROVIDER=ollama`; keep Ollama as mandatory local fallback; approve and wire
  `MODEL_DAILY_TOKEN_QUOTA` (currently `0`, which disables it; it **is** wired into `/ask` as an **estimate-only** guard via `backend/rag.py`, not a billed token count) and rate limits. No prompt or
  context leaves the machine today.
- **Option B — Allow named managed providers for approved data classifications** (`<PROVIDER_NAME>`,
  `<DATA_CLASSIFICATION>`), with redaction/privacy review, real-model eval on the signed-off set,
  versioned prompt/model/index records, and a tested rollback.
- **Option C — Managed provider as default with Ollama fallback.** Conflicts with local-first and
  needs full governance sign-off; rejected for now.

Confirm: allowed providers, prompt/context redaction and retention rules and their approver,
token/cost quotas and rate limits (confirm or replace the PROPOSED Gate 4 ceiling), and whether
fallback is mandatory.

**Sign-off:** Owner `<NAME>` / Date `<YYYY-MM-DD>` / Decision `________________`

### D6 — Storage / scale-out (ADR-0004/0007/0008/0009/0010, DECISION_GATES.md)

- **Option A — ACCEPTED 2026-11-27 (recommended, chosen): no scale-out.** Keep local FAISS
  (atomic swap + lock), a single Postgres primary, named Docker volumes, and Ollama. Gate 0 is
  open for every option; no evidence of need exists and the offline retrieval proxy is not a
  real-embedding result.
- **Option B — Dedicated vector search after Gate 0 + all Gate 1 (not chosen).** Would require a
  superseding ADR to ADR-0004; confirm/replace G1 thresholds and verify score direction and
  citation equivalence.
- **Option C — Read replica after Gate 0 + Gate 2 (not chosen).** Would require a new ADR and an
  approved stale-read policy (`<STALE_READ_POLICY>`); a replica is not a backup.
- **Option D — Object storage after Gate 0 + Gate 3 (not chosen).** Would require a new ADR,
  approved classifications, encryption, retention, deletion and egress rules, and a passing
  restore drill. Remote-provider policy follows D5 and Gate 4.

Implementation inputs (not blocking the recorded decision): confirm/replace every PROPOSED
threshold in Gates 1–4 and name the ops owner for credentials, backup/restore, and cost.

**Recorded decision:** repository owner (recommended actions accepted 2026-11-27) — Option A
accepted: no scale-out for v1. Gate 0 is open; any future flip requires Gate 0 + relevant Gate 1–4
evidence and a new/superseding ADR. All gate thresholds remain PROPOSED.

### D7 — Data protection (DATA_PROTECTION.md, RETENTION.md)

- **Option A — ACCEPTED 2026-11-27 (recommended, chosen): approve the PROPOSED retention values,
  require a managed secret store, TLS, and encrypted backups.** Approved values:
  `analytics_raw=1095 days`, `feedback=180 days`, `audit=365 days`, `sessions=30 days`,
  `derived_indexes=rebuild-only`. Implementation inputs: secret manager + injection and
  rotation/break-glass owner `<SECRET_MANAGER>`, `<SECRET_OWNER>`; TLS termination at edge/ingress
  for clients plus verified Postgres TLS (`sslmode=verify-full` with trusted CA `<CA_BUNDLE>`);
  backup-encryption key IDs and rotation `<KEY_IDS>`; legal-hold approver `<LEGAL_OWNER>` and
  hold-record location.
- **Option B — Keep proposals unsigned and defer to post-v1.0 (not chosen).** Would block
  production hardening.
- **Option C — Minimal subset first (managed secrets + TLS + backup encryption), retention/legal
  hold by a dated exception (not chosen).** Would require explicit written risk acceptance and a
  named owner.

Implementation inputs (not blocking the recorded decision): which categories are hold-eligible,
whether a stable feedback salt (`FEEDBACK_SESSION_SALT`) is required, and the deletion-job/
ingestion-column owner.

**Recorded decision:** repository owner (recommended actions accepted 2026-11-27) — Option A
accepted; retention values above approved as POLICY. Production requires a managed secret store,
TLS at the edge/ingress and Postgres `sslmode=verify-full` with a trusted CA, and encrypted
backups. Implementation is NOT done (no secret manager/TLS/backup encryption, legal-hold workflow,
deletion job, or ingestion timestamp column yet); vendor/key/owner placeholders remain inputs.

### D8 — Background jobs (ADR-0005)

- **Option A — ACCEPTED 2026-11-27 (recommended, chosen): keep the in-process job boundary now;
  select the broker only after volume/SLO inputs.** Then add a durable worker with at-least-once
  delivery + idempotency keys + bounded backoff + dead-letter handling; keep provenance and D2/D3
  scope on every job. No broker service is introduced for v1.
- **Option B — Introduce a broker immediately (not chosen)** (`<BROKER>` / `<BROKER_SERVICE>`):
  would accept a new service, credentials, monitoring, and runbooks, and requires an ops-policy
  decision.
- **Option C — Postgres-backed job table with polling (not chosen)** using the existing primary;
  viable and lower-footprint, but needs explicit concurrency/idempotency design.
- **Option D — In-process permanently (not chosen).** Rejected: restarts lose work and Phase 5
  scheduled reports and connectors depend on durable jobs.

Implementation inputs (not blocking the recorded decision): import/index/notification/report
volumes, acceptable job latency, delivery guarantee, dead-letter owner and retention, and whether
job payloads may contain tenant or personal data.

**Recorded decision:** repository owner (recommended actions accepted 2026-11-27) — Option A
accepted: in-process boundary for v1; no broker now. A future durable worker must provide
at-least-once delivery + idempotency keys + bounded backoff + dead-letter handling while preserving
D2/D3 scope and provenance; broker selection awaits volume/SLO inputs.

## 4. Enablement order

All decisions are recorded, but implementation order, prerequisites and negative tests still
apply — a recorded policy decision does not mean a control is implemented, and the guards/owner
checks/verification added in U0–U2 do not flip any flag. Follow this order:
P0 identity chain → hardening → evidence-gated retrieval/provider/scale-out → durable jobs. Flags
marked **new** below already exist in `backend/config.py` but default to `false`
(`AUTHORIZATION_ENFORCED`, `TENANT_ISOLATION_ENFORCED`); TLS/secret-manager/job flags are still to be
designed. Do not flip a flag until its negative tests pass on a disposable stack.

1. **After D7 (secret management/TLS) and D1 — enable identity.**
   - Flip/set: `AUTH_ENABLED=false → true`; set real `OIDC_ISSUER_URL`, `OIDC_AUDIENCE`,
     `OIDC_CLIENT_ID`, `OIDC_JWKS_URL`; confirm `OIDC_ALLOWED_ALGORITHMS=["RS256"]`,
     `OIDC_CLAIM_SUBJECT`, `OIDC_CLAIM_ROLES`, `OIDC_CLOCK_SKEW_SECONDS`, `AUTH_OPTIONAL_PATHS`.
     Add the chosen JWT library to `requirements.in` + lock; inject any secret via the managed store.
   - Negative tests before flip: tampered, expired, wrong-issuer, wrong-audience, unsigned, and
     `alg=none` tokens all return unified `401`; protected route without token returns `401`;
     health/liveness/readiness/docs/metrics remain public; no token or claim value appears in logs.

2. **After D2 — enforce authorization.** `AUTHORIZATION_ENFORCED=true` (flag already exists,
   default false); enforcement is middleware-based in `backend/main.py` + `backend/route_guards.py`
   — no per-route decorators needed. Keep `SYNTHETIC_DATA_ENABLED=false` and gate `data:generate`
   separately.
   - Negative tests: allowed-role and denied-role test for every protected route; anonymous → `403`;
     with auth on, `X-User-Role`/`X-User-ID` spoofing is ignored; cross-user and cross-tenant object
     access denied (404-for-private / 403-for-foreign-owner preserved); viewer/analyst cannot call
     `generate-data` or rollback; frontend shows a safe 403 state.

3. **After D3 — enable tenant scoping, only if multi-tenant was approved.** New settings:
   `TENANT_ISOLATION_ENFORCED=true` (new), tenant claim name from `<TENANT_CLAIM>` (new, e.g.
   `OIDC_CLAIM_TENANT`), index layout `<INDEX_LAYOUT>` (new); `TENANT_ID=default` retained only for
   single-tenant compatibility. Wire migration `0004` columns into model/read paths.
   - Negative tests: tenant A cannot read tenant B's row, chart, export row, or citation; cache keys
     differ and cross-tenant invalidation fails; tenant B's session/view/feedback id → `404`/`403`
     via all paths including legacy; a client-supplied tenant header/body cannot elevate scope;
     no header value logged; no authorization decision cached.

4. **After D4 + D7 — production hardening flips.** Keep `RAG_ENABLED` per deployment; flip
   `RAG_INDEX_RECOVERY_MODE=rebuild → fail` so a corrupt/stale index fails readiness; set approved
   rate limits (`RATE_LIMIT_REQUESTS_PER_MINUTE`, `RATE_LIMIT_BURST`), `MAX_UPLOAD_BYTES`, and
   `MODEL_DAILY_TOKEN_QUOTA` only after D5; add TLS/backup-encryption settings (new, e.g.
   `DB_TLS_MODE`, `CA_BUNDLE`, `BACKUP_ENCRYPTION_KEY_ID`).
   - Negative tests: readiness returns `503` for missing/corrupt/stale index and dependency outage;
     no healthy answer without evidence; plaintext DB connection rejected; restore drill rebuilds
     derived artifacts and does not copy an old index; secrets absent from dumps and logs.

5. **After real-embedding eval sign-off — retrieval changes.** Change `RAG_RETRIEVAL_K` (currently
   `4`) and/or `RAG_RELEVANCE_THRESHOLD`, `RAG_SCORE_IS_DISTANCE` only with a signed-off eval set and
   a real-embedding run. The offline proxy results never justify a production change.
   - Negative tests: Recall@5/grounding/refusal non-regression on the reviewed set; citation and
     provenance equivalence; score direction verified; rollback to the previous `k`/index succeeds.

6. **Provider changes — none approved in v1 (D5).** Do **not** broaden `LLM_PROVIDER` (accepts only
   `ollama`); ADR-0006 is accepted for v1 as Ollama-only. A future provider needs a new/superseding
   ADR plus Gate 4 evidence, then `<PROVIDER_NAME>` and approved quotas/rate limits.
   - Negative tests: G4.1 and G4.5 pass (zero secrets/PII in prompts); no evaluation regression;
     behavioral invariants (safety gate, citations, sessions, atomic swap, failure propagation)
     unchanged; tested rollback to Ollama; provider score semantics verified.

7. **Scale-out flips — none approved in v1 (D6, 2026-11-27).** Keep local FAISS (atomic swap +
   lock), a single Postgres primary, named Docker volumes and Ollama; Gate 0 is open and no need
   evidence exists. New Compose services, routing, credentials, or buckets are only possible under
   a future superseding decision after Gate 0 and the relevant Gate 1–4 evidence is recorded; all
   gate thresholds remain PROPOSED.
   - Negative tests: Gate 1 — identical citations and zero cross-tenant exposure, readiness fails
     on store outage; Gate 2 — charts and citations agree after routed reads, restore drill still
     passes on the primary, stale-read policy enforced; Gate 3 — data policy approved, candidate
     restore drill passes with verification. No flip without recorded evidence.

8. **Durable jobs — in-process boundary kept for v1 (D8, 2026-11-27).** No broker or worker service
   now; a broker is selected only after volume/SLO inputs. When that future decision is made, add
   settings (e.g. `JOB_BROKER_URL`, `JOB_WORKER_ENABLED`, dead-letter retention — all new) and a
   worker service; keep debouncing and atomic index updates in front.
   - Negative tests: worker restart requeues `running` jobs; duplicate idempotency key does not
     create duplicate work; dead-letter replay only by explicit authorized action; bounded backoff
     and attempt cap; jobs preserve D2/D3 scope and provenance; no payload, personal data, or raw
     exception text in logs.

## 5. No decision required — already shipped and safe

- Configuration validation and placeholder-only `.env.example`; no credentials in source or logs.
- Local FAISS atomic directory swap, process-wide rebuild lock, debounced incremental updates,
  and `RAG_INDEX_RECOVERY_MODE` fail/rebuild choice.
- Fail-closed scaffolds: `JWKSVerifier` rejects every token; deny-by-default authorization layer;
  tenancy helpers with `ScopeResult.complete` and cross-tenant denial; classification of unknown
  fields as sensitive/non-exportable; job queue dead-letter and bounded payload rules.
- Read-only observability (`/metrics`, `/observability/status`, `X-Request-ID`/`X-Trace-ID`, JSON
  logs with heuristic redaction), docs, and hermetic eval harnesses (eval results informational only).
- Golden analytics fixtures, shared metric layer and metric dictionary; provenance and citations on
  charts and RAG documents; deterministic refusal/clarification gate; bounded per-session chat.
- Restricted CORS, request-size limits, timeouts, unified `ErrorResponse`, liveness/readiness split,
  Alembic migrations with rollback, Docker Compose profiles, and CI (lint/types/tests/dependency and
  secret scanning).
- Ollama-only provider configuration surface; no provider integration, egress, or bill exists today.
- U0–U2 verification and hardening: single-source gated retrieval/citations, owner-scoped sessions,
  cumulative histograms, URL-safe DB URLs, applied export allowlist, fail-closed guards, verified-
  subject abuse keys, streamed body limit, 429 quota contract, denial audit, startup secret
  validation, CI integrity, a clean `pip-audit`, the opt-in nightly eval gate and staged (unrun)
  drill scripts. No drill has passed and no quality score has been measured.

None of the above authorizes a production flag flip: every flip in section 4 still depends on its
recorded decision, implementation prerequisites and negative tests.
