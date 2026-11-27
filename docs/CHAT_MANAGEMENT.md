# Chat management: conversations, ownership, bounds and persistence

This document describes the Phase 3 conversation-management layer built on top
of the bounded, isolated chat sessions from Phase 2. It covers title semantics,
the provisional ownership key, expiry/bounds, the opt-in JSON persistence, and
the API routes. The implementation lives in `backend/sessions.py`, with public
request/response models in `backend/schemas.py`.

## 1. Conversations and titles

A conversation is the same object as a chat session: an opaque id (a uuid4 hex
string when the caller omits one) plus a bounded message list, an owner, a
title, and `created_at` / `updated_at` timestamps.

- A new conversation starts with the title **"New conversation"**.
- The **first user message** replaces it with a single-line, whitespace-collapsed
  truncation of that message, capped at **80 characters** (`SESSION_TITLE_MAX_LENGTH`).
  Later messages never overwrite a title once it has been set from a message.
- An explicit **rename** trims the supplied title, rejects blank or overlong
  values, and pins it: automatic title generation stops for that conversation.
- `message_count` in the metadata is the number of **retained** messages, so it
  never exceeds the configured history bound.

Titles are display metadata only. They are not used for retrieval, filtering,
or authorization, and they never appear in analytics calculations.

## 2. Ownership (provisional, not authentication)

Ownership is keyed by the optional `X-User-ID` request header, normalized by
trimming whitespace and defaulting to `anonymous` (maximum 128 characters).
This is the same placeholder used for saved views, abuse controls and audit
events while authorization enforcement is deferred until verified identity
(D1): **the header is client-supplied and can be spoofed**. It is not a security
boundary.

- `GET /conversations` lists **only** the caller's own conversations, newest
  activity first. Other callers' conversations are never listed, even by id.
- `PATCH` and `DELETE` on a specific conversation require ownership. A missing
  id returns a unified **404** (`Conversation not found`); an id owned by
  somebody else returns a unified **403** (`Only the owner can modify this
  conversation`), so existence is never disclosed through a successful write.
- `DELETE /conversations` clears only the caller's conversations.
- `POST /ask` in `backend/rag.py` does not pass an owner, so sessions created by
  asking a question are owned by `anonymous`. The frontend's Conversations
  section defaults to `anonymous` for the same reason. Selecting a different
  `X-User-ID` scopes the management UI to that key; until real authentication
  lands, conversations created by `/ask` will not appear under a different key.

When verified identity is introduced, replace `owner_from_header()` with
validated claims and keep the store's deny-by-default ownership checks intact.

## 3. Bounds, TTL and cleanup

The existing Phase 2 guarantees are unchanged:

- History is bounded by `SESSION_MAX_MESSAGES` (default `40`, range `1`–`1000`).
  The oldest messages are dropped first, avoiding a leading assistant reply
  without its question. Metadata counts only retained messages.
- A session expires after `SESSION_TTL_MINUTES` (default `60`, range `1`–`10080`)
  of inactivity. Asking a question refreshes the timer; an expired id is deleted
  rather than reused, so old history cannot leak into a new conversation.
- Expiry also happens lazily: `get_history`, `list_sessions`, `rename` and
  `delete` all check the TTL while holding the store lock. `POST /sessions/cleanup`
  removes all expired sessions explicitly; `clear_expired()` is mirrored there
  and now removes expired snapshots from persistence as well.

Every store method, including listing, renaming and persistence writes, runs
under the store's reentrant lock. Snapshots are returned as copies, so callers
cannot mutate stored state.

## 4. Opt-in persistence

Persistence is **disabled by default**. Sessions live in memory and disappear
on restart unless the operator explicitly sets:

```bash
CHAT_SESSION_PERSISTENCE_PATH=/var/lib/hotel-rag/chat_sessions.json
```

`backend/config.py` is deliberately not involved: `backend/sessions.py` reads
this single environment variable directly. A blank or unset value means no
persistence. A caller constructing `SessionStore` may instead pass a
`persistence` object implementing the `SessionPersistence` protocol; the
JSON-file implementation is `JsonFileSessionPersistence(path)`, whose path is
a plain constructor argument supplied by the caller (used by tests with
`tmp_path`). Explicitly passing `None` falls back to the environment variable.

Format (versioned so future changes can be detected):

```json
{
  "version": 1,
  "sessions": [
    {
      "id": "<opaque id>",
      "owner": "anonymous",
      "title": "New conversation",
      "title_auto": true,
      "created_at": "2026-11-26T10:00:00+00:00",
      "updated_at": "2026-11-26T10:01:00+00:00",
      "last_active": "2026-11-26T10:01:00+00:00",
      "messages": [{"role": "user", "content": "What was July revenue?"}]
    }
  ]
}
```

Behavior and limits:

- Writes go to a temporary file in the same directory and are installed with
  `os.replace`, so a reader never sees a half-written snapshot.
- A missing file starts empty. A corrupt, unreadable or unsupported file is
  **logged and ignored** — the service starts with empty history rather than
  failing. A failed write is logged and never breaks a chat request.
- Sessions already past their TTL are dropped while loading.
- The file contains **only chat text and the metadata above** (id, owner key,
  title, timestamps). No credentials, environment values, request headers,
  database rows or other secrets/PII are stored beyond what users type into
  chat. Treat the file as sensitive chat content: put it on a protected local
  path, restrict file permissions, and include it in retention/deletion
  procedures. It is plain JSON, not encrypted.

## 5. Endpoints

Base path is `API_PREFIX` (`/api/v1` by default). The management router lives
in `backend/sessions.py` and uses **`/conversations`** paths: the chat router in
`backend/rag.py` already owns `DELETE /sessions/{session_id}` and
`POST /sessions/cleanup`, so reusing `/sessions` would create duplicate route
names. Register the router in `backend/main.py` alongside the other routers:

```python
from sessions import router as sessions_router

...
app.include_router(sessions_router, prefix=settings.api_prefix)
```

After registration:

| Method | Endpoint | Response | Description |
|---|---|---|---|
| `POST` | `/api/v1/conversations` | `SessionMetaResponse` | Create an empty owned conversation; its id is the new `session_id` for `/ask`. |
| `GET` | `/api/v1/conversations` | `SessionListResponse` | List the caller's conversations (newest first). |
| `PATCH` | `/api/v1/conversations/{session_id}` | `SessionMetaResponse` | Rename an owned conversation from `{"title": "..."}`. |
| `DELETE` | `/api/v1/conversations/{session_id}` | `SessionActionResponse` | Delete one owned conversation: `{"deleted": true}`. |
| `DELETE` | `/api/v1/conversations` | `SessionActionResponse` | Delete all of the caller's conversations: `{"removed": <count>}`. |

`POST` is an addition to the four core routes because the "New conversation"
action needs a server-side, owner-scoped id; without it an `X-User-ID` other
than `anonymous` could not create a conversation that its own list would show.

Legacy chat endpoints remain available and unchanged:

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/v1/ask` | Ask a question, optionally with `session_id`. Creates an `anonymous`-owned session. |
| `DELETE` | `/api/v1/sessions/{session_id}` | Delete one session without an ownership check (kept for compatibility). |
| `POST` | `/api/v1/sessions/cleanup` | Remove all expired sessions and report `{"removed": <count>}`. |

All errors use the unified `{"detail", "code", "request_id"}` body installed by
`backend/main.py`: validation failures are `422`, unknown conversations `404`,
and foreign conversations `403`. Details are fixed, non-sensitive strings; no
exception text, stack trace, path or configuration value is returned.

## 6. Frontend behavior

The Streamlit sidebar has a **Conversations** section with its own provisional
user id, **New conversation**, **Refresh conversations**, **Delete all
conversations**, and per-conversation **Use**, **Rename** and **Delete**
actions. All calls reuse the configured API endpoint, `(connect, read)`
timeouts, `api_error_message()` helper, and `X-User-ID` header. The existing
citation displays, bounded server-side history and safe answer statuses are
unchanged. "Use" switches the active `session_id` locally; earlier messages are
still supplied to the model as history, but are not redrawn in the local list.

Regression coverage is in `tests/test_chat_management.py` and
`tests/test_session_isolation.py`; no custom pytest markers are used.
