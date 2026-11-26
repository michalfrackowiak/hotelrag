"""Opt-in route guard helpers for Phase 4 (ADR-0002/0003 scaffolding).

WHY A MIDDLEWARE MAP: several registered routers mix permissions per endpoint
(e.g. ``/views`` has read, write and share routes; ``/feedback`` has write and
review routes). ``app.include_router(..., dependencies=[...])`` can only attach
ONE dependency to every route of a router, and the parent task may only edit
``main.py`` -- not the individual routers. A tiny ``(method, path) ->
permission`` map consulted by one middleware is therefore the least-churn way
to express the full docs/AUTHORIZATION.md matrix without touching feature
modules. Health, docs, metrics, observability and ``/auth/me`` stay public to
these guards (``/auth/me`` keeps its own identity dependency).

This module is import-time stdlib-only apart from the stdlib-only ``authorization``
and ``tenancy`` helpers, so ``py_compile`` needs no application runtime. No
header, claim or exception value is ever logged or echoed in a client message.
"""

from __future__ import annotations

import re
from typing import Any

import authorization
import tenancy

# Fixed, client-safe details. Neither ever interpolates a claim or header value.
TENANT_UNAVAILABLE_DETAIL = "Tenant scope is unavailable"
CROSS_TENANT_DETAIL = "Cross-tenant access denied"

# Unknown paths under the API prefix deny when authorization is enforced. This
# is a real permission string only so require_permission() can reject it as an
# unallowlisted permission; it can never be held by any role.
DENY_UNKNOWN_PERMISSION = "route:deny"

# Tenant/property claim names accepted from an ALREADY VERIFIED identity.
# A future IdP claim contract can extend these without changing callers.
TENANT_CLAIM_KEYS: tuple[str, ...] = ("tenant_id", "tenant")
PROPERTY_CLAIM_KEYS: tuple[str, ...] = ("property_id", "property")

# Paths exempt from both guards. Health/liveness/docs/metrics/openapi are the
# documented public probes; /auth/me only reports identity and already depends
# on current_identity itself.
_PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/docs",
        "/redoc",
        "/openapi.json",
        "/docs/oauth2-redirect",
        "/metrics",
        "/observability/status",
        "/health",
        "/health/live",
        "/health/ready",
        "/auth/me",
    }
)

# Order matters only for overlapping patterns; all patterns are full-matched.
_RULES: tuple[tuple[str, re.Pattern[str], authorization.Permission], ...] = (
    ("POST", re.compile(r"/analytics"), authorization.Permission.ANALYTICS_READ),
    ("POST", re.compile(r"/compare"), authorization.Permission.COMPARE_READ),
    ("POST", re.compile(r"/ask"), authorization.Permission.ASK_USE),
    ("POST", re.compile(r"/chat-sources"), authorization.Permission.ASK_USE),
    ("POST", re.compile(r"/export"), authorization.Permission.EXPORT_CREATE),
    ("POST", re.compile(r"/imports/preview"), authorization.Permission.IMPORT_CREATE),
    ("POST", re.compile(r"/imports"), authorization.Permission.IMPORT_CREATE),
    ("POST", re.compile(r"/imports/[^/]+/rollback"), authorization.Permission.IMPORT_ROLLBACK),
    ("GET", re.compile(r"/imports"), authorization.Permission.ADMIN_AUDIT),
    ("GET", re.compile(r"/imports/[^/]+"), authorization.Permission.ADMIN_AUDIT),
    ("POST", re.compile(r"/generate-data"), authorization.Permission.DATA_GENERATE),
    ("GET", re.compile(r"/views"), authorization.Permission.VIEWS_READ),
    ("GET", re.compile(r"/views/[^/]+"), authorization.Permission.VIEWS_READ),
    ("POST", re.compile(r"/views"), authorization.Permission.VIEWS_WRITE),
    ("PUT", re.compile(r"/views/[^/]+"), authorization.Permission.VIEWS_WRITE),
    ("POST", re.compile(r"/views/[^/]+/duplicate"), authorization.Permission.VIEWS_WRITE),
    ("PATCH", re.compile(r"/views/[^/]+/share"), authorization.Permission.VIEWS_SHARE),
    ("DELETE", re.compile(r"/views/[^/]+"), authorization.Permission.VIEWS_WRITE),
    ("POST", re.compile(r"/conversations"), authorization.Permission.CONVERSATIONS_WRITE),
    ("GET", re.compile(r"/conversations"), authorization.Permission.CONVERSATIONS_READ),
    ("PATCH", re.compile(r"/conversations/[^/]+"), authorization.Permission.CONVERSATIONS_WRITE),
    ("DELETE", re.compile(r"/conversations"), authorization.Permission.CONVERSATIONS_WRITE),
    ("DELETE", re.compile(r"/conversations/[^/]+"), authorization.Permission.CONVERSATIONS_WRITE),
    ("DELETE", re.compile(r"/sessions/[^/]+"), authorization.Permission.CONVERSATIONS_WRITE),
    ("POST", re.compile(r"/sessions/cleanup"), authorization.Permission.CONVERSATIONS_WRITE),
    ("POST", re.compile(r"/feedback"), authorization.Permission.FEEDBACK_WRITE),
    ("PATCH", re.compile(r"/feedback/[^/]+/redact"), authorization.Permission.FEEDBACK_WRITE),
    ("DELETE", re.compile(r"/feedback/[^/]+"), authorization.Permission.FEEDBACK_WRITE),
    ("GET", re.compile(r"/feedback"), authorization.Permission.FEEDBACK_REVIEW),
    ("GET", re.compile(r"/feedback/summary"), authorization.Permission.FEEDBACK_REVIEW),
)


def relative_path(path: str) -> str:
    """Strip the configured API prefix and normalize a request path."""
    try:
        from config import settings
    except Exception:
        prefix = "/api/v1"
    else:
        prefix = settings.api_prefix
    normalized = (path or "").strip().rstrip("/") or "/"
    trimmed = (prefix or "").rstrip("/")
    if trimmed and (normalized == trimmed or normalized.startswith(trimmed + "/")):
        normalized = normalized[len(trimmed) :] or "/"
    return normalized


def is_public_path(path: str) -> bool:
    """True for documented probes and the identity-reporting endpoint."""
    normalized = relative_path(path)
    return normalized.rstrip("/") in _PUBLIC_PATHS


def permission_for(method: str, path: str) -> str | None:
    """Return the permission required for one request, or ``None`` if public.

    Unrecognized paths under the API prefix yield :data:`DENY_UNKNOWN_PERMISSION`
    so a newly added route is protected by default once the flag is on.
    """
    if is_public_path(path):
        return None
    normalized_method = (method or "").strip().upper()
    relative = relative_path(path)
    for rule_method, pattern, permission in _RULES:
        if rule_method == normalized_method and pattern.fullmatch(relative):
            return permission.value
    if relative.startswith("/"):
        return DENY_UNKNOWN_PERMISSION
    return None


def _claim_value(claims: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    """Return the first bounded string claim, or ``None`` when absent/invalid."""
    for key in keys:
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            text = value.strip()
            # Never truncate a claim into a different scope: overlong values
            # fail closed instead of being silently narrowed.
            return text if len(text) <= tenancy.MAX_IDENTIFIER_LENGTH else None
    return None


async def verified_tenant(request: Any) -> tenancy.TenantContext | None:
    """Resolve the tenant scope from a VERIFIED identity only.

    Returns ``None`` when authentication is off, the token is missing/invalid,
    or no usable tenant claim exists. Callers must fail closed on ``None``; no
    request header is ever consulted here, so a spoofed ``X-Tenant-ID`` cannot
    select a scope.
    """
    try:
        import identity
    except Exception:
        return None
    try:
        context = await identity.current_identity(request.headers.get("authorization"))
    except Exception:
        return None
    if not getattr(context, "authenticated", False):
        return None
    claims = getattr(context, "claims", None)
    if not isinstance(claims, dict):
        return None
    tenant_id = _claim_value(claims, TENANT_CLAIM_KEYS)
    if tenant_id is None:
        return None
    property_id = _claim_value(claims, PROPERTY_CLAIM_KEYS)
    try:
        # Only a verified identity may construct a verified-claim context.
        return tenancy.TenantContext(
            tenant_id,
            property_id,
            source=tenancy.SOURCE_VERIFIED_CLAIM,
        )
    except (ValueError, TypeError):
        return None


def request_tenant(resource: Any, caller: tenancy.TenantContext) -> bool:
    """Check an explicit request-supplied tenant/property against ``caller``.

    When neither tenant header is present the request does not attempt to
    select a resource scope, so there is nothing to compare. When one is
    present, ``resolve_tenant`` normalizes the pair and ``assert_same_tenant``
    denies with ``require_verified=True`` (a header-derived caller could never
    pass). Data-layer scoping remains unwired per ADR-0003; this guard closes
    the explicit cross-tenant selection seam only.
    """
    headers = getattr(resource, "headers", None)
    get_header = getattr(headers, "get", None)
    explicit = callable(get_header) and any(
        get_header(name) is not None
        for name in (tenancy.TENANT_HEADER, tenancy.PROPERTY_HEADER)
    )
    if not explicit:
        return True
    selected = tenancy.resolve_tenant(headers)
    try:
        tenancy.assert_same_tenant(selected, caller, require_verified=True)
    except tenancy.CrossTenantAccessError:
        return False
    return True
