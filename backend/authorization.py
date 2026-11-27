"""Central, deny-by-default authorization layer for Phase 4 P0 (ADR-0002).

STATUS: PROPOSED — the role matrix and the source of role claims still require
human sign-off on ``docs/adr/0002-authorization-and-roles.md``. Nothing in this
module changes a route by itself: the parent application must attach the
dependencies described in ``docs/AUTHORIZATION.md``.

Design rules:

* Standard library only at import time. FastAPI, ``config`` and ``identity``
  are imported lazily inside functions, so ``py_compile`` and pure unit tests
  never need the application runtime.
* Deny by default: an unknown role, an unknown permission, a missing owner or a
  missing caller is denied. Role names are matched exactly (case-insensitively)
  after trimming; separators/prefixes never grant extra permissions.
* When ``AUTH_ENABLED`` is false (the documented local-development default) a
  provisional ``X-User-Role`` header selects the role and a blank header is
  treated as the anonymous viewer. This is NOT authentication and is not safe
  on an untrusted network. It is therefore never consulted while authorization
  enforcement is active: unverified callers are pinned to the viewer role and
  cannot escalate by sending a role header.
* When ``AUTH_ENABLED`` is true, the header is ignored completely and roles
  come only from the verified ``identity.current_identity`` context. If auth is
  enabled but the identity module is unavailable, every request fails closed.
* No header value, claim value, token or exception text is ever logged or
  interpolated into a client-facing error. Denials use one fixed message that
  ``main.py`` renders through the unified ``ErrorResponse`` schema.
"""

from __future__ import annotations

import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# Bound every untrusted header value before it is compared or normalized.
MAX_ROLE_HEADER_LENGTH = 128
MAX_CALLER_LENGTH = 128
MAX_AUTHORIZATION_HEADER_LENGTH = 4096

ANONYMOUS_CALLER = "anonymous"
FORBIDDEN_DETAIL = "Insufficient role for this operation"

# ADR-0001's scaffold/test contexts use the short name "admin"; the roadmap and
# config use "administrator". Only this exact alias is accepted, and only from
# a verified claim or the provisional header (never from a substring).
_ROLE_ALIASES = {"admin": "administrator"}


class Role(StrEnum):
    """The three signed-off-eligible roles from ADR-0002."""

    VIEWER = "viewer"
    ANALYST = "analyst"
    ADMINISTRATOR = "administrator"


class Permission(StrEnum):
    """Closed allowlist of operations that can be gated centrally."""

    ANALYTICS_READ = "analytics:read"
    COMPARE_READ = "compare:read"
    EXPORT_CREATE = "export:create"
    ASK_USE = "ask:use"
    IMPORT_CREATE = "import:create"
    IMPORT_ROLLBACK = "import:rollback"
    DATA_GENERATE = "data:generate"
    VIEWS_READ = "views:read"
    VIEWS_WRITE = "views:write"
    VIEWS_SHARE = "views:share"
    CONVERSATIONS_READ = "conversations:read"
    CONVERSATIONS_WRITE = "conversations:write"
    FEEDBACK_WRITE = "feedback:write"
    FEEDBACK_REVIEW = "feedback:review"
    ADMIN_AUDIT = "admin:audit"


ALL_PERMISSIONS: frozenset[Permission] = frozenset(Permission)

# PROPOSED matrix (deny by default; see docs/AUTHORIZATION.md):
#   viewer       -> read analytics/comparisons, ask, read views, own feedback
#                   and conversations.
#   analyst      -> viewer + exports/imports + create/edit/share saved views;
#                   explicitly NOT rollback, data generation, feedback review
#                   or audit views.
#   administrator-> every allowlisted permission, including object overrides.
_VIEWER_PERMISSIONS: frozenset[Permission] = frozenset(
    {
        Permission.ANALYTICS_READ,
        Permission.COMPARE_READ,
        Permission.ASK_USE,
        Permission.VIEWS_READ,
        Permission.CONVERSATIONS_READ,
        Permission.CONVERSATIONS_WRITE,
        Permission.FEEDBACK_WRITE,
    }
)
_ANALYST_PERMISSIONS: frozenset[Permission] = _VIEWER_PERMISSIONS | frozenset(
    {
        Permission.EXPORT_CREATE,
        Permission.IMPORT_CREATE,
        Permission.VIEWS_WRITE,
        Permission.VIEWS_SHARE,
    }
)
_ROLE_MATRIX: dict[Role, frozenset[Permission]] = {
    Role.VIEWER: _VIEWER_PERMISSIONS,
    Role.ANALYST: _ANALYST_PERMISSIONS,
    Role.ADMINISTRATOR: ALL_PERMISSIONS,
}

_PERMISSION_LOOKUP = {permission.value: permission for permission in Permission}


def _coerce_role(value: object) -> Role | None:
    """Return an exact, normalized role or ``None``; never guess or escalate."""
    if isinstance(value, Role):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_ROLE_HEADER_LENGTH:
        return None
    normalized = _ROLE_ALIASES.get(text.casefold(), text.casefold())
    try:
        return Role(normalized)
    except ValueError:
        return None


def _coerce_permission(value: object) -> Permission | None:
    """Return an allowlisted permission or ``None`` for anything else."""
    if isinstance(value, Permission):
        return value
    if not isinstance(value, str):
        return None
    return _PERMISSION_LOOKUP.get(value.strip().casefold())


def _normalize_caller(value: object) -> str | None:
    """Trim and bound an owner/caller key; blank means 'unknown' (deny)."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or len(normalized) > MAX_CALLER_LENGTH:
        return None
    return normalized


def permissions_for(role: Role | str | None) -> frozenset[Permission]:
    """Return the immutable permission set for ``role`` (empty if unknown)."""
    coerced = _coerce_role(role)
    if coerced is None:
        return frozenset()
    return _ROLE_MATRIX.get(coerced, frozenset())


def has_permission(role: Role | str | None, permission: Permission | str) -> bool:
    """Return True only for an allowlisted permission held by a known role."""
    required = _coerce_permission(permission)
    if required is None:
        return False
    return required in permissions_for(role)


def enforce(
    role: Role | str | None,
    permission: Permission | str | None,
    resource_owner: str | None = None,
    caller_id: str | None = None,
) -> bool:
    """Pure, side-effect-free authorization decision for an object request.

    ``permission=None`` means "ownership check only". When ``resource_owner``
    is omitted (``None``) no object-level restriction applies. When it is
    supplied, only the owner or an administrator may proceed, and ``caller_id``
    must be present and match exactly; a missing/blank owner or caller denies.
    A permission that is not held always denies, including for administrators.
    The function never raises, logs, or returns anything other than a bool.
    """
    coerced_role = _coerce_role(role)
    if coerced_role is None:
        return False
    if permission is None:
        # Ownership-only mode still requires an object to check; without one
        # there is no decision to make, so deny rather than allow implicitly.
        if resource_owner is None:
            return False
    elif not has_permission(coerced_role, permission):
        return False
    if resource_owner is None:
        return True
    owner = _normalize_caller(resource_owner)
    caller = _normalize_caller(caller_id)
    if owner is None or caller is None:
        return False
    if coerced_role is Role.ADMINISTRATOR:
        return True
    return hmac.compare_digest(owner.encode("utf-8"), caller.encode("utf-8"))


@dataclass(frozen=True)
class Principal:
    """The decision inputs for one request: role, caller key, auth state."""

    role: Role | None
    caller_id: str = ANONYMOUS_CALLER
    authenticated: bool = False


def _forbidden() -> Exception:
    """Build a fixed 403; ``main.py`` renders it as ``code=forbidden``."""
    from fastapi import HTTPException, status

    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)


def _late_auth_modules() -> tuple[Any | None, Any | None]:
    """Return ``(settings, identity)`` when importable; never expose errors."""
    settings: Any | None = None
    try:
        from config import settings as config_settings

        settings = config_settings
    except Exception:  # noqa: BLE001 - a broken config must fail closed silently
        settings = None
    identity: Any | None = None
    try:
        import identity as identity_module

        identity = identity_module
    except Exception:  # noqa: BLE001 - never log an import/exception string
        identity = None
    return settings, identity


def _role_from_claims(raw_roles: object) -> Role | None:
    """Pick the highest recognized role from verified claims; fail closed."""
    if isinstance(raw_roles, str):
        candidates: tuple[object, ...] = (raw_roles,)
    elif isinstance(raw_roles, (list, tuple, set, frozenset)):
        candidates = tuple(raw_roles)
    else:
        return None
    best: Role | None = None
    for candidate in candidates:
        role = _coerce_role(candidate)
        if role is None:
            continue
        if role is Role.ADMINISTRATOR:
            return role
        if role is Role.ANALYST or best is None:
            best = role
    return best


_principal_dependency: Callable[..., Awaitable[Principal]] | None = None


def current_principal() -> Callable[..., Awaitable[Principal]]:
    """Return the cached FastAPI dependency that resolves the caller.

    Call it once where routes are declared::

        principal_dep = current_principal()

    FastAPI caches sub-dependencies by callable identity, so reusing this
    dependency avoids resolving the same headers twice per request.
    """
    global _principal_dependency
    if _principal_dependency is not None:
        return _principal_dependency

    from fastapi import Header
    from starlette.exceptions import HTTPException as StarletteHTTPException

    # Lengths are checked internally, not with Header(max_length=...): an
    # overlong value must produce the same fixed 403, never a 422 whose default
    # error body could echo the submitted header value.
    async def _resolve_principal(
        x_user_role: str | None = Header(default=None, alias="X-User-Role"),
        x_user_id: str | None = Header(default=None, alias="X-User-ID"),
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> Principal:
        settings, identity = _late_auth_modules()
        auth_enabled = (
            bool(getattr(settings, "auth_enabled", False)) if settings is not None else False
        )
        enforcement_active = (
            bool(getattr(settings, "authorization_enforced", False))
            if settings is not None
            else False
        )

        if not auth_enabled:
            if enforcement_active:
                # Both headers are client-controlled. Never read X-User-Role (or
                # X-User-ID) while permissions are enforced without a verified
                # identity: pin the caller to the viewer role/anonymous id so no
                # admin/export/rollback permission can be gained by spoofing a
                # header. Startup rejects this flag combination; this branch is
                # defense in depth for in-process flag changes.
                return Principal(
                    role=Role.VIEWER,
                    caller_id=ANONYMOUS_CALLER,
                    authenticated=False,
                )
            # PROVISIONAL mode (enforcement off): anonymous callers are viewers,
            # and a valid X-User-Role value may select another role. A present
            # but invalid header denies instead of silently granting the viewer
            # default.
            if x_user_role is None:
                role: Role | None = Role.VIEWER
            else:
                # A present-but-blank/overlong header is invalid and denies;
                # only an ABSENT header falls back to the viewer default.
                role = _coerce_role(x_user_role if isinstance(x_user_role, str) else "")
            return Principal(
                role=role,
                caller_id=_normalize_caller(x_user_id) or ANONYMOUS_CALLER,
                authenticated=False,
            )

        # Enabled mode: the client-supplied role header is ignored entirely.
        if identity is None:
            raise _forbidden()
        try:
            context = await identity.current_identity(authorization)
        except StarletteHTTPException:
            # identity's unified 401 (missing/invalid token) stays a 401.
            raise
        except Exception:
            # A verifier bug fails closed; its exception text is never echoed.
            raise _forbidden() from None

        if not getattr(context, "authenticated", False):
            raise _forbidden()
        role = _role_from_claims(getattr(context, "roles", ()))
        subject = _normalize_caller(getattr(context, "subject", None))
        if role is None or subject is None:
            raise _forbidden()
        return Principal(role=role, caller_id=subject, authenticated=True)

    _principal_dependency = _resolve_principal
    return _resolve_principal


def require_permission(permission: Permission | str) -> Callable[..., Awaitable[Role]]:
    """Return a FastAPI dependency requiring ``permission``.

    Allow: resolve the principal and return its role. Deny: a fixed 403 that
    ``main.py`` renders through ``ErrorResponse``. An unknown permission string
    always denies. Authentication failures from ``identity`` keep their 401.
    """
    from fastapi import Depends

    required = _coerce_permission(permission)
    principal_dep = current_principal()

    async def _require_permission(
        principal: Principal = Depends(principal_dep),
    ) -> Role:
        if (
            required is None
            or principal.role is None
            or not has_permission(principal.role, required)
        ):
            raise _forbidden()
        return principal.role

    return _require_permission
