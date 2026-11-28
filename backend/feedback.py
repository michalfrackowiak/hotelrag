"""Feedback capture with a bounded, privacy-aware in-memory review store.

A user can rate an answer (``helpful`` / ``not_helpful``), add a short correction
comment, and link the feedback to a versioned evaluation case and to the app /
dataset versions that produced the answer. The review list deliberately exposes
a salted hash of the session id instead of the raw id, and every comment passes
through a conservative PII redactor before it is stored, so human reviewers
never see raw email addresses or phone numbers.

IDENTITY: ownership comes from ``sessions.current_owner`` — the verified
identity subject when ``AUTH_ENABLED=true``, otherwise the provisional
``X-User-ID`` header (default ``anonymous``). A spoofed header is ignored once
verified identity is on. The owner is salt-hashed before storage and used only
as an internal audit correlation key; it is never returned in a review or
logged in raw form. Delete/redact/review use ``authorization.enforce`` in
ownership-only mode (owner or verified administrator), with no permission
gating enabled by default (D1/D2; see ``docs/FEEDBACK.md``).

State is process-local and bounded by ``MAX_RECORDS`` with FIFO eviction. There
is no database, no network call, and no persistence across restarts.
"""

import hashlib
import json
import os
import re
import secrets
import threading
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import abuse
import authorization as authz
import identity
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from config import settings
from sessions import current_owner

router = APIRouter()

DEFAULT_AUDIT_ID = "anonymous"
MAX_SESSION_ID_LENGTH = 128
MAX_COMMENT_LENGTH = 1000
MAX_OPTIONAL_ID_LENGTH = 64
MAX_RECORDS = 1000
# Unverified callers are pinned to viewer for object decisions; X-User-Role is
# never trusted here. Verified roles are supplied by _caller_roles().
DEFAULT_ROLES: tuple[authz.Role | str, ...] = (authz.Role.VIEWER,)

REDACTED_EMAIL = "[redacted-email]"
REDACTED_PHONE = "[redacted-phone]"

_EVAL_SET_PATH = Path(__file__).resolve().parent.parent / "evals" / "v1" / "eval_set.jsonl"
_INVALID_EVAL_DETAIL = "Invalid evaluation case id"
_NOT_FOUND_DETAIL = "Feedback not found"

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": "Invalid feedback request"},
    404: {"description": "Feedback not found"},
    422: {"description": "Validation error"},
    500: {"description": "Internal server error"},
}

Rating = Literal["helpful", "not_helpful"]


# ---------------------------------------------------------------------------
# Public API contract (local models; no dependency on schemas.py)
# ---------------------------------------------------------------------------


class FeedbackCreate(BaseModel):
    """Body for ``POST /feedback``.

    ``rating`` may be omitted when a user only leaves a correction comment, and
    ``comment`` may be omitted for a quick thumbs-up/down. Optional version
    fields pin the answer to the app build and dataset that produced it.
    """

    session_id: str = Field(min_length=1, max_length=MAX_SESSION_ID_LENGTH)
    rating: Rating | None = None
    comment: str | None = Field(default=None, max_length=MAX_COMMENT_LENGTH)
    eval_case_id: str | None = Field(default=None, max_length=MAX_OPTIONAL_ID_LENGTH)
    app_version: str | None = Field(default=None, max_length=MAX_OPTIONAL_ID_LENGTH)
    dataset_version: str | None = Field(default=None, max_length=MAX_OPTIONAL_ID_LENGTH)

    @field_validator("session_id", mode="before")
    @classmethod
    def strip_session_id(cls, value: object) -> object:
        """Trim the session id and reject blank strings."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("session_id must not be empty")
            return stripped
        return value

    @field_validator("comment", "eval_case_id", "app_version", "dataset_version", mode="before")
    @classmethod
    def blank_is_absent(cls, value: object) -> object:
        """Treat a blank optional string as if it were omitted."""
        if isinstance(value, str):
            return value.strip() or None
        return value


class FeedbackRecord(BaseModel):
    """Privacy-safe review view of one stored feedback entry.

    ``session_id_hash`` is a salted digest; the raw session id is never stored.
    ``comment`` is the redacted text (or null when withdrawn or never given).
    """

    id: str
    created_at: datetime
    session_id_hash: str
    rating: Rating | None = None
    comment: str | None = None
    eval_case_id: str | None = None
    app_version: str | None = None
    dataset_version: str | None = None


class FeedbackSummary(BaseModel):
    """Aggregate counts across every feedback record currently in the store."""

    total: int
    helpful: int
    not_helpful: int
    unrated: int
    with_comment: int
    linked_to_eval: int


class ReviewResponse(BaseModel):
    """Envelope around the privacy-safe review list (newest entries first)."""

    items: list[FeedbackRecord] = Field(default_factory=list)
    count: int


# ---------------------------------------------------------------------------
# Privacy helpers
# ---------------------------------------------------------------------------


def _load_salt() -> str:
    """Read an optional deployment salt, otherwise use a per-process secret.

    A configured ``FEEDBACK_SESSION_SALT`` keeps hashes comparable within a
    deployment; the random fallback is sufficient because the store itself is
    in-memory and disappears on restart. Never commit a real salt.
    """
    configured = os.environ.get("FEEDBACK_SESSION_SALT", "").strip()
    return configured or secrets.token_hex(16)


_SESSION_SALT = _load_salt()

# Emails are replaced whole; phone-like digit runs must contain enough digits
# to be a phone number so ordinary analytics figures (e.g. "240.00 EUR") stay.
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d() .-]{6,}\d(?!\w)")


def hash_session_id(session_id: str | None, salt: str | None = None) -> str:
    """Return a salted SHA-256 digest of a normalized session/audit id."""
    key = _SESSION_SALT if salt is None else salt
    normalized = (session_id or "").strip()
    return hashlib.sha256(f"{key}\0{normalized}".encode()).hexdigest()


def _redact_phone(match: re.Match[str]) -> str:
    """Replace only digit runs with 9-15 digits; leave ordinary numbers alone."""
    digits = sum(character.isdigit() for character in match.group())
    return REDACTED_PHONE if 9 <= digits <= 15 else match.group()


def redact_comment(comment: str | None) -> str | None:
    """Remove simple email and phone patterns from a free-text comment."""
    if comment is None:
        return None
    text = _EMAIL_RE.sub(REDACTED_EMAIL, comment)
    return _PHONE_RE.sub(_redact_phone, text)


def audit_id_from_header(user_id: str | None) -> str:
    """Normalize the provisional audit header, defaulting to ``anonymous``."""
    return (user_id or "").strip() or DEFAULT_AUDIT_ID


# ---------------------------------------------------------------------------
# Evaluation-set linkage
# ---------------------------------------------------------------------------


def load_eval_case_ids(path: Path | None = None) -> set[str]:
    """Load case ids from a JSONL evaluation set; return an empty set if absent.

    A missing or unreadable set disables linkage validation rather than
    rejecting all feedback, so local development still works without evals.
    """
    source = path or _EVAL_SET_PATH
    ids: set[str] = set()
    try:
        with source.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    case = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(case, dict) and isinstance(case.get("id"), str):
                    normalized = case["id"].strip()
                    if normalized:
                        ids.add(normalized)
    except OSError:
        return set()
    return ids


_EVAL_CASE_IDS = load_eval_case_ids()


def validate_eval_case_id(eval_case_id: str | None) -> str | None:
    """Return the normalized case id, or raise when it is not in the eval set."""
    normalized = (eval_case_id or "").strip()
    if not normalized:
        return None
    if _EVAL_CASE_IDS and normalized not in _EVAL_CASE_IDS:
        raise InvalidEvalCaseError
    return normalized


class InvalidEvalCaseError(ValueError):
    """The supplied evaluation case id is not present in the loaded eval set."""


class FeedbackNotFoundError(LookupError):
    """No matching record exists for this id and audit key."""


# ---------------------------------------------------------------------------
# Bounded, thread-safe store
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    """Return the current UTC time; kept separate so tests can control clocks."""
    return datetime.now(UTC)


@dataclass
class _FeedbackEntry:
    """Internal record. Raw session id and raw audit id are never held here."""

    id: str
    created_at: datetime
    session_id_hash: str
    audit_hash: str
    rating: Rating | None
    comment: str | None
    eval_case_id: str | None
    app_version: str | None
    dataset_version: str | None

    def snapshot(self) -> dict[str, object]:
        """Return a JSON-serializable, privacy-safe copy of this entry."""
        return {
            "id": self.id,
            "created_at": self.created_at,
            "session_id_hash": self.session_id_hash,
            "rating": self.rating,
            "comment": self.comment,
            "eval_case_id": self.eval_case_id,
            "app_version": self.app_version,
            "dataset_version": self.dataset_version,
        }


class FeedbackStore:
    """Thread-safe in-memory feedback with FIFO eviction and privacy review."""

    def __init__(self, max_records: int | None = None) -> None:
        self.max_records = MAX_RECORDS if max_records is None else max(1, max_records)
        self._records: OrderedDict[str, _FeedbackEntry] = OrderedDict()
        self._lock = threading.RLock()

    def submit(self, payload: FeedbackCreate, audit_id: str | None = None) -> dict[str, object]:
        """Store redacted feedback and return its privacy-safe snapshot."""
        # Validation happens before any mutation so a bad eval id stores nothing.
        eval_case_id = validate_eval_case_id(payload.eval_case_id)
        entry = _FeedbackEntry(
            id=uuid4().hex,
            created_at=_utcnow(),
            session_id_hash=hash_session_id(payload.session_id),
            audit_hash=hash_session_id(audit_id_from_header(audit_id)),
            rating=payload.rating,
            comment=redact_comment(payload.comment),
            eval_case_id=eval_case_id,
            app_version=payload.app_version,
            dataset_version=payload.dataset_version,
        )
        with self._lock:
            self._records[entry.id] = entry
            while len(self._records) > self.max_records:
                self._records.popitem(last=False)
            return entry.snapshot()

    @staticmethod
    def _owns(
        entry: _FeedbackEntry,
        audit_id: str | None,
        roles: tuple[authz.Role | str, ...],
    ) -> bool:
        """Apply owner-or-administrator to hashed correlation keys only."""
        caller_hash = hash_session_id(audit_id_from_header(audit_id))
        return any(
            authz.enforce(role, None, resource_owner=entry.audit_hash, caller_id=caller_hash)
            for role in roles
        )

    def list_review(
        self,
        limit: int | None = None,
        *,
        audit_id: str | None = None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> list[dict[str, object]]:
        """Return newest-first privacy-safe snapshots for human review.

        Without ``audit_id`` the historical global review list is kept (the
        default, used while auth is off). With one, only records owned by that
        caller — or any record for a verified administrator — are returned.
        """
        with self._lock:
            entries = list(self._records.values())
        entries.sort(key=lambda entry: (entry.created_at, entry.id), reverse=True)
        if audit_id is not None:
            entries = [entry for entry in entries if self._owns(entry, audit_id, roles)]
        if limit is not None:
            entries = entries[:limit]
        return [entry.snapshot() for entry in entries]

    def summary(self) -> dict[str, int]:
        """Count the currently retained feedback by rating and linkage."""
        with self._lock:
            entries = list(self._records.values())
        return {
            "total": len(entries),
            "helpful": sum(entry.rating == "helpful" for entry in entries),
            "not_helpful": sum(entry.rating == "not_helpful" for entry in entries),
            "unrated": sum(entry.rating is None for entry in entries),
            "with_comment": sum(entry.comment is not None for entry in entries),
            "linked_to_eval": sum(entry.eval_case_id is not None for entry in entries),
        }

    def delete(
        self,
        feedback_id: str,
        audit_id: str | None = None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> bool:
        """Hard-delete one owned record; a mismatched audit key looks like 404."""
        key = (feedback_id or "").strip()
        with self._lock:
            entry = self._records.get(key)
            if entry is None or not self._owns(entry, audit_id, roles):
                return False
            del self._records[key]
            return True

    def redact(
        self,
        feedback_id: str,
        audit_id: str | None = None,
        roles: tuple[authz.Role | str, ...] = DEFAULT_ROLES,
    ) -> dict[str, object] | None:
        """Withdraw a comment from an owned record without deleting its metadata."""
        key = (feedback_id or "").strip()
        with self._lock:
            entry = self._records.get(key)
            if entry is None or not self._owns(entry, audit_id, roles):
                return None
            entry.comment = None
            return entry.snapshot()

    def clear(self) -> None:
        """Drop every record (used when resetting in-process state in tests)."""
        with self._lock:
            self._records.clear()


feedback_store = FeedbackStore()


@contextmanager
def _feedback_errors():
    """Translate store failures into fixed, non-sensitive HTTP errors."""
    try:
        yield
    except InvalidEvalCaseError:
        raise HTTPException(status_code=400, detail=_INVALID_EVAL_DETAIL) from None
    except FeedbackNotFoundError:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL) from None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


async def _caller_roles(authorization: str | None) -> tuple[authz.Role | str, ...]:
    """Return roles for object decisions; unverified headers never elevate."""
    if not settings.auth_enabled:
        return DEFAULT_ROLES
    context = await identity.current_identity(authorization)
    roles = tuple(role for role in getattr(context, "roles", ()) if isinstance(role, str))
    return roles or DEFAULT_ROLES


@router.post(
    "/feedback",
    response_model=FeedbackRecord,
    responses=_ERROR_RESPONSES,
)
async def submit_feedback(
    request: FeedbackCreate,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_SESSION_ID_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Capture one rating/comment with version and evaluation linkage."""
    owner = await current_owner(user_id, authorization)
    with _feedback_errors():
        return feedback_store.submit(request, audit_id=owner)


@router.get(
    "/feedback/summary",
    response_model=FeedbackSummary,
    responses=_ERROR_RESPONSES,
)
async def feedback_summary(
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, int]:
    """Return aggregate counts across retained feedback.

    The owner is resolved through the same fail-closed identity path as every
    other feedback route; the aggregate itself contains no object-level data.
    """
    await current_owner(x_user_id, authorization)
    return feedback_store.summary()


@router.get(
    "/feedback",
    response_model=ReviewResponse,
    responses=_ERROR_RESPONSES,
)
async def review_feedback(
    limit: int | None = Query(default=None, ge=1, le=MAX_RECORDS),
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_SESSION_ID_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """List privacy-safe feedback for review; no raw session ids or PII."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    # Provisional mode keeps the historical global review list; with verified
    # identity a caller sees only its own feedback, an administrator sees all.
    items = feedback_store.list_review(
        limit, audit_id=owner if settings.auth_enabled else None, roles=roles
    )
    return {"items": items, "count": len(items)}


@router.patch(
    "/feedback/{feedback_id}/redact",
    response_model=FeedbackRecord,
    responses=_ERROR_RESPONSES,
)
async def redact_feedback(
    feedback_id: str,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_SESSION_ID_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, object]:
    """Withdraw a comment while keeping the record and its linkage metadata."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _feedback_errors():
        snapshot = feedback_store.redact(feedback_id, audit_id=owner, roles=roles)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)
    # Redaction withdraws a comment; audited as an update. Only the resolved
    # owner key reaches the audit helper, which salt-hashes it; comment text and
    # raw headers are never passed through.
    abuse.audit_action("update", target_id=feedback_id, caller=owner)
    return snapshot


@router.delete(
    "/feedback/{feedback_id}",
    response_model=dict[str, bool],
    responses=_ERROR_RESPONSES,
)
async def delete_feedback(
    feedback_id: str,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=MAX_SESSION_ID_LENGTH),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, bool]:
    """Hard-delete one owned record; unknown ids and other owners look alike."""
    owner = await current_owner(user_id, authorization)
    roles = await _caller_roles(authorization)
    with _feedback_errors():
        deleted = feedback_store.delete(feedback_id, audit_id=owner, roles=roles)
    if not deleted:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)
    abuse.audit_action("delete", target_id=feedback_id, caller=owner)
    return {"deleted": True}
