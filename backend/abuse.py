"""Provisional abuse controls: rate limits, token quotas and audit logs.

STATUS: PROVISIONAL — ADR-0002's role matrix is approved but enforcement is
opt-in/off by default until verified identity (D1).
Callers are identified by an optional, client-supplied ``X-User-ID`` header plus
the TCP client host. That header is **spoofable and is not authentication**.
These controls bound accidental/cheap abuse only; they must never be treated as
an authorization or identity guarantee. See ``docs/ABUSE_CONTROLS.md``.

The module is deliberately self-contained: it uses only the standard library
plus application settings, owns its state, and exposes small helpers that the
application and feature modules can opt into. It does not import FastAPI, so it
can be unit-tested without an HTTP stack.
"""

import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from config import settings

logger = logging.getLogger("audit")

ANONYMOUS_CALLER = "anonymous"
UNKNOWN_HOST = "unknown"

# Fixed, client-safe messages. Never echo request data into an error body.
RATE_LIMIT_DETAIL = "Too many requests; slow down and retry later"
QUOTA_EXCEEDED_DETAIL = "Daily model token quota exceeded"

# A sustained one-minute window plus a short burst window. Both are sliding:
# timestamps are retained, not released in fixed buckets.
RATE_WINDOW_SECONDS = 60.0
BURST_WINDOW_SECONDS = 1.0

# Audit events carry only these allowlisted fields. Administrative actions that
# are not listed here are rejected instead of being logged with a guessed name.
AUDIT_ACTIONS = frozenset(
    {
        "create",
        "update",
        "upload",
        "import",
        "rollback",
        "delete",
        "share",
        "synthetic_generate",
        # HTTP-layer events (F18): egress, chat, conversation/session mutations
        # and denied access. Feature modules keep their existing actions.
        "ask",
        "export",
        "conversation_create",
        "conversation_update",
        "conversation_delete",
        "session_delete",
        "session_cleanup",
        "access_denied",
    }
)
AUDIT_OUTCOMES = frozenset({"success", "failure", "denied"})

MAX_IDENTITY_LENGTH = 128
MAX_HOST_LENGTH = 64
MAX_REQUEST_ID_LENGTH = 64
MAX_TARGET_ID_LENGTH = 128
MAX_TRACKED_KEYS = 10_000

# Identifiers are deliberately restrictive: a target id must never be a free
# text field that could carry a payload, password, comment or exception text.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

# Per-process salt: caller identifiers in audit lines are correlation hashes,
# never raw header values. An optional deployment salt can be introduced later
# together with the signed-off identity model; do not commit a real salt.
_SALT = secrets.token_hex(16)

_request_id_provider: Callable[[], str] | None = None


# ---------------------------------------------------------------------------
# Identity, error shapes and exemption rules
# ---------------------------------------------------------------------------


def caller_identity(user_id: str | None, client_host: str | None) -> str:
    """Build a provisional identity key from the optional header and host.

    ``user_id`` is the unverified ``X-User-ID`` header (default ``anonymous``);
    ``client_host`` comes from the TCP peer, not from a request header. The
    result is an in-process correlation key only — see the module docstring.
    """
    name = (user_id if isinstance(user_id, str) else "").strip()[
        :MAX_IDENTITY_LENGTH
    ] or ANONYMOUS_CALLER
    host = (client_host if isinstance(client_host, str) else "").strip()[
        :MAX_HOST_LENGTH
    ] or UNKNOWN_HOST
    return f"{name}|{host}"


def hash_caller(identity: str | None) -> str:
    """Return a salted SHA-256 digest of a normalized caller identity."""
    normalized = (identity or "").strip()[:MAX_IDENTITY_LENGTH] or ANONYMOUS_CALLER
    return hashlib.sha256(f"{_SALT}\0{normalized}".encode()).hexdigest()


def client_host_key(client_host: str | None) -> str:
    """Return a coarse key derived only from the TCP peer (never a header)."""
    return hash_caller(caller_identity(None, client_host))


def budget_key(
    user_id: str | None,
    client_host: str | None,
    *,
    verified_subject: str | None = None,
) -> str:
    """Return the budget key for rate limits and token quotas.

    A subject supplied by a *verified* identity context always wins: the
    ``X-User-ID`` header is never consulted in that case, so rotating it cannot
    reset a budget. Without a verified subject the provisional header/host key
    is kept unchanged, preserving the documented AUTH_ENABLED=false behaviour.
    Verified-auth callers with no usable subject must pass ``user_id=None`` so
    an unauthenticated request is keyed on the peer host alone.
    """
    subject = (verified_subject or "").strip()
    if subject and subject != ANONYMOUS_CALLER:
        return f"verified:{hash_caller(subject[:MAX_IDENTITY_LENGTH])}"
    return hash_caller(caller_identity(user_id, client_host))


def set_request_id_provider(provider: Callable[[], str] | None) -> None:
    """Register a callback that supplies the active request id (a contextvar)."""
    global _request_id_provider
    _request_id_provider = provider


def error_payload(code: str, detail: str, request_id: str | None) -> dict[str, str | None]:
    """Return the unified ErrorResponse shape without importing FastAPI."""
    return {"detail": detail, "code": code, "request_id": request_id or None}


def rate_limit_error(request_id: str | None) -> dict[str, str | None]:
    """Return a safe 429 body for rate limiting."""
    return error_payload("rate_limited", RATE_LIMIT_DETAIL, request_id)


def quota_error(request_id: str | None) -> dict[str, str | None]:
    """Return a safe 429 body for model token quota exhaustion."""
    return error_payload("quota_exceeded", QUOTA_EXCEEDED_DETAIL, request_id)


def is_rate_limit_exempt(path: str, api_prefix: str | None = None) -> bool:
    """Return True for liveness/readiness probes and interactive API docs."""
    prefix = settings.api_prefix if api_prefix is None else api_prefix
    normalized = (path or "").rstrip("/") or "/"
    docs = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
    probes = {
        f"{prefix}/health",
        f"{prefix}/health/live",
        f"{prefix}/health/ready",
    }
    return normalized in docs or normalized in probes


# ---------------------------------------------------------------------------
# Sliding-window rate limiter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RateLimitDecision:
    """Result of one rate-limit check; ``retry_after`` is in seconds."""

    allowed: bool
    retry_after: float = 0.0


class RateLimiter:
    """Thread-safe, in-memory sliding-window limiter keyed by caller.

    Two sliding windows are enforced: at most ``requests_per_minute`` hits in
    the last 60 seconds, and at most ``burst`` hits in the last second. A denied
    check does not record a hit, so a caller is not pushed further over the
    limit by retrying. State is process-local and vanishes on restart.
    """

    def __init__(
        self,
        requests_per_minute: int,
        burst: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        window_seconds: float = RATE_WINDOW_SECONDS,
        burst_window_seconds: float = BURST_WINDOW_SECONDS,
        max_keys: int = MAX_TRACKED_KEYS,
    ) -> None:
        self.requests_per_minute = requests_per_minute
        self.burst = burst
        self._clock = clock
        self.window_seconds = window_seconds
        self.burst_window_seconds = burst_window_seconds
        self.max_keys = max(1, max_keys)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _retry_after(elapsed: float, window: float) -> float:
        """Return the seconds until the limiting timestamp leaves the window."""
        return max(0.0, window - elapsed)

    def _evict_stale_locked(self, now: float) -> None:
        """Bound memory by dropping idle callers; caller holds the lock."""
        for key, hits in list(self._hits.items()):
            if not hits or now - hits[-1] >= self.window_seconds:
                del self._hits[key]
        while len(self._hits) > self.max_keys:
            del self._hits[next(iter(self._hits))]

    def check(self, key: str, now: float | None = None) -> RateLimitDecision:
        """Consume one request slot for ``key`` or return a retry delay."""
        if self.requests_per_minute <= 0:
            return RateLimitDecision(True)
        current = self._clock() if now is None else float(now)
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                hits = deque()
                self._hits[key] = hits
            while hits and current - hits[0] >= self.window_seconds:
                hits.popleft()

            if len(hits) >= self.requests_per_minute:
                delay = self._retry_after(current - hits[0], self.window_seconds)
                return RateLimitDecision(False, delay)

            oldest_in_burst = current
            burst_hits = 0
            for timestamp in reversed(hits):
                if current - timestamp >= self.burst_window_seconds:
                    break
                burst_hits += 1
                oldest_in_burst = timestamp
            if burst_hits >= self.burst:
                delay = self._retry_after(current - oldest_in_burst, self.burst_window_seconds)
                return RateLimitDecision(False, delay)

            hits.append(current)
            if len(self._hits) > self.max_keys:
                self._evict_stale_locked(current)
            return RateLimitDecision(True)

    def reset(self) -> None:
        """Drop all recorded hits (used when resetting in-process state)."""
        with self._lock:
            self._hits.clear()


# ---------------------------------------------------------------------------
# Estimated token quota
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuotaDecision:
    """Result of one quota check; ``reset_at`` is an epoch-seconds timestamp."""

    allowed: bool
    estimated_tokens: int
    used: int
    limit: int
    reset_at: float


def estimate_tokens(prompt: str, answer: str = "") -> int:
    """Estimate billable tokens from character length (~4 characters/token).

    This is a rough heuristic for cost *guardrails*, not the provider's token
    count and not a billing figure. Answers without a prompt still count; empty
    text costs zero.
    """
    combined = f"{prompt}\n{answer}" if answer else prompt
    if not combined.strip():
        return 0
    return max(1, math.ceil(len(combined) / 4))


class TokenQuota:
    """Thread-safe, in-memory per-caller daily quota of *estimated* tokens.

    The UTC day is derived from the epoch clock, so usage resets at 00:00 UTC.
    A denied check never consumes tokens, and a zero limit disables accounting
    entirely. State is process-local; see the module's identity caveat.
    """

    def __init__(
        self,
        daily_token_limit: int,
        *,
        clock: Callable[[], float] = time.time,
        max_keys: int = MAX_TRACKED_KEYS,
    ) -> None:
        self.daily_token_limit = daily_token_limit
        self._clock = clock
        self.max_keys = max(1, max_keys)
        self._usage: dict[str, tuple[int, int]] = {}  # key -> (day index, used)
        self._lock = threading.Lock()

    def _prune_locked(self, day: int) -> None:
        """Forget callers whose stored day is no longer current."""
        for key, (stored_day, _) in list(self._usage.items()):
            if stored_day != day:
                del self._usage[key]
        while len(self._usage) > self.max_keys:
            del self._usage[next(iter(self._usage))]

    def check(self, key: str, tokens: int, now: float | None = None) -> QuotaDecision:
        """Consume ``tokens`` for ``key`` if the daily quota allows it."""
        amount = max(0, int(tokens))
        current = self._clock() if now is None else float(now)
        day = int(current // 86_400)
        reset_at = (day + 1) * 86_400.0
        limit = self.daily_token_limit
        if limit <= 0:
            return QuotaDecision(True, amount, 0, 0, reset_at)
        with self._lock:
            stored = self._usage.get(key)
            used = stored[1] if stored is not None and stored[0] == day else 0
            if used + amount > limit:
                return QuotaDecision(False, amount, used, limit, reset_at)
            used += amount
            self._usage[key] = (day, used)
            if len(self._usage) > self.max_keys:
                self._prune_locked(day)
            return QuotaDecision(True, amount, used, limit, reset_at)

    def reset(self) -> None:
        """Drop all usage (used when resetting in-process state)."""
        with self._lock:
            self._usage.clear()


token_quota = TokenQuota(settings.model_daily_token_quota)


def check_model_quota(
    key: str,
    prompt: str,
    answer: str = "",
    quota: TokenQuota | None = None,
) -> QuotaDecision:
    """Estimate prompt+answer tokens and check the caller's daily quota.

    Intended for ``/ask``-style calls once caller identity is trustworthy.
    The estimate is deliberately conservative only as a guardrail; it does not
    report what the model provider will bill.
    """
    active = token_quota if quota is None else quota
    return active.check(key, estimate_tokens(prompt, answer))


# ---------------------------------------------------------------------------
# Structured audit events
# ---------------------------------------------------------------------------


def _require_identifier(value: object, field: str) -> str | None:
    """Validate an identifier, rejecting anything resembling free text."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise TypeError(f"{field} must be a string, integer or None")
    text = str(value).strip()
    if not text:
        return None
    if not _IDENTIFIER_RE.fullmatch(text[:MAX_TARGET_ID_LENGTH]):
        raise ValueError(
            f"{field} must be an identifier of at most {MAX_TARGET_ID_LENGTH} "
            "characters (letters, digits, '.', '_', ':' or '-')"
        )
    return text[:MAX_TARGET_ID_LENGTH]


def _safe_request_id(value: object) -> str | None:
    """Keep only a well-formed request id; never log arbitrary text."""
    if not isinstance(value, str):
        return None
    text = value.strip()[:MAX_REQUEST_ID_LENGTH]
    return text if _IDENTIFIER_RE.fullmatch(text) else None


def audit_action(
    action: str,
    *,
    target_id: str | int | None = None,
    outcome: str = "success",
    caller: str | None = None,
    request_id: str | None = None,
    enabled: bool | None = None,
) -> None:
    """Emit one structured JSON audit line for a mutating/administrative action.

    The line contains only: event, UTC timestamp, allowlisted action, salted
    caller hash, request id from the active contextvar (when available), outcome
    and a validated target identifier. Payloads, passwords, comments and
    exception text are not accepted as arguments and can never be logged here.
    Unknown actions/outcomes fail closed with ``ValueError``.
    """
    if action not in AUDIT_ACTIONS:
        raise ValueError(f"Unsupported audit action: {action!r}")
    if outcome not in AUDIT_OUTCOMES:
        raise ValueError(f"Unsupported audit outcome: {outcome!r}")
    safe_target = _require_identifier(target_id, "target_id")
    if enabled is None:
        enabled = settings.audit_log_enabled
    if not enabled:
        return
    if request_id is None and _request_id_provider is not None:
        request_id = _request_id_provider()
    event = {
        "event": "audit",
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "action": action,
        "caller_hash": hash_caller(caller),
        "request_id": _safe_request_id(request_id),
        "outcome": outcome,
        "target_id": safe_target,
    }
    logger.info(
        "%s",
        json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
    )
