"""OIDC/OAuth2 identity scaffold for Phase 4 P0 (ADR-0001).

STATUS: SCAFFOLD — NOT AN AUTHENTICATION IMPLEMENTATION.

This module deliberately contains no cryptography and performs no network I/O.
It defines the identity contract (a safe context, a verifier protocol, FastAPI
dependencies and fail-closed error shapes) so that a real verifier can be added
later without changing callers. ``JWKSVerifier`` is a configuration holder that
always raises ``AuthError``: accepting a token without verifying its signature,
issuer, audience and expiry would be worse than no authentication at all.

Only the standard library and dependencies already declared by the project are
used. Enabling ``AUTH_ENABLED`` today will make ``/auth/me`` reject tokens with
a fixed, honest message until a maintained JWT library and IdP details are
supplied as D1 implementation inputs. See ``docs/AUTHENTICATION.md``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from fastapi import Depends, Header, HTTPException, status

from config import settings

# Fixed, client-safe messages. A token, a claim value or an exception string is
# never interpolated into any of them.
AUTH_NOT_CONFIGURED_DETAIL = "Authentication is not configured"
MISSING_BEARER_DETAIL = "Missing Bearer authorization token"
INVALID_TOKEN_DETAIL = "Invalid or expired authorization token"
ROLE_FORBIDDEN_DETAIL = "Insufficient role for this operation"
JWT_LIBRARY_REQUIRED_DETAIL = (
    "OIDC verifier requires a JWT library; install and configure one before enabling auth"
)

_SAFE_DETAILS = frozenset(
    {
        AUTH_NOT_CONFIGURED_DETAIL,
        MISSING_BEARER_DETAIL,
        INVALID_TOKEN_DETAIL,
        ROLE_FORBIDDEN_DETAIL,
        JWT_LIBRARY_REQUIRED_DETAIL,
    }
)

ANONYMOUS_SUBJECT = "anonymous"
MAX_TOKEN_LENGTH = 4096
MAX_CLAIM_VALUE_LENGTH = 256

# Only these claims are ever copied into a public identity context. Emails,
# names and arbitrary provider claims stay out of responses and logs.
SAFE_CLAIM_KEYS = frozenset(
    {
        "sub",
        "roles",
        "groups",
        "scope",
        "scp",
        "iss",
        "aud",
        "jti",
        # Provisional tenant scope consumed by the opt-in tenant guard when a
        # verified identity layer supplies it. Never taken from request headers.
        "tenant_id",
        "tenant",
        "property_id",
        "property",
    }
)


class AuthError(Exception):
    """A failed authentication/verification with a fixed, safe ``detail``."""

    def __init__(self, detail: str = INVALID_TOKEN_DETAIL) -> None:
        self.detail = detail
        super().__init__(detail)


def safe_claims(claims: object) -> dict[str, Any]:
    """Copy only allowlisted, primitive claims from an untrusted mapping."""
    if not isinstance(claims, dict):
        return {}
    allowed = SAFE_CLAIM_KEYS | {settings.oidc_claim_subject, settings.oidc_claim_roles}
    result: dict[str, Any] = {}
    for key in allowed:
        value = claims.get(key)
        if isinstance(value, bool) or isinstance(value, int):
            result[key] = value
        elif isinstance(value, str) and len(value) <= MAX_CLAIM_VALUE_LENGTH:
            result[key] = value
        elif isinstance(value, list) and all(
            isinstance(item, str) and len(item) <= MAX_CLAIM_VALUE_LENGTH for item in value
        ):
            result[key] = list(value)
    return result


@dataclass(frozen=True)
class IdentityContext:
    """The caller identity exposed to application code and ``GET /auth/me``."""

    subject: str
    roles: tuple[str, ...] = ()
    claims: dict[str, Any] = field(default_factory=dict)
    token_id: str | None = None
    authenticated: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return only non-sensitive fields, with copies of all containers."""
        return {
            "subject": self.subject,
            "roles": list(self.roles),
            "claims": safe_claims(self.claims),
            "token_id": self.token_id,
            "authenticated": self.authenticated,
        }


def anonymous_identity() -> IdentityContext:
    """Return the unauthenticated context used when auth is disabled."""
    return IdentityContext(subject=ANONYMOUS_SUBJECT)


def identity_from_claims(claims: dict[str, Any]) -> IdentityContext:
    """Build a context from claims ALREADY verified by a trusted JWT library.

    This helper does not verify anything: a future verifier must check the
    signature, issuer, audience, expiry and allowed algorithms before calling
    it. Passing unverified claims here would fabricate an identity.
    """
    if not isinstance(claims, dict):
        raise AuthError(INVALID_TOKEN_DETAIL)
    subject = claims.get(settings.oidc_claim_subject)
    if not isinstance(subject, str) or not subject.strip():
        raise AuthError(INVALID_TOKEN_DETAIL)
    raw_roles = claims.get(settings.oidc_claim_roles)
    if isinstance(raw_roles, str):
        raw_roles = [raw_roles]
    roles: tuple[str, ...] = ()
    if isinstance(raw_roles, list):
        roles = tuple(role.strip() for role in raw_roles if isinstance(role, str) and role.strip())
    token_id = claims.get("jti")
    return IdentityContext(
        subject=subject.strip()[:MAX_CLAIM_VALUE_LENGTH],
        roles=roles[:32],
        claims=safe_claims(claims),
        token_id=token_id if isinstance(token_id, str) else None,
        authenticated=True,
    )


class TokenVerifier(Protocol):
    """Protocol for a future, real OIDC token verifier."""

    def verify(self, token: str) -> IdentityContext:
        """Return a verified identity or raise ``AuthError``."""
        ...


class NoopVerifier:
    """Used only while auth is disabled; ignores the token and stays anonymous."""

    def verify(self, token: str) -> IdentityContext:
        return anonymous_identity()


@dataclass(frozen=True)
class JWKSVerifier:
    """OIDC settings holder. Verification is intentionally NOT implemented.

    A real implementation needs a maintained JWT library to fetch and cache the
    JWKS, verify the signature with an allowed algorithm, and check issuer,
    audience, expiry and clock skew. Until then ``verify`` fails closed.
    """

    issuer_url: str | None = None
    audience: str | None = None
    client_id: str | None = None
    jwks_url: str | None = None
    allowed_algorithms: tuple[str, ...] = ("RS256",)
    claim_subject: str = "sub"
    claim_roles: str = "roles"
    clock_skew_seconds: int = 60

    def verify(self, token: str) -> IdentityContext:
        """Fail closed: no signature check exists, so no token is accepted."""
        raise AuthError(JWT_LIBRARY_REQUIRED_DETAIL)


_verifier: TokenVerifier | None = None


def set_verifier(verifier: TokenVerifier | None) -> None:
    """Override the active verifier (tests, or a future library-backed one)."""
    global _verifier
    _verifier = verifier


def get_verifier() -> TokenVerifier:
    """Return the configured verifier without ever fabricating verification."""
    if _verifier is not None:
        return _verifier
    if not settings.auth_enabled:
        return NoopVerifier()
    return JWKSVerifier(
        issuer_url=settings.oidc_issuer_url,
        audience=settings.oidc_audience,
        client_id=settings.oidc_client_id,
        jwks_url=settings.oidc_jwks_url,
        allowed_algorithms=tuple(settings.oidc_allowed_algorithms),
        claim_subject=settings.oidc_claim_subject,
        claim_roles=settings.oidc_claim_roles,
        clock_skew_seconds=settings.oidc_clock_skew_seconds,
    )


def verify_bearer_token(token: str) -> IdentityContext:
    """Verify a raw token with the active verifier, or fail closed."""
    if not settings.auth_enabled:
        raise AuthError(AUTH_NOT_CONFIGURED_DETAIL)
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        raise AuthError(INVALID_TOKEN_DETAIL)
    return get_verifier().verify(token)


def is_auth_optional_path(path: str) -> bool:
    """Return True for configured public paths (health, docs, metrics)."""
    normalized = (path or "").strip().rstrip("/") or "/"
    return normalized in set(settings.auth_optional_paths)


def _extract_bearer(authorization: str | None) -> str | None:
    """Parse exactly one ``Bearer <token>`` header, without echoing its value."""
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token if token and len(token) <= MAX_TOKEN_LENGTH else None


def _safe_auth_detail(exc: AuthError) -> str:
    """Only allow known fixed strings to reach a client error response."""
    detail = (exc.detail or "").strip()
    return detail if detail in _SAFE_DETAILS else INVALID_TOKEN_DETAIL


def _unauthorized(detail: str) -> HTTPException:
    """Build a 401; main's handler renders it with the unified ErrorResponse."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _forbidden() -> HTTPException:
    """Build a 403; main's handler renders it with the unified ErrorResponse."""
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ROLE_FORBIDDEN_DETAIL)


async def current_identity(
    authorization: str | None = Header(default=None),
) -> IdentityContext:
    """FastAPI dependency resolving the current caller.

    AUTH_ENABLED=false (the default): return the anonymous context without
    blocking, even if a Bearer header is present. AUTH_ENABLED=true: require a
    well-formed Bearer token and verify it; any failure becomes a unified 401
    whose detail is a fixed string that never contains the token or exception
    text.
    """
    if not settings.auth_enabled:
        return anonymous_identity()
    token = _extract_bearer(authorization)
    if token is None:
        raise _unauthorized(MISSING_BEARER_DETAIL)
    try:
        return verify_bearer_token(token)
    except AuthError as exc:
        raise _unauthorized(_safe_auth_detail(exc)) from None
    except Exception:
        # A verifier bug must fail closed and must not expose its exception text.
        raise _unauthorized(INVALID_TOKEN_DETAIL) from None


def require_roles(
    *roles: str,
) -> Callable[[IdentityContext], Awaitable[IdentityContext]]:
    """Return a dependency requiring one of ``roles`` in the verified context.

    Deny by default: with auth enabled, no matching role means 403. With auth
    disabled this is a documented NO-OP that returns the anonymous context — it
    is not an authorization decision and must not be relied on as one.
    """

    required = tuple(sorted({role.strip().lower() for role in roles if role.strip()}))

    async def _require_roles(
        identity: IdentityContext = Depends(current_identity),
    ) -> IdentityContext:
        if not settings.auth_enabled:
            return identity
        held = {role.strip().lower() for role in identity.roles}
        if not required or held.isdisjoint(required):
            raise _forbidden()
        return identity

    return _require_roles
