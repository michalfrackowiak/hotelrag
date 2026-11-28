# Data protection: classification, minimization and secrets

> **Status:** Policy APPROVED 2026-11-27 under D7 (recommended Option A accepted):
> classification/redaction/export allowlists plus a managed secret store, TLS at
> the edge/ingress for clients and Postgres `sslmode=verify-full` with a trusted
> CA, and encrypted backups. Implementation is still pending — no secret-manager
> integration, TLS configuration, backup encryption, deletion job, legal-hold
> workflow, ingestion timestamp column, or named key/owner assignments yet. See
> `docs/RETENTION.md` for the approved retention values and remaining checklist.
>
> **Roadmap reference:** Phase 4 P0 "Data protection" (v1.0). ADR-0002's matrix
> is approved (enforcement deferred until D1) and ADR-0003's single-tenant scope
> is decided (multi-tenancy out of scope), so the controls below describe the
> target state, not a completed isolation guarantee.

`backend/data_protection.py` is the single machine-readable source of truth for
field classification, export allowlists and redaction strategies. It is
standard-library only: importing it needs no database, HTTP stack or secret
manager. `tests/test_data_protection.py` checks that the registry covers every
real column in `backend/models.py` and that no sensitive/PII field is
exportable.

## Data classification

Classification values: **public** (safe operational metadata), **internal**
(business data for authorized users), **sensitive** (commercially sensitive or
quasi-identifying; never exported at row level). `PII` marks direct or
pseudonymous personal data; `redaction` is the strategy applied by
`redact_record()` (`keep`, `drop`, `round`, `hash`, `replace`).

### Booking columns (`hotel_bookings`, real `models.py` columns)

| Column | Classification | PII | Exportable | Retention category | Redaction | Rationale |
|---|---|---:|---:|---|---|---|
| `id` | internal | no | no | `analytics_raw` | `drop` | Surrogate key enables cross-dataset linkage. |
| `hotel` | internal | no | yes | `analytics_raw` | `keep` | Approved grouping dimension. |
| `is_canceled` | internal | no | yes | `analytics_raw` | `keep` | Binary analytical flag. |
| `lead_time` | internal | no | yes | `analytics_raw` | `keep` | Analytical measure. |
| `arrival_date_year` | internal | no | yes | `analytics_raw` | `keep` | Period dimension. |
| `arrival_date_month` | internal | no | yes | `analytics_raw` | `keep` | Period dimension. |
| `arrival_date_day_of_month` | sensitive | no | no | `analytics_raw` | `drop` | Fine-grained arrival date is a quasi-identifier; not used for periods. |
| `adr` | sensitive | no | no | `analytics_raw` | `round` | Commercially sensitive rate; export `metric:adr` only. |
| `stays_in_week_nights` | internal | no | yes | `analytics_raw` | `keep` | Analytical measure. |
| `stays_in_weekend_nights` | internal | no | yes | `analytics_raw` | `keep` | Analytical measure. |
| `country` | internal | no | yes | `analytics_raw` | `keep` | Quasi-identifier: export as grouped counts, never joined to fine dates. |
| `revenue` | sensitive | no | no | `analytics_raw` | `round` | Commercially sensitive amount; export `metric:revenue` only. |
| `market_segment` | internal | no | yes | `analytics_raw` | `keep` | Approved grouping dimension. |
| `dataset_version` | internal | no | yes | `analytics_raw` | `keep` | Provenance label. |

### Semantic classes (namespaced; **not** stored columns)

Prefixes prevent collisions with real columns: `metric:` for computed outputs,
`feedback:` / `audit:` for operational fields, and `candidate:` for fields that
are explicitly **not in the schema** and must not be added without a new policy
decision.

| Field | Classification | PII | Exportable | Retention category | Redaction |
|---|---|---:|---:|---|---|
| `metric:revenue` | internal | no | yes | `derived_indexes` | `keep` |
| `metric:adr` | internal | no | yes | `derived_indexes` | `keep` |
| `feedback:session_id` | sensitive | yes | no | `feedback` | `hash` |
| `feedback:session_id_hash` | internal | no | no | `feedback` | `drop` |
| `feedback:audit_hash` | internal | no | no | `feedback` | `drop` |
| `feedback:comment` | sensitive | yes | no | `feedback` | `replace` |
| `feedback:rating` | internal | no | yes | `feedback` | `keep` |
| `feedback:eval_case_id` | internal | no | yes | `feedback` | `keep` |
| `feedback:app_version` | internal | no | yes | `feedback` | `keep` |
| `feedback:dataset_version` | internal | no | yes | `feedback` | `keep` |
| `audit:caller` | sensitive | yes | no | `audit` | `hash` |
| `audit:target_id` | internal | no | no | `audit` | `keep` |
| `audit:request_id` | internal | no | no | `audit` | `keep` |
| `audit:action` | public | no | yes | `audit` | `keep` |
| `audit:outcome` | public | no | yes | `audit` | `keep` |
| `candidate:guest_name`, `candidate:guest_email`, `candidate:guest_phone`, `candidate:guest_id` | sensitive | yes | no | `analytics_raw` | `drop` |

`classify("anything_unknown")` fails closed: sensitive, PII, non-exportable,
dropped. A newly added column is therefore safe until someone reviews it and
adds an explicit registry entry.

## Data minimization rules

1. Keep no direct guest identity in `hotel_bookings`. No name, email, phone,
   address, loyalty id or payment data is present; `candidate:` entries document
   that adding any of them requires a policy change and owner sign-off.
2. Do not store raw session ids in feedback. `backend/feedback.py` stores only a
   salted digest of the session id and of the provisional `X-User-ID` header.
3. Apply the existing PII redactor (`feedback.redact_comment`) to free-text
   comments before they are stored; the registry marks the result non-exportable.
4. Do not log request payloads, comments, exception text or raw identifiers.
   `backend/abuse.py` accepts only allowlisted action names and validated target
   identifiers and emits salted caller hashes, never the header value.
5. Drop fine-grained dates and surrogate keys from ad-hoc/row-level exports; use
   month-level periods for analysis.
6. Keep only aggregate revenue/ADR in exported analytics artifacts. The
   `metric:revenue` / `metric:adr` semantic classes are the exportable forms.
7. No personal data in tests, fixtures, evaluation sets or commits. The golden
   CSV uses synthetic hotels/countries only.
8. Never cache or export one user's authorization decision for another; ADR-0003
   decided single-tenant scope for v1, and this rule still holds if multi-tenancy
   is later approved.

## PII handling

- The current booking schema contains **no direct PII**. The personal-data risk
  comes from operational fields: session ids, provisional user headers and
  free-text comments.
- `feedback:session_id` is pseudonymous and is treated as PII; only its salted
  digest is retained for review. `feedback:session_id_hash` and
  `feedback:audit_hash` are correlation keys, not identities, and are never
  exported.
- Feedback supports explicit `redact` (withdraw comment, keep linkage) and hard
  `delete` (remove the record) operations. The `X-User-ID` gate is a privacy
  safeguard, **not authentication** (ADR-0002 matrix approved; enforcement
   deferred until D1).
- Salted hashes in `abuse.py` and `feedback.py` use per-process salts. They are
  correlation-only and are not stable across restarts; a stable deployment salt
  must be injected from a secret manager before cross-restart correlation is
  relied upon.
- `redact_record()` never mutates its input and never logs a value. `hash` uses
  a per-process salt; `replace` yields `[redacted]`; `round` uses a coarse 10-unit
  step. These are minimization helpers, not an anonymization guarantee.

## Field-level export restrictions

- `exportable_columns()` returns the sorted allowlist of **model columns** that
  may appear in field-level row exports. It excludes `id`,
  `arrival_date_day_of_month`, `adr` and `revenue`, and excludes every PII or
  sensitive field by construction. Tests assert both properties, and
  `export_columns()` is now called by the production row-level export and chat-source paths
  (U0.4).
- Aggregate metric outputs (`metric:revenue`, `metric:adr`) are exported through
  metric/analytics endpoints with provenance, filters and source version — not
  as raw booking columns.
- Any ad-hoc record crossing a trust boundary (download, external review,
  third-party provider) must be passed through `redact_record()` first; unknown
  keys are dropped automatically. Row-level exports and chat-source inspection now do this in
  `backend/export.py` and `backend/chat_sources.py`.
- Exports must stay consistent with ADR-0003's single-tenant scope (multi-tenancy
  out of scope for v1). Until authorization enforcement and tenant scoping are
  implemented (ADR-0002 matrix approved but enforcement deferred until D1), do
  not expose row-level exports outside local development.

## Transport and backup encryption requirements

**Required in production (infrastructure decision; not implemented in this
repository):**

- **Postgres TLS:** require encrypted client connections with certificate
  verification (for example `sslmode=verify-full` plus a trusted CA bundle).
  `backend/config.py` currently builds a plaintext `postgresql://...` URL and
  has no TLS settings, and `docker-compose.yml` uses an internal plaintext
  network. Add validated settings and server-side `pg_hba.conf` enforcement;
  never put the CA or key in the repository.
- **Client/frontend TLS:** terminate HTTPS at the edge or ingress; redirect HTTP
  to HTTPS; keep HSTS and secure cookie settings as deployment decisions.
- **Internal traffic:** enable TLS (or an approved service mesh) for
  backend-to-model-provider and backend-to-frontend calls outside a trusted
  local network. Ollama is local today; a managed provider would require
  provider governance and redaction review.
- **Backup artifacts:** encrypt every `pg_dump`/volume copy at rest before it
  leaves the host (for example `age`/GPG or provider-side encryption with
  managed keys), store off-host with least-privilege access, record key IDs,
  rotate keys, and keep secrets out of dumps, logs and tickets. See
  `docs/resilience/backup-and-restore.md`; it already requires encrypted
  off-host copies but supplies no encryption command because no key manager is
  chosen yet.
- **Restore drills:** decrypt only in a disposable drill project, never into
  the live database; redact secrets from transcripts.

None of the TLS or encryption-at-rest controls above is implemented by this
module. They require infrastructure choices and a named owner.

## Managed-secrets hand-off

`secret_policy()` inspects values already present in the environment (normally
injected by a secret manager), returns setting **names only**, never logs or
stores values, and does not read `.env` or `config.py` defaults. A missing value
is reported as missing; a value containing documented placeholder markers
(`changeme`, `your_`, `example`, `dummy`, `<...>` and similar) is reported as a
placeholder. `DATABASE_PASSWORD` is required; `FEEDBACK_SESSION_SALT` is
recommended for stable correlation hashes but may be left empty.

`config.py` now calls `secret_policy()` during settings validation at startup:
an empty or placeholder `DATABASE_PASSWORD` (including
`your_database_password`) fails fast with an error that names only the setting.
The conservative rule is deliberately limited to the required database secret;
it does not require the optional salt, and no flag changes its default.

| Value | Source required | Notes |
|---|---|---|
| `DATABASE_PASSWORD` | Managed secret store, injected at runtime | Startup validation rejects placeholders via `secret_policy()`; `.env.example` holds `your_database_password`, which must never be deployed. |
| `FEEDBACK_SESSION_SALT` | Managed secret store (recommended) | Without it, `feedback.py` generates a per-process salt. |
| Backup-encryption key / passphrase | Managed secret store (if external encryption is chosen) | Not a setting today; required by the backup encryption decision above. |
| Future provider API keys | Managed secret store (only if a managed LLM provider is approved) | None exist while ADR-0006 allows only local Ollama. |

**Implementation inputs (policy approved under D7):** choose the secret manager
and injection mechanism (Compose secrets, Kubernetes secrets, Vault, cloud
secret manager), define rotation cadence and break-glass access, decide whether
a stable feedback salt is needed, and name the owners. This module does not
integrate with any secret manager; none of this is implemented yet.

## Explicitly NOT implemented in code

- TLS configuration for Postgres, HTTP clients or internal service traffic.
- Encryption at rest for the database volume or backup artifacts.
- Secret-manager client, rotation, auditing of secret access or injection.
- Automated retention/deletion jobs and legal-hold enforcement (see
  `docs/RETENTION.md`).
- Authorization enforcement/RBAC (ADR-0002 matrix approved, enforcement deferred
  until D1) and tenant scoping of exports/caches/indexes (ADR-0003 single-tenant
  decided, multi-tenancy out of scope). Neither is enforced today.
- Row-level egress call sites are wired: `export.py` and `chat_sources.py` intersect columns with
  the approved allowlist and apply `redact_record()` (U0.4). Still unwired by decision are
  TLS/encryption at rest, secret-manager integration, automated retention/deletion, and enforcement
  of the authorization/tenant matrix (D1–D3/D7).
