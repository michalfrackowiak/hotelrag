# User feedback: capture, review, and privacy

`backend/feedback.py` implements Phase 3's "Feedback" item: helpful/not-helpful
ratings, correction comments, evaluation-set linkage, and a privacy-aware review
list. It is a self-contained FastAPI router with its own Pydantic models and its
own in-memory store; it does not depend on `schemas.py`, a database, or Ollama.

## 1. Submission payload

`POST /api/v1/feedback` accepts:

| Field | Type | Required | Notes |
|---|---|---|---|
| `session_id` | string | yes | 1–128 chars, trimmed; only a salted hash is retained. |
| `rating` | `"helpful"` / `"not_helpful"` / null | no | An unrated comment-only submission is allowed. |
| `comment` | string / null | no | Max 1000 chars, trimmed; blank becomes null; PII-redacted before storage. |
| `eval_case_id` | string / null | no | Must match a case id in `evals/v1/eval_set.jsonl` when that file is available. |
| `app_version` | string / null | no | App/model configuration tag that produced the answer (max 64 chars). |
| `dataset_version` | string / null | no | Source dataset version behind the answer (max 64 chars). |

Example:

```json
{
  "session_id": "chat-abc123",
  "rating": "not_helpful",
  "comment": "The total revenue figure did not match the cited period.",
  "eval_case_id": "v1-001",
  "app_version": "0.1.0",
  "dataset_version": "v1"
}
```

Invalid ratings or over-long fields produce the application's unified `422`
validation error. An `eval_case_id` that is not in the evaluation set produces a
fixed `400` (`Invalid evaluation case id`). Neither error echoes the input.

The response is a `FeedbackRecord`: `id`, `created_at`, `session_id_hash`,
`rating`, `comment`, `eval_case_id`, `app_version`, `dataset_version`. It never
contains the raw `session_id`.

## 2. Privacy rules

- **Session ids are hashed.** The store keeps `SHA-256(salt + NUL + session_id)`
  in `session_id_hash`; the raw id is never held in memory or returned by an
  endpoint. The salt comes from `FEEDBACK_SESSION_SALT` when set, otherwise from
  a random per-process secret. Do not commit a real salt; configure it as a
  local/deployment secret if hashes must be comparable across restarts.
- **Comments are redacted on write.** Simple email addresses become
  `[redacted-email]` and phone-like digit runs (9–15 digits) become
  `[redacted-phone]`. Ordinary analytics numbers such as `240.00 EUR` or
  `2015-02-01` are left alone. Redaction happens before the record is stored,
  so both the API response and the review list are safe.
- **Provisional audit identity.** The optional `X-User-ID` header is accepted
  on submit, review, redact and delete. It defaults to `anonymous`, is hashed
  with the same salt, is kept internally for correlation, and is never returned
  or used as real authentication. It is client-supplied and spoofable.
- **Deletion is privacy-first.** `DELETE /api/v1/feedback/{id}` hard-deletes a
  record only for the same audit key that submitted it; any other key gets the
  same fixed `404` as an unknown id, so existence is not disclosed.
  `PATCH /api/v1/feedback/{id}/redact` clears the comment while keeping the
  rating and linkage metadata for trend analysis.
- **No exception leakage.** Store failures surface only as the application's
  generic `500` handler; error details are fixed strings with no input echo.

## 3. Evaluation linkage and traceability

`eval_case_id` is checked by exact match against the `id` values parsed from
`evals/v1/eval_set.jsonl` (currently `v1-001` … `v1-110`). If that file is
missing or unreadable, linkage validation is skipped so a local deployment
without `evals/` still accepts feedback. Together with `app_version` and
`dataset_version`, a reviewer can trace a rating back to the build, the source
version, and the exact evaluation question. A dedicated model-configuration
field is deferred; until it lands, encode the pinned model/provider in
`app_version` (see [ADR-0006](adr/0006-model-provider-abstraction.md)).

## 4. Retention and lifecycle

Records live only in a process-local, thread-safe `FeedbackStore`. The store is
bounded to `MAX_RECORDS` (1000) entries with **FIFO eviction**: when full, the
oldest inserted record is dropped. There is no database table, disk write, or
cross-restart persistence; restarting the backend discards all feedback. This
is deliberate minimization — no unnecessary personal data is retained. Export
to durable, access-controlled storage is a later Phase 4 concern and must be
covered by the signed-off data-protection policy.

## 5. Endpoints

| Method | Path | Response | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/feedback` | `FeedbackRecord` | Submit rating/comment with linkage. |
| `GET` | `/api/v1/feedback/summary` | `FeedbackSummary` | Counts: total, helpful, not_helpful, unrated, with_comment, linked_to_eval. |
| `GET` | `/api/v1/feedback` | `ReviewResponse` | Newest-first privacy-safe review list; optional `limit` (1–1000). |
| `PATCH` | `/api/v1/feedback/{id}/redact` | `FeedbackRecord` | Withdraw a comment (same audit key required). |
| `DELETE` | `/api/v1/feedback/{id}` | `{"deleted": true}` | Hard-delete (same audit key required). |

Router registration in `backend/main.py` (prefix from `settings.api_prefix`):

```python
from feedback import router as feedback_router

...
app.include_router(feedback_router, prefix=settings.api_prefix)
```

The CORS configuration already allows `X-User-ID`, so the frontend can send the
optional audit header without further changes.

## 6. Human review requires auth sign-off

The review, redact and delete endpoints are **provisional** for local/team use.
Today anyone who can reach the API can read the privacy-safe review list, and
deletion is gated only by the spoofable `X-User-ID` correlation key. Before
production, human review of feedback must be placed behind verified identity
and the signed-off viewer/analyst/admin matrix in
[ADR-0002](adr/0002-authorization-and-roles.md) — the matrix is **approved
(2026-11-26)**, with enforcement opt-in and off by default until verified
identity exists (D1). Do not treat the header as authentication or as a
substitute for the deferred authorization enforcement; the review list must
become an admin/analyst-only, deny-by-default operation when identity is
available and enforcement is enabled.
