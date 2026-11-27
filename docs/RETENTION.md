# Retention and deletion policies

> **Status:** APPROVED 2026-11-27 under D7 (recommended Option A accepted). The
> retention values below are approved as POLICY. Deletion mechanics are
> documented manual procedures, not an implemented deletion job; no legal-hold
> workflow or active hold exists, and the ingestion timestamp column has not yet
> been added. Named owners for holds, keys and approvers are still needed at
> implementation time.
>
> **Roadmap reference:** Phase 4 P0 "Data protection"; v1.0 exit criteria on
> recovery and operational runbooks.

## Approved retention table

| Category | Approved retention | Deletion method | Legal hold flag | Scope / notes |
|---|---:|---|---:|---|
| `analytics_raw` | 1095 days (3 years) | `hard_delete_rows` | yes | Raw `hotel_bookings` rows, counted from ingestion timestamp. Derived metrics are rebuilt from these rows. |
| `feedback` | 180 days | `hard_delete_records` | yes | Review record including comment and linkage metadata; comment redaction is a separate immediate action. |
| `audit` | 365 days | `hard_delete_records` | yes | Structured audit lines from `abuse.py`; they contain only allowlisted actions, salted hashes and validated ids. |
| `sessions` | 30 days | `expire_then_hard_delete` | no | Upper bound for any persisted session metadata. In-memory sessions expire earlier (`SESSION_TTL_MINUTES`, max 7 days) or on explicit delete. |
| `derived_indexes` | none (rebuild-only) | `rebuild_only` | no | FAISS index and cached aggregates are artifacts, not a source of truth. Discard and rebuild from authoritative data. |

`retention_policy(category)` returns these declarations. `retention_days=None`
means deletion is event-driven rather than time-driven. The `legal_hold` flag
means a hold **may** suspend deletion for that category; it does not activate a
hold, and no hold workflow exists in code.

## Deletion mechanics per category

These are **documented manual procedures**, not scheduled jobs. No automated
deletion runs in this repository today.

### `analytics_raw` — expired booking rows

1. Identify rows whose ingestion timestamp is older than the approved cutoff.
   Add an explicit ingestion column via an Alembic migration before relying on
   this; the current schema has no retention timestamp.
2. Snapshot the selection (`SELECT COUNT(*)` and a checksum of the ids) for the
   deletion log; verify a backup exists and is restorable
   (`docs/resilience/backup-and-restore.md`).
3. Confirm no active legal hold covers the category.
4. Delete in bounded batches inside a transaction, with writers stopped, then
   run `VACUUM (ANALYZE)` out of hours.
5. Rebuild derived indexes/caches from the remaining data; record rows deleted,
   timestamp and named approver. Never delete from a drill/production mismatch.

### `feedback` — expired review records

1. List records older than the approved cutoff using the in-memory store's
   review view (`feedback_store.list_review()`); it already exposes only
   privacy-safe snapshots.
2. Prefer `feedback_store.redact()` when only the comment must be withdrawn;
   use `feedback_store.delete()` for a hard delete of the whole record. Both are
   owner-gated by the provisional `X-User-ID` audit key, which is **not
   authentication** (ADR-0002 matrix approved; enforcement deferred until D1).
3. Record the deletion in the administrative audit log via `abuse.audit_action`
   (`delete` / `update`) without logging comment text.
4. If feedback is later persisted to a database, apply the same cutoff there and
   delete by primary key in batches.

### `audit` — expired audit lines

1. Identify log files/records older than the approved cutoff, for example by
   UTC `timestamp` in the structured JSON lines emitted by `abuse.py`.
2. Confirm no active legal hold: audit records are the usual target of an
   incident investigation and must be retained when a hold is in force.
3. Rotate the current file first, then hard-delete only the rotated, expired
   artifacts; never rewrite a live log stream.
4. Record file names, time ranges, counts and the named approver in the
   deletion log. Do not copy raw lines into tickets.

### `sessions` — expired conversations

1. In-memory sessions are already bounded (`SESSION_MAX_MESSAGES`) and expire
   on activity (`SESSION_TTL_MINUTES`); `cleanup_sessions` removes expired ones
   and explicit `DELETE /conversations/{id}` removes a single conversation.
2. If session metadata is persisted later, hard-delete rows beyond the approved
   cutoff and verify no cache/index entry still references the id.
3. Do not apply legal hold to routine chat transcripts; a specific investigation
   hold must be recorded separately and outrank this rule.

### `derived_indexes` — rebuild-only artifacts

1. Delete the FAISS index directory (`FAISS_INDEX_DIR`, default `faiss_index`)
   and any cached aggregates; they are derived from `hotel_bookings`.
2. Rebuild via the normal insight/index update path from restored data. Never
   restore an old index in place of data (see the backup runbook).
3. No retention clock applies: a rebuild may be triggered by corruption,
   migration, tenant change (ADR-0003) or data expiry.

## Legal-hold caveat

- The `legal_hold` flag in `RetentionPolicy` is a **capability marker only**. No
  hold is active by default and no code enforces or records one.
- A valid, documented hold **suspends** deletion for the named category and
  data range, overriding the retention cutoff, TTL cleanup and FIFO eviction.
- Only a named authorized approver may place or release a hold; the request,
  scope, start/end dates and release must be recorded in the deletion log.
- When a hold is released, normal deletion resumes from the original schedule;
  do not silently restart the clock.
- Named legal and privacy owners must still confirm which categories are
  hold-eligible, who may place/release a hold, and where hold records are kept
  (implementation input; the capability markers above are approved policy).

## Review checklist and recorded decision

The retention values were approved as POLICY by the repository owner on
2026-11-27 under D7 (recommended actions accepted). Checked items are decided;
unchecked items are implementation inputs with named owners still to be assigned
and do not reopen the policy decision.

- [x] `analytics_raw = 1095 days` approved as POLICY (named data owner to be
      assigned at implementation time).
- [x] `feedback = 180 days` and the immediate comment redaction path approved as
      POLICY (named privacy/DPO owner to be assigned).
- [x] `audit = 365 days` and the log-rotation deletion procedure approved as
      POLICY (named security/ops owner to be assigned).
- [x] `sessions = 30 days` and the relationship to `SESSION_TTL_MINUTES`
      approved as POLICY (named product owner to be assigned).
- [x] `derived_indexes` is rebuild-only as POLICY; a restore drill must rebuild
      the index rather than copy it (named ops owner to be assigned).
- [ ] Named legal owner confirms which categories may be placed under legal
      hold, who may place/release a hold, and where hold records are kept.
- [ ] Named ops owner adds an ingestion timestamp column (migration) and
      schedules a deletion job with monitoring, retries and an auditable
      deletion log (none exists today).
- [ ] Named ops owner aligns backup retention (currently "at least 30 days of
      off-host encrypted copies" in `docs/resilience/backup-and-restore.md`)
      with the approved data retention and legal-hold rules.
- [ ] Named security owner implements and verifies encryption of backup
      artifacts and Postgres TLS; see `docs/DATA_PROTECTION.md` (not implemented
      in code).
- [x] Tenant-isolation decision (ADR-0003 single-tenant) and authorization model
      (ADR-0002 matrix approved) are recorded; retention/deletion must be scoped
      consistently across tenants once enforcement exists.

**Recorded decision:** repository owner (recommended actions accepted 2026-11-27)
— D7 Option A accepted; the retention values above are approved as POLICY.
Implementation of the unchecked items is pending.
