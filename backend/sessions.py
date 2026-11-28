"""Thread-safe, in-memory per-chat-session history with conversation management.

A session is identified by an opaque id supplied by the client or generated
here with ``uuid4().hex``. Sessions never share messages: each one can only see
its own history. Histories are bounded and expire after a period of inactivity;
expired sessions are deleted instead of being reused, so stale conversations
cannot leak into a new one.

Conversations add display metadata (a title plus timestamps and a message
count) and a provisional owner key from ``X-User-ID``, defaulting to
``"anonymous"``. Reads list only the caller's conversations and mutations
require ownership. This is *not authentication*: see docs/CHAT_MANAGEMENT.md.

Persistence is strictly opt-in via ``CHAT_SESSION_PERSISTENCE_PATH`` (or an
explicit store parameter) and stores only chat text and the metadata above.
"""

import json
import logging
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import identity
from fastapi import APIRouter, Header, HTTPException

from config import settings
from schemas import (
    SESSION_TITLE_MAX_LENGTH,
    ErrorResponse,
    SessionActionResponse,
    SessionListResponse,
    SessionMetaResponse,
    SessionRenameRequest,
)

logger = logging.getLogger(__name__)

DEFAULT_OWNER = "anonymous"
DEFAULT_TITLE = "New conversation"
MAX_OWNER_LENGTH = 128
PERSISTENCE_ENV_VAR = "CHAT_SESSION_PERSISTENCE_PATH"
_PERSISTENCE_VERSION = 1

_NOT_FOUND_DETAIL = "Conversation not found"
_FORBIDDEN_DETAIL = "Only the owner can modify this conversation"
_INVALID_TITLE_DETAIL = "Invalid conversation title"

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
}


def _utcnow() -> datetime:
    """Return the current UTC time; kept separate so tests can control expiry."""
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    """Interpret a naive timestamp as UTC so naive and aware values compare safely."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_time(value: object) -> datetime:
    """Parse a stored ISO timestamp, falling back to 'now' when it is unusable."""
    if isinstance(value, str):
        try:
            return _as_utc(datetime.fromisoformat(value))
        except ValueError:
            pass
    return _utcnow()


def owner_from_header(user_id: str | None) -> str:
    """Normalize the provisional identity header, defaulting to ``anonymous``."""
    normalized = (user_id or "").strip()
    return normalized[:MAX_OWNER_LENGTH] or DEFAULT_OWNER


def _title_from_message(content: str) -> str:
    """Build a single-line title from the first user message, bounded in length."""
    text = " ".join((content or "").split())
    return text[:SESSION_TITLE_MAX_LENGTH] or DEFAULT_TITLE


@dataclass(frozen=True)
class SessionMeta:
    """Display metadata for one conversation (never the messages themselves)."""

    id: str
    title: str
    created_at: datetime
    updated_at: datetime
    message_count: int


@dataclass
class ChatSession:
    """One chat's bounded messages, owner, title and activity timestamps."""

    messages: list[dict[str, str]] = field(default_factory=list)
    last_active: datetime = field(default_factory=_utcnow)
    owner: str = DEFAULT_OWNER
    title: str = DEFAULT_TITLE
    # While True the title follows the first user message; a rename pins it.
    title_auto: bool = True
    created_at: datetime = field(default_factory=_utcnow)
    updated_at: datetime = field(default_factory=_utcnow)

    def meta(self, session_id: str) -> SessionMeta:
        """Return an immutable metadata snapshot of this session."""
        return SessionMeta(
            id=session_id,
            title=self.title,
            created_at=self.created_at,
            updated_at=self.updated_at,
            message_count=len(self.messages),
        )


class SessionNotFoundError(Exception):
    """The conversation does not exist for this caller."""


class SessionForbiddenError(Exception):
    """The conversation exists but belongs to another owner."""


class InvalidTitleError(Exception):
    """A requested title is blank or exceeds the shared length bound."""


class SessionPersistence(Protocol):
    """Storage contract for optional conversation snapshots.

    Implementations receive only chat text and metadata; they must never be
    given credentials, request headers or other environment values.
    """

    def load(self) -> dict[str, ChatSession]:
        """Return restored sessions keyed by id; problems are handled by callers."""

    def save(self, sessions: dict[str, ChatSession]) -> None:
        """Write a complete snapshot; implementations should replace atomically."""


class JsonFileSessionPersistence:
    """JSON-file snapshot store whose path is supplied by the caller.

    The path is a plain constructor argument (no dependency on app config).
    Writes go to a temporary file in the same directory and are installed with
    ``os.replace`` so readers never see a partially written snapshot.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, ChatSession]:
        """Load snapshots, logging and ignoring corrupt or unreadable files."""
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError) as exc:
            logger.warning(
                "Chat session persistence file could not be read; starting empty (%s).",
                type(exc).__name__,
            )
            return {}
        if not isinstance(payload, dict) or payload.get("version") != _PERSISTENCE_VERSION:
            logger.warning("Chat session persistence format is unsupported; starting empty.")
            return {}

        restored: dict[str, ChatSession] = {}
        raw_sessions = payload.get("sessions")
        if not isinstance(raw_sessions, list):
            return restored
        for raw in raw_sessions:
            if not isinstance(raw, dict):
                continue
            session_id = raw.get("id")
            if not isinstance(session_id, str) or not session_id.strip():
                continue
            raw_messages = raw.get("messages")
            messages = (
                [
                    {
                        "role": str(item.get("role", "")),
                        "content": str(item.get("content", "")),
                    }
                    for item in raw_messages
                    if isinstance(item, dict)
                ]
                if isinstance(raw_messages, list)
                else []
            )
            title = raw.get("title")
            restored[session_id.strip()] = ChatSession(
                messages=messages,
                last_active=_parse_time(raw.get("last_active")),
                owner=owner_from_header(raw.get("owner")),
                title=(
                    str(title)[:SESSION_TITLE_MAX_LENGTH]
                    if isinstance(title, str)
                    else DEFAULT_TITLE
                ),
                title_auto=bool(raw.get("title_auto", True)),
                created_at=_parse_time(raw.get("created_at")),
                updated_at=_parse_time(raw.get("updated_at")),
            )
        return restored

    def save(self, sessions: dict[str, ChatSession]) -> None:
        """Atomically replace the snapshot file with the given sessions."""
        payload = {
            "version": _PERSISTENCE_VERSION,
            "sessions": [
                {
                    "id": session_id,
                    "owner": session.owner,
                    "title": session.title,
                    "title_auto": session.title_auto,
                    "created_at": session.created_at.isoformat(),
                    "updated_at": session.updated_at.isoformat(),
                    "last_active": session.last_active.isoformat(),
                    "messages": [
                        {"role": message.get("role", ""), "content": message.get("content", "")}
                        for message in session.messages
                    ],
                }
                for session_id, session in sorted(sessions.items())
            ],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=".sessions-", suffix=".json", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise


class SessionStore:
    """Bounded, expiring collection of independent, owner-scoped chat sessions."""

    def __init__(
        self,
        max_messages: int | None = None,
        ttl_minutes: int | None = None,
        persistence: SessionPersistence | None = None,
    ) -> None:
        self.max_messages = settings.session_max_messages if max_messages is None else max_messages
        self.ttl_minutes = settings.session_ttl_minutes if ttl_minutes is None else ttl_minutes
        # RLock keeps every public method, including the persistence helpers,
        # serialized without risking self-deadlock on nested calls.
        self._lock = threading.RLock()
        self._persistence = persistence if persistence is not None else self._persistence_from_env()
        self._sessions = self._load_sessions() if self._persistence is not None else {}

    @staticmethod
    def _persistence_from_env() -> SessionPersistence | None:
        """Enable file persistence only when the opt-in env var has a path."""
        raw = os.getenv(PERSISTENCE_ENV_VAR, "").strip()
        if not raw:
            return None
        try:
            return JsonFileSessionPersistence(raw)
        except (OSError, TypeError, ValueError):
            logger.warning("Chat session persistence path is invalid; persistence disabled.")
            return None

    def _load_sessions(self) -> dict[str, ChatSession]:
        """Restore sessions while dropping entries already past their TTL."""
        try:
            loaded = self._persistence.load()  # type: ignore[union-attr]
        except Exception as exc:  # a broken backend must not prevent startup
            logger.warning("Chat session load failed; starting empty (%s).", type(exc).__name__)
            return {}
        if not isinstance(loaded, dict):
            logger.warning("Chat session load returned an invalid snapshot; starting empty.")
            return {}
        now = _utcnow()
        return {
            session_id: session
            for session_id, session in loaded.items()
            if isinstance(session_id, str)
            and isinstance(session, ChatSession)
            and not self._expired(session, now)
        }

    def _persist_locked(self) -> None:
        """Best-effort snapshot write. Caller must hold ``self._lock``."""
        if self._persistence is None:
            return
        try:
            self._persistence.save(self._sessions)  # type: ignore[union-attr]
        except Exception as exc:
            # Persistence is an optional convenience; never fail a chat request
            # because a snapshot could not be written.
            logger.warning("Chat session persistence save failed (%s).", type(exc).__name__)

    def _expired(self, session: ChatSession, now: datetime) -> bool:
        """Return True when the session has been idle longer than its TTL."""
        return (_as_utc(now) - _as_utc(session.last_active)) >= timedelta(minutes=self.ttl_minutes)

    def _get_or_create_locked(
        self,
        session_id: str | None,
        now: datetime,
        owner: str | None = None,
    ) -> tuple[str, ChatSession]:
        """Find or create a session. Caller must hold ``self._lock``."""
        normalized = (session_id or "").strip()
        if not normalized:
            normalized = uuid4().hex
        session = self._sessions.get(normalized)
        if session is not None and self._expired(session, now):
            del self._sessions[normalized]
            session = None
        # A caller that supplies an owner must never be able to adopt, read or
        # refresh somebody else's session by guessing its id. Treat a foreign
        # session as absent so callers can map this to a uniform 404.
        if session is not None and owner is not None and session.owner != owner_from_header(owner):
            raise SessionNotFoundError
        if session is None:
            # Use the caller's `now` for both timestamps: computing them from
            # separate clocks made updated_at slightly earlier than created_at
            # on the first message (a timing-dependent test failure).
            session = ChatSession(
                last_active=now,
                owner=owner_from_header(owner),
                created_at=now,
                updated_at=now,
            )
            self._sessions[normalized] = session
        else:
            session.last_active = now
        return normalized, session

    @staticmethod
    def _trim(messages: list[dict[str, str]], max_messages: int) -> list[dict[str, str]]:
        """Keep the newest messages, avoiding a leading reply without its question."""
        if len(messages) <= max_messages:
            return messages
        trimmed = messages[-max_messages:]
        if trimmed and trimmed[0].get("role") in {"assistant", "ai"}:
            trimmed = trimmed[1:]
        return trimmed

    def get_or_create(
        self, session_id: str | None = None, owner: str | None = None
    ) -> tuple[str, ChatSession]:
        """Return the id and session for ``session_id``, generating one when absent.

        An expired id is deleted and a fresh, empty session is created under the
        same id. Any access counts as activity and refreshes the TTL. Without an
        ``owner`` the legacy ``anonymous`` behavior is kept; with one, a new
        session is owned by that caller and a foreign id raises
        :class:`SessionNotFoundError` instead of being adopted.
        """
        now = _utcnow()
        with self._lock:
            return self._get_or_create_locked(session_id, now, owner)

    def create_session(self, owner: str | None = None) -> tuple[str, SessionMeta]:
        """Create a new, empty conversation for ``owner`` and return its metadata."""
        now = _utcnow()
        with self._lock:
            session_id, session = self._get_or_create_locked(None, now, owner)
            self._persist_locked()
            return session_id, session.meta(session_id)

    def add_message(
        self,
        session_id: str | None,
        role: str,
        content: str,
        owner: str | None = None,
    ) -> None:
        """Append one message, creating or reviving it if necessary."""
        now = _utcnow()
        with self._lock:
            _, session = self._get_or_create_locked(session_id, now, owner)
            first_user_message = role == "user" and not any(
                message.get("role") == "user" for message in session.messages
            )
            if first_user_message and session.title_auto:
                session.title = _title_from_message(content)
            session.messages.append({"role": role, "content": content})
            session.messages = self._trim(session.messages, self.max_messages)
            session.updated_at = now
            self._persist_locked()

    def get_history(self, session_id: str, owner: str | None = None) -> list[dict[str, str]]:
        """Return a copy of a session's history; expired/unknown ids give ``[]``.

        Reading history does not refresh the TTL; asking a question does. When
        ``owner`` is supplied, ownership is enforced with the same 404/403
        distinction used by the management endpoints.
        """
        now = _utcnow()
        normalized = (session_id or "").strip()
        with self._lock:
            session = self._sessions.get(normalized)
            if session is None:
                if owner is not None:
                    raise SessionNotFoundError
                return []
            if self._expired(session, now):
                del self._sessions[normalized]
                if owner is not None:
                    raise SessionNotFoundError
                return []
            if owner is not None and session.owner != owner_from_header(owner):
                raise SessionForbiddenError
            return [dict(message) for message in session.messages]

    def list_sessions(self, owner: str | None = None) -> list[SessionMeta]:
        """Return metadata for the caller's conversations, newest activity first."""
        owner_key = owner_from_header(owner)
        now = _utcnow()
        with self._lock:
            expired = [
                session_id
                for session_id, session in self._sessions.items()
                if session.owner == owner_key and self._expired(session, now)
            ]
            for session_id in expired:
                del self._sessions[session_id]
            if expired:
                self._persist_locked()
            items = [
                session.meta(session_id)
                for session_id, session in self._sessions.items()
                if session.owner == owner_key
            ]
            items.sort(key=lambda item: (item.updated_at, item.id), reverse=True)
            return items

    def rename(self, session_id: str, title: str, owner: str | None = None) -> SessionMeta:
        """Rename an owned conversation; blank or overlong titles are rejected."""
        cleaned = (title or "").strip()
        if not cleaned or len(cleaned) > SESSION_TITLE_MAX_LENGTH:
            raise InvalidTitleError("title must be non-empty and within the length bound")
        owner_key = owner_from_header(owner)
        normalized = (session_id or "").strip()
        now = _utcnow()
        with self._lock:
            session = self._sessions.get(normalized)
            if session is None:
                raise SessionNotFoundError
            if self._expired(session, now):
                del self._sessions[normalized]
                self._persist_locked()
                raise SessionNotFoundError
            if session.owner != owner_key:
                raise SessionForbiddenError
            session.title = cleaned
            session.title_auto = False
            session.updated_at = now
            self._persist_locked()
            return session.meta(normalized)

    def delete(self, session_id: str, owner: str | None = None) -> bool:
        """Delete an owned conversation; unknown/other-owner ids raise safely."""
        owner_key = owner_from_header(owner)
        normalized = (session_id or "").strip()
        with self._lock:
            session = self._sessions.get(normalized)
            if session is None:
                raise SessionNotFoundError
            if session.owner != owner_key:
                raise SessionForbiddenError
            del self._sessions[normalized]
            self._persist_locked()
            return True

    def delete_session(self, session_id: str, owner: str | None = None) -> bool:
        """Delete one session, optionally only when ``owner`` owns it.

        The no-owner form keeps the legacy unconditional delete. With an owner,
        unknown and foreign ids both return False so the HTTP layer can return a
        single uniform 404 without revealing whether a session exists.
        """
        normalized = (session_id or "").strip()
        owner_key = owner_from_header(owner) if owner is not None else None
        with self._lock:
            if owner_key is not None:
                session = self._sessions.get(normalized)
                if session is None or session.owner != owner_key:
                    return False
            removed = self._sessions.pop(normalized, None) is not None
            if removed:
                self._persist_locked()
            return removed

    def clear_expired(self, now: datetime | None = None) -> int:
        """Delete all sessions idle past their TTL; return the number removed."""
        reference = _as_utc(now) if now is not None else _utcnow()
        with self._lock:
            expired = [
                session_id
                for session_id, session in self._sessions.items()
                if self._expired(session, reference)
            ]
            for session_id in expired:
                del self._sessions[session_id]
            if expired:
                self._persist_locked()
            return len(expired)

    def clear(self, owner: str | None = None) -> int:
        """Drop every session, or only ``owner``'s when given; return the count.

        A call with no argument keeps the original "reset all in-process state"
        behavior used by application shutdown and test fixtures.
        """
        with self._lock:
            if owner is None:
                count = len(self._sessions)
                self._sessions.clear()
            else:
                owner_key = owner_from_header(owner)
                owned = [
                    session_id
                    for session_id, session in self._sessions.items()
                    if session.owner == owner_key
                ]
                for session_id in owned:
                    del self._sessions[session_id]
                count = len(owned)
            if count:
                self._persist_locked()
            return count


session_store = SessionStore()

router = APIRouter()


@contextmanager
def _session_errors():
    """Translate store ownership failures into safe, unified HTTP errors."""
    try:
        yield
    except SessionNotFoundError:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL) from None
    except SessionForbiddenError:
        raise HTTPException(status_code=403, detail=_FORBIDDEN_DETAIL) from None
    except InvalidTitleError:
        raise HTTPException(status_code=422, detail=_INVALID_TITLE_DETAIL) from None


async def current_owner(
    x_user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_OWNER_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> str:
    """Resolve the one owner key used by every session route.

    With ``AUTH_ENABLED=false`` the provisional ``X-User-ID`` header (default
    ``anonymous``) is unchanged. With auth enabled the verified subject is the
    only accepted source; a missing, invalid or unverifiable token fails closed
    with identity's 401/403 instead of falling back to a spoofable header.
    """
    if not settings.auth_enabled:
        return owner_from_header(x_user_id if isinstance(x_user_id, str) else None)
    try:
        context = await identity.current_identity(
            authorization if isinstance(authorization, str) else None
        )
    except identity.AuthError:
        raise HTTPException(
            status_code=401,
            detail=identity.INVALID_TOKEN_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
    except HTTPException:
        raise
    except Exception:
        # A verifier bug must deny, never degrade to the client-supplied header.
        raise HTTPException(status_code=403, detail=identity.ROLE_FORBIDDEN_DETAIL) from None
    subject = getattr(context, "subject", None)
    if not getattr(context, "authenticated", False) or not isinstance(subject, str):
        raise HTTPException(status_code=403, detail=identity.ROLE_FORBIDDEN_DETAIL)
    return owner_from_header(subject)


def _meta_response(meta: SessionMeta, owner: str) -> dict:
    """Render metadata as the public response model (owner included)."""
    return {
        "id": meta.id,
        "title": meta.title,
        "owner": owner,
        "created_at": meta.created_at,
        "updated_at": meta.updated_at,
        "message_count": meta.message_count,
    }


@router.post(
    "/conversations",
    response_model=SessionMetaResponse,
    responses=_ERROR_RESPONSES,
)
async def create_conversation(
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_OWNER_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Start a new, empty conversation owned by the resolved caller."""
    owner = await current_owner(user_id, authorization)
    _, meta = session_store.create_session(owner)
    return _meta_response(meta, owner)


@router.get(
    "/conversations",
    response_model=SessionListResponse,
    responses=_ERROR_RESPONSES,
)
async def list_conversations(
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_OWNER_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """List only the caller's conversations, newest activity first."""
    owner = await current_owner(user_id, authorization)
    return {
        "sessions": [_meta_response(meta, owner) for meta in session_store.list_sessions(owner)]
    }


@router.patch(
    "/conversations/{session_id}",
    response_model=SessionMetaResponse,
    responses=_ERROR_RESPONSES,
)
async def rename_conversation(
    session_id: str,
    request: SessionRenameRequest,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_OWNER_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Rename an owned conversation with a trimmed, bounded title."""
    owner = await current_owner(user_id, authorization)
    with _session_errors():
        meta = session_store.rename(session_id, request.title, owner)
    return _meta_response(meta, owner)


@router.delete(
    "/conversations",
    response_model=SessionActionResponse,
    responses=_ERROR_RESPONSES,
)
async def delete_conversations(
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_OWNER_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Delete every conversation belonging to the resolved caller."""
    return {"removed": session_store.clear(await current_owner(user_id, authorization))}


@router.delete(
    "/conversations/{session_id}",
    response_model=SessionActionResponse,
    responses=_ERROR_RESPONSES,
)
async def delete_conversation(
    session_id: str,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_OWNER_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Delete one owned conversation; unknown or foreign ids give 404/403."""
    with _session_errors():
        session_store.delete(session_id, await current_owner(user_id, authorization))
    return {"deleted": True}
