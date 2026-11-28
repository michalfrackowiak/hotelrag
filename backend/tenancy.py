"""Tenant/property scoping seams for Phase 4 P0 (ADR-0003, proposed).

STATUS: SUPPORT HELPERS ONLY — THIS MODULE DOES NOT DELIVER ISOLATION.

The current deployment is effectively single-tenant: the booking table has no
tenant columns, repository reads apply only ``AnalyticsFilters``, the FAISS
index is shared, and the owner keys used by the cache, conversations, saved
views and feedback come from the client-supplied ``X-User-ID`` header. The
helpers here make those seams explicit so the parent can wire verified identity
later without a rewrite. ADR-0003 decided single-tenant v1 and multi-tenancy is
out of scope; until a superseding decision and every call site is wired, full
multi-tenant isolation is NOT delivered; see
``docs/TENANT_ISOLATION.md``.

Safety rules:

* This module is stdlib-only. FastAPI, SQLAlchemy, Pandas and application
  settings are never imported here. ``scope_filters`` lazily imports the
  Pydantic filter model so this module stays importable in minimal environments.
* Header values are NEVER logged, echoed in exceptions, or embedded in cache
  keys. Validation errors use fixed messages with no raw value.
* Missing, blank or invalid headers collapse to the provisional ``TENANT_ID``
  in compatibility mode. That default is NOT a security boundary.
* ``scope_filters`` never silently claims a scope it could not attach: it
  returns a :class:`ScopeResult` that reports unsupported fields and the
  downstream layers left unscoped. Callers must check ``result.complete``.
* ``assert_same_tenant`` denies when either side is unknown or malformed.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

TENANT_HEADER = "X-Tenant-ID"
PROPERTY_HEADER = "X-Property-ID"

# Provisional single-tenant compatibility default. Every row written before a
# tenant-aware migration is assumed to belong to this scope. It is NOT real
# isolation: any client can send this value, and no identity check is performed.
TENANT_ID = "default"

SOURCE_HEADER = "header"
SOURCE_VERIFIED_CLAIM = "verified_claim"
TENANT_SOURCES: tuple[str, ...] = (SOURCE_HEADER, SOURCE_VERIFIED_CLAIM)

MAX_IDENTIFIER_LENGTH = 64
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

# Layer names are shared by ScopeResult and tenant_scope_report().
LAYER_DATABASE = "database_queries"
LAYER_CACHE = "cache_keys"
LAYER_FAISS_DOCUMENTS = "faiss_index_documents"
LAYER_CONVERSATIONS = "conversations"
LAYER_EXPORTS = "exports"
LAYER_SAVED_VIEWS = "saved_views"
LAYER_FEEDBACK = "feedback"

# Layers that derive their scope from AnalyticsFilters. If the filter schema
# cannot carry tenant fields, all of these are left unscoped.
_FILTER_CONSUMERS: tuple[str, ...] = (
    LAYER_DATABASE,
    LAYER_FAISS_DOCUMENTS,
    LAYER_EXPORTS,
    LAYER_SAVED_VIEWS,
)

_TENANT_FIELD = "tenant_id"
_PROPERTY_FIELD = "property_id"

SCOPE_ENFORCED = "ENFORCED"
SCOPE_PARTIAL = "PARTIAL"
SCOPE_NONE = "NOT IMPLEMENTED"

_DENIED_DETAIL = "Cross-tenant access denied"


def _normalize_identifier(value: object, field: str) -> str:
    """Return a bounded slug with no path separators, or raise ``ValueError``.

    Error messages are fixed per field so an invalid header value can never
    reach a log line or an exception string. ``.`` and ``..`` are rejected even
    though the slug pattern would otherwise allow them, because tenant ids may
    later be used as index directory names.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    text = value.strip()
    if not text or len(text) > MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} must be 1 to {MAX_IDENTIFIER_LENGTH} characters")
    if "/" in text or "\\" in text or text in {".", ".."}:
        raise ValueError(f"{field} must not contain path separators")
    if not _SLUG_RE.fullmatch(text):
        raise ValueError(f"{field} must contain only safe identifier characters")
    return text


@dataclass(frozen=True)
class TenantContext:
    """Validated tenant/property scope for one operation.

    ``source`` records trust, not permission: ``header`` is client-supplied and
    provisional; ``verified_claim`` must only be constructed by a trusted
    identity layer after ADR-0001 verification. A property id narrows the scope
    within the tenant and is optional.
    """

    tenant_id: str
    property_id: str | None = None
    source: str = SOURCE_HEADER

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", _normalize_identifier(self.tenant_id, "tenant_id"))
        if self.property_id is not None:
            object.__setattr__(
                self,
                "property_id",
                _normalize_identifier(self.property_id, "property_id"),
            )
        if not isinstance(self.source, str) or self.source not in TENANT_SOURCES:
            raise ValueError("source must be 'header' or 'verified_claim'")

    def to_dict(self) -> dict[str, str | None]:
        """Return a copy-safe mapping for downstream scopes; no raw header is held."""
        return {
            "tenant_id": self.tenant_id,
            "property_id": self.property_id,
            "source": self.source,
        }


def _default_tenant() -> TenantContext:
    """Return the provisional compatibility scope (never a verified identity)."""
    return TenantContext(TENANT_ID, source=SOURCE_HEADER)


def _header_value(headers: object, name: str) -> str | None:
    """Case-insensitive header lookup; non-string values are treated as absent."""
    if headers is None:
        return None
    try:
        items = list(cast(Any, headers).items())
    except (AttributeError, TypeError):
        return None
    target = name.lower()
    for key, value in items:
        if isinstance(key, str) and key.lower() == target:
            return value if isinstance(value, str) else None
    return None


def resolve_tenant(headers: object = None) -> TenantContext:
    """Resolve a :class:`TenantContext` from request headers.

    ``X-Tenant-ID`` and ``X-Property-ID`` are PROVISIONAL, client-supplied and
    spoofable. Missing, blank or invalid values fall back to ``TENANT_ID`` in
    compatibility mode; a bad property header invalidates the whole pair.
    Nothing about the value is logged. The returned ``source`` is always
    ``header``: only a verified identity layer may construct a verified-claim
    context. Callers must not treat this result as an authorization decision.
    """
    tenant_value = _header_value(headers, TENANT_HEADER)
    property_value = _header_value(headers, PROPERTY_HEADER)
    if property_value is not None and not property_value.strip():
        property_value = None
    if tenant_value is None:
        return _default_tenant()
    try:
        return TenantContext(
            tenant_id=tenant_value,
            property_id=property_value,
            source=SOURCE_HEADER,
        )
    except (ValueError, TypeError):
        return _default_tenant()


@dataclass(frozen=True)
class ScopeResult:
    """Outcome of :func:`scope_filters`, explicit about what was NOT scoped."""

    filters: Any
    tenant: TenantContext
    applied_fields: tuple[str, ...] = ()
    unsupported_fields: tuple[str, ...] = ()
    consumer_layers_unscoped: tuple[str, ...] = ()
    reason: str = ""

    @property
    def complete(self) -> bool:
        """True only when both tenant and property scope were attached."""
        return not self.unsupported_fields and bool(self.applied_fields)

    def describe(self) -> dict[str, object]:
        """Return log-safe scope metadata (no filter or header values)."""
        return {
            "tenant_id": self.tenant.tenant_id,
            "property_id": self.tenant.property_id,
            "applied_fields": list(self.applied_fields),
            "unsupported_fields": list(self.unsupported_fields),
            "consumer_layers_unscoped": list(self.consumer_layers_unscoped),
            "complete": self.complete,
        }


def _copy_filters(filters: Any) -> Any:
    """Deep-copy a Pydantic-like model without importing Pydantic here."""
    if filters is None:
        return None
    copier = getattr(filters, "model_copy", None)
    if callable(copier):
        return copier(deep=True)
    return copy.deepcopy(filters)


def scope_filters(filters: Any, tenant: TenantContext) -> ScopeResult:
    """Attach tenant/property scope to a copy of ``AnalyticsFilters``.

    The current schema has no tenant fields, so the result reports both fields
    as unsupported and lists the filter-consuming layers that remain unscoped.
    Callers in a multi-tenant deployment MUST check ``result.complete`` and
    fail closed instead of proceeding with an unscoped filter set. If the schema
    is later extended, tenant values are always overwritten server-side from
    ``tenant``; client-supplied tenant fields are never trusted.
    """
    if not isinstance(tenant, TenantContext):
        raise TypeError("tenant must be a TenantContext")

    try:
        from schemas import AnalyticsFilters
    except Exception:
        return ScopeResult(
            filters=_copy_filters(filters),
            tenant=tenant,
            unsupported_fields=(_TENANT_FIELD, _PROPERTY_FIELD),
            consumer_layers_unscoped=_FILTER_CONSUMERS,
            reason="AnalyticsFilters could not be imported; no scope was attached",
        )

    fields = getattr(AnalyticsFilters, "model_fields", None)
    if not isinstance(fields, Mapping):
        fields = {}
    has_tenant = _TENANT_FIELD in fields
    has_property = _PROPERTY_FIELD in fields

    base = filters
    if base is None and (has_tenant or has_property):
        try:
            base = AnalyticsFilters()
        except Exception:
            base = None
    scoped = _copy_filters(base)

    applied: list[str] = []
    unsupported: list[str] = []
    if has_tenant and scoped is not None:
        setattr(scoped, _TENANT_FIELD, tenant.tenant_id)
        applied.append(_TENANT_FIELD)
    else:
        unsupported.append(_TENANT_FIELD)
    if has_property and scoped is not None:
        setattr(scoped, _PROPERTY_FIELD, tenant.property_id)
        applied.append(_PROPERTY_FIELD)
    else:
        unsupported.append(_PROPERTY_FIELD)

    complete = not unsupported
    return ScopeResult(
        filters=scoped,
        tenant=tenant,
        applied_fields=tuple(applied),
        unsupported_fields=tuple(unsupported),
        consumer_layers_unscoped=() if complete else _FILTER_CONSUMERS,
        reason=(
            "tenant scope attached to AnalyticsFilters"
            if complete
            else "AnalyticsFilters lacks tenant fields; callers must fail closed "
            "in multi-tenant mode instead of using an unscoped filter set"
        ),
    )


def scope_cache_key(base_key: str, tenant: TenantContext) -> str:
    """Return an opaque, tenant-scoped derivative of an existing cache key.

    The raw tenant and property ids are never embedded in the key: only a
    SHA-256 digest is appended, so a log line cannot reveal a tenant value.
    Identical scopes share a key; different tenants or properties never do.
    ``source`` is deliberately excluded: header and verified-claim contexts for
    the same tenant must address the same data, while authorization must be
    enforced separately by :func:`assert_same_tenant` and the caller.
    """
    if not isinstance(base_key, str):
        raise TypeError("base_key must be a string")
    if not isinstance(tenant, TenantContext):
        raise TypeError("tenant must be a TenantContext")
    preimage = "\0".join(("tenant-v1", base_key, tenant.tenant_id, tenant.property_id or ""))
    digest = hashlib.sha256(preimage.encode("utf-8")).hexdigest()
    return f"{base_key}@tenant-v1:{digest}"


class CrossTenantAccessError(PermissionError):
    """Raised when a resource's tenant/property does not match the caller."""


def _coerce_tenant(value: object) -> TenantContext | None:
    """Normalize a resource owner without trusting its source claim."""
    if isinstance(value, TenantContext):
        return value
    if isinstance(value, str):
        try:
            return TenantContext(value)
        except ValueError:
            return None
    if isinstance(value, Mapping):
        tenant_id = value.get(_TENANT_FIELD)
        property_id = value.get(_PROPERTY_FIELD)
    else:
        tenant_id = getattr(value, _TENANT_FIELD, None)
        property_id = getattr(value, _PROPERTY_FIELD, None)
    if not isinstance(tenant_id, str):
        return None
    try:
        return TenantContext(tenant_id, property_id, source=SOURCE_HEADER)
    except ValueError:
        return None


def assert_same_tenant(
    resource_tenant: object,
    caller: object,
    *,
    require_verified: bool = False,
) -> None:
    """Deny access unless tenant AND property match exactly.

    Unknown, malformed or missing owners are denied. ``require_verified=True``
    additionally rejects header-derived callers so a multi-tenant deployment
    cannot mistake a spoofable header for a verified claim. Property-wide or
    cross-property access must be a separate, explicitly authorized path, never
    an implicit fallthrough of this check.
    """
    caller_context = _coerce_tenant(caller)
    resource_context = _coerce_tenant(resource_tenant)
    if caller_context is None or resource_context is None:
        raise CrossTenantAccessError(_DENIED_DETAIL)
    if require_verified and caller_context.source != SOURCE_VERIFIED_CLAIM:
        raise CrossTenantAccessError(_DENIED_DETAIL)
    if (
        caller_context.tenant_id,
        caller_context.property_id,
    ) != (
        resource_context.tenant_id,
        resource_context.property_id,
    ):
        raise CrossTenantAccessError(_DENIED_DETAIL)


# Factual snapshot of the repository as of 2026-11-26. Every status below must
# match the source code, not a target design; tests/test_tenancy.py re-derives
# these statuses from the files themselves and fails if this table drifts.
_TENANT_LAYER_STATUS: dict[str, str] = {
    LAYER_DATABASE: SCOPE_PARTIAL,
    LAYER_CACHE: SCOPE_PARTIAL,
    LAYER_FAISS_DOCUMENTS: SCOPE_NONE,
    LAYER_CONVERSATIONS: SCOPE_PARTIAL,
    LAYER_EXPORTS: SCOPE_NONE,
    LAYER_SAVED_VIEWS: SCOPE_PARTIAL,
    LAYER_FEEDBACK: SCOPE_PARTIAL,
}

_TENANT_LAYER_EVIDENCE: dict[str, str] = {
    LAYER_DATABASE: (
        "backend/repository.py apply_filters_to_select() applies only "
        "AnalyticsFilters predicates; backend/models.py now maps the nullable "
        "tenant_id/property_id schema-prep columns from migration 0004, but no "
        "repository query is tenant-scoped (single-tenant v1, D3)."
    ),
    LAYER_CACHE: (
        "backend/cache.py build_key() hashes a normalized X-User-ID header "
        "scope, which is client-supplied and defaults to anonymous; no tenant "
        "header or verified claim is wired."
    ),
    LAYER_FAISS_DOCUMENTS: (
        "backend/rag.py build_insight_texts() metadata carries provenance only; "
        "one shared index is searched with no tenant metadata filter or "
        "per-tenant index."
    ),
    LAYER_CONVERSATIONS: (
        "backend/sessions.py owner_from_header() gives a provisional X-User-ID "
        "owner check in get_history()/management endpoints, but the /ask path "
        "and delete_session() are unscoped and there is no tenant key."
    ),
    LAYER_EXPORTS: (
        "backend/export.py export_report() takes no tenant context; rows come "
        "from the unscoped repository read and provenance carries no tenant."
    ),
    LAYER_SAVED_VIEWS: (
        "backend/views.py _visible() allows an owner's own plus shared views by "
        "provisional X-User-ID; there is no tenant key, so sharing crosses "
        "tenant boundaries."
    ),
    LAYER_FEEDBACK: (
        "backend/feedback.py gates delete/redact on a salted X-User-ID audit "
        "hash, but list_review()/summary() return all records and no tenant "
        "field exists."
    ),
}


def tenant_scope_report() -> dict[str, dict[str, str]]:
    """Return the current, factual scoping status of each surfaced layer.

    ``ENFORCED`` means a verified tenant/property predicate is applied in code
    today; ``PARTIAL`` means only a provisional owner key exists; ``NOT
    IMPLEMENTED`` means no scoping code exists at all. No layer is reported as
    enforced while ADR-0003 is unsigned. The ground-truth tests verify these
    claims against the referenced source files, so this table must be updated
    in the same change that wires a layer.
    """
    return {
        layer: {
            "status": status,
            "evidence": _TENANT_LAYER_EVIDENCE[layer],
            "blocked_by": (
                "ADR-0003 accepted single-tenant v1 (D3); multi-tenancy needs a "
                "superseding ADR and call-site wiring"
            ),
        }
        for layer, status in _TENANT_LAYER_STATUS.items()
    }
