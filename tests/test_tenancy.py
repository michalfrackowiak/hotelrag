"""Hermetic tests for the tenant-isolation seams in ``backend/tenancy.py``.

No database, network, Ollama, FAISS, FastAPI request or custom pytest marker is
used. The filter-schema tests install a tiny stdlib-only stand-in module so the
supported and unsupported schema paths are both exercised without Pydantic.
The report tests read the referenced backend sources directly: they are a
ground-truth check that ``tenant_scope_report()`` still describes the code.
"""

import copy
import logging
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest
import tenancy

_REPO_ROOT = Path(__file__).resolve().parent.parent


# --- Helpers -----------------------------------------------------------------


class _FakeFilters:
    """Minimal Pydantic-like filter model used via ``sys.modules`` replacement."""

    model_fields: dict[str, object] = {}

    def __init__(self, **values: object) -> None:
        self.__dict__.update(values)

    def model_copy(self, *, deep: bool = False) -> "_FakeFilters":
        return copy.deepcopy(self) if deep else copy.copy(self)

    def model_dump(self) -> dict[str, object]:
        return dict(self.__dict__)


@pytest.fixture
def fake_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[bool], type[_FakeFilters]]:
    """Install a fake ``schemas`` module with or without tenant fields."""

    def _install(*, with_tenant_fields: bool) -> type[_FakeFilters]:
        fields: dict[str, object] = {"hotel": None, "country": None}
        if with_tenant_fields:
            fields.update({"tenant_id": None, "property_id": None})
        cls = type("AnalyticsFilters", (_FakeFilters,), {"model_fields": fields})
        module = types.ModuleType("schemas")
        module.AnalyticsFilters = cls  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "schemas", module)
        return cls

    return _install


def _source(relative_path: str) -> str:
    """Read a repo source file verbatim for the ground-truth checks."""
    return (_REPO_ROOT / relative_path).read_text(encoding="utf-8")


# --- Tenant resolution and validation ---------------------------------------


def test_header_constants_and_provisional_default_mode() -> None:
    assert tenancy.TENANT_HEADER == "X-Tenant-ID"
    assert tenancy.PROPERTY_HEADER == "X-Property-ID"
    assert tenancy.TENANT_ID == "default"

    for headers in (None, {}, {"x-tenant-id": "  "}, {tenancy.TENANT_HEADER: ""}):
        context = tenancy.resolve_tenant(headers)
        assert context.tenant_id == tenancy.TENANT_ID
        assert context.property_id is None
        assert context.source == tenancy.SOURCE_HEADER


def test_valid_headers_are_case_insensitive_and_trimmed() -> None:
    context = tenancy.resolve_tenant(
        {"x-tenant-id": "  acme-group  ", "x-property-id": " hotel_1 "}
    )
    assert context.tenant_id == "acme-group"
    assert context.property_id == "hotel_1"
    assert context.source == tenancy.SOURCE_HEADER

    without_property = tenancy.resolve_tenant(
        {tenancy.TENANT_HEADER: "acme", tenancy.PROPERTY_HEADER: "   "}
    )
    assert without_property.tenant_id == "acme"
    assert without_property.property_id is None


def test_invalid_headers_fall_back_without_logging(caplog: pytest.LogCaptureFixture) -> None:
    bad_values = (
        "../etc",
        "acme/hotel",
        "acme\\hotel",
        "..",
        ".",
        "a" * 65,
        "has space",
        "a?b",
    )
    with caplog.at_level(logging.DEBUG):
        for value in bad_values:
            context = tenancy.resolve_tenant({tenancy.TENANT_HEADER: value})
            assert context.tenant_id == tenancy.TENANT_ID
        # An invalid property header invalidates the whole pair.
        context = tenancy.resolve_tenant(
            {tenancy.TENANT_HEADER: "acme", tenancy.PROPERTY_HEADER: "bad/value"}
        )
        assert context.tenant_id == tenancy.TENANT_ID
        assert context.property_id is None

    assert caplog.records == []
    for value in bad_values:
        assert value not in caplog.text


def test_tenant_context_validates_slugs_and_sources() -> None:
    context = tenancy.TenantContext(
        "acme.hotels:eu-1", "prop_2", source=tenancy.SOURCE_VERIFIED_CLAIM
    )
    assert context.tenant_id == "acme.hotels:eu-1"
    assert context.property_id == "prop_2"
    assert context.source == "verified_claim"
    assert context.to_dict() == {
        "tenant_id": "acme.hotels:eu-1",
        "property_id": "prop_2",
        "source": "verified_claim",
    }

    for bad in ("", " ", "/", "a/b", "a\\b", "..", ".", "a" * 65, "a b", "a?b"):
        with pytest.raises(ValueError):
            tenancy.TenantContext(bad)
    with pytest.raises(ValueError):
        tenancy.TenantContext("acme", "bad/property")
    with pytest.raises(ValueError):
        tenancy.TenantContext("acme", None, "trusted-by-client")


# --- Cache key scoping -------------------------------------------------------


def test_scope_cache_key_is_stable_opaque_and_tenant_specific() -> None:
    base_key = "analytics:deadbeef"
    alice_property_one = tenancy.TenantContext("acme", "p1")
    same_scope_verified = tenancy.TenantContext("acme", "p1", source=tenancy.SOURCE_VERIFIED_CLAIM)
    alice_property_two = tenancy.TenantContext("acme", "p2")
    other_tenant = tenancy.TenantContext("other", "p1")

    key = tenancy.scope_cache_key(base_key, alice_property_one)
    assert key == tenancy.scope_cache_key(base_key, same_scope_verified)
    assert key != tenancy.scope_cache_key(base_key, alice_property_two)
    assert key != tenancy.scope_cache_key(base_key, other_tenant)
    assert key.startswith(base_key)
    assert "acme" not in key and "p1" not in key and "other" not in key
    assert tenancy.scope_cache_key("other:key", alice_property_one) != key

    with pytest.raises(TypeError):
        tenancy.scope_cache_key(base_key, "acme")
    with pytest.raises(TypeError):
        tenancy.scope_cache_key(None, alice_property_one)  # type: ignore[arg-type]


# --- Cross-tenant denial -----------------------------------------------------


def test_assert_same_tenant_allows_matching_scope_only() -> None:
    caller = tenancy.TenantContext("acme", "p1", source=tenancy.SOURCE_VERIFIED_CLAIM)
    resource = {"tenant_id": "acme", "property_id": "p1"}
    assert tenancy.assert_same_tenant(resource, caller) is None

    for foreign in (
        {"tenant_id": "other", "property_id": "p1"},
        {"tenant_id": "acme", "property_id": "p2"},
        {"tenant_id": "acme"},
        None,
        {"tenant_id": "bad/tenant"},
    ):
        with pytest.raises(tenancy.CrossTenantAccessError):
            tenancy.assert_same_tenant(foreign, caller)


def test_assert_same_tenant_denies_unknown_callers_and_unverified_headers() -> None:
    resource = tenancy.TenantContext("acme", "p1")
    header_caller = tenancy.TenantContext("acme", "p1", source=tenancy.SOURCE_HEADER)
    verified_caller = tenancy.TenantContext("acme", "p1", source=tenancy.SOURCE_VERIFIED_CLAIM)

    assert tenancy.assert_same_tenant(resource, header_caller) is None
    with pytest.raises(tenancy.CrossTenantAccessError):
        tenancy.assert_same_tenant(resource, header_caller, require_verified=True)
    assert tenancy.assert_same_tenant(resource, verified_caller, require_verified=True) is None
    for unknown_caller in (None, "bad/tenant", {}):
        with pytest.raises(tenancy.CrossTenantAccessError):
            tenancy.assert_same_tenant(resource, unknown_caller)


# --- Filter scoping and unsupported-layer reporting --------------------------


def test_scope_filters_attaches_scope_to_a_copy(fake_schema: Callable) -> None:
    cls = fake_schema(with_tenant_fields=True)
    tenant = tenancy.TenantContext("acme", "p1", source=tenancy.SOURCE_VERIFIED_CLAIM)
    original = cls(hotel="City Hotel")

    result = tenancy.scope_filters(original, tenant)
    assert result.complete is True
    assert result.applied_fields == ("tenant_id", "property_id")
    assert result.unsupported_fields == ()
    assert result.consumer_layers_unscoped == ()
    assert result.filters is not original
    assert result.filters.tenant_id == "acme"
    assert result.filters.property_id == "p1"
    assert result.filters.hotel == "City Hotel"
    assert not hasattr(original, "tenant_id")
    assert result.describe()["complete"] is True


def test_scope_filters_reports_unsupported_fields_and_layers(
    fake_schema: Callable,
) -> None:
    cls = fake_schema(with_tenant_fields=False)
    tenant = tenancy.TenantContext("acme", "p1")
    original = cls(hotel="City Hotel")

    result = tenancy.scope_filters(original, tenant)
    assert result.complete is False
    assert result.applied_fields == ()
    assert result.unsupported_fields == ("tenant_id", "property_id")
    assert tenancy.LAYER_DATABASE in result.consumer_layers_unscoped
    assert tenancy.LAYER_EXPORTS in result.consumer_layers_unscoped
    assert tenancy.LAYER_SAVED_VIEWS in result.consumer_layers_unscoped
    assert "fail closed" in result.reason
    assert not hasattr(result.filters, "tenant_id")
    assert result.filters.hotel == "City Hotel"


def test_scope_filters_handles_missing_filters(fake_schema: Callable) -> None:
    tenant = tenancy.TenantContext("acme", None)

    fake_schema(with_tenant_fields=True)
    result = tenancy.scope_filters(None, tenant)
    assert result.filters is not None
    assert result.filters.tenant_id == "acme"
    assert result.filters.property_id is None
    assert result.complete is True

    # A fresh module replaces the schema and therefore its field set.
    unsupported = fake_schema(with_tenant_fields=False)
    result = tenancy.scope_filters(None, tenant)
    assert unsupported is not None  # fixture installed the alternate schema
    assert result.filters is None
    assert result.complete is False
    assert result.unsupported_fields == ("tenant_id", "property_id")

    with pytest.raises(TypeError):
        tenancy.scope_filters(None, "acme")


def test_current_filter_schema_has_no_tenant_fields() -> None:
    """Ground truth for why ScopeResult reports unsupported today."""
    schemas_source = _source("backend/schemas.py")
    assert "tenant_id" not in schemas_source
    assert "property_id" not in schemas_source


# --- Ground-truth check of tenant_scope_report() -----------------------------


_LAYER_FILES: dict[str, tuple[str, ...]] = {
    tenancy.LAYER_DATABASE: ("backend/repository.py", "backend/models.py"),
    tenancy.LAYER_CACHE: ("backend/cache.py",),
    tenancy.LAYER_FAISS_DOCUMENTS: ("backend/rag.py",),
    tenancy.LAYER_CONVERSATIONS: ("backend/sessions.py",),
    tenancy.LAYER_EXPORTS: ("backend/export.py",),
    tenancy.LAYER_SAVED_VIEWS: ("backend/views.py",),
    tenancy.LAYER_FEEDBACK: ("backend/feedback.py",),
}

# Each evidence string must name a symbol that really exists in its layer.
_LAYER_EVIDENCE_SYMBOLS: dict[str, tuple[str, str]] = {
    tenancy.LAYER_DATABASE: ("apply_filters_to_select", "backend/repository.py"),
    tenancy.LAYER_CACHE: ("build_key", "backend/cache.py"),
    tenancy.LAYER_FAISS_DOCUMENTS: ("build_insight_texts", "backend/rag.py"),
    tenancy.LAYER_CONVERSATIONS: ("get_history", "backend/sessions.py"),
    tenancy.LAYER_EXPORTS: ("export_report", "backend/export.py"),
    tenancy.LAYER_SAVED_VIEWS: ("_visible", "backend/views.py"),
    tenancy.LAYER_FEEDBACK: ("list_review", "backend/feedback.py"),
}


def _derived_status(layer: str) -> str:
    """Derive a status from current source markers, independently of the report."""
    sources = {path: _source(path) for path in _LAYER_FILES[layer]}
    joined = "\n".join(sources.values())

    if layer == tenancy.LAYER_DATABASE:
        repository_has_scope = "tenant_id" in sources["backend/repository.py"]
        model_has_scope = "tenant_id" in sources["backend/models.py"]
        if repository_has_scope and model_has_scope:
            return tenancy.SCOPE_ENFORCED
        if repository_has_scope or model_has_scope:
            return tenancy.SCOPE_PARTIAL
        return tenancy.SCOPE_NONE

    if tenancy.TENANT_HEADER in joined:
        return tenancy.SCOPE_ENFORCED
    if layer == tenancy.LAYER_FAISS_DOCUMENTS:
        # X-User-ID in rag.py is a quota caller, not a retrieval scope.
        return tenancy.SCOPE_PARTIAL if "tenant_id" in joined else tenancy.SCOPE_NONE
    if "X-User-ID" in joined or "tenant_id" in joined:
        return tenancy.SCOPE_PARTIAL
    return tenancy.SCOPE_NONE


def test_tenant_scope_report_matches_current_code_facts() -> None:
    report = tenancy.tenant_scope_report()
    assert set(report) == set(_LAYER_FILES)
    for layer, entry in report.items():
        assert entry["status"] == _derived_status(layer), layer
    # No layer may be claimed as enforced under the single-tenant v1 decision (D3).
    assert all(entry["status"] != tenancy.SCOPE_ENFORCED for entry in report.values())
    # Schema-prep columns exist in the model, but no query is scoped (PARTIAL).
    assert report[tenancy.LAYER_DATABASE]["status"] == tenancy.SCOPE_PARTIAL
    assert report[tenancy.LAYER_CACHE]["status"] == tenancy.SCOPE_PARTIAL
    assert report[tenancy.LAYER_FAISS_DOCUMENTS]["status"] == tenancy.SCOPE_NONE
    assert report[tenancy.LAYER_CONVERSATIONS]["status"] == tenancy.SCOPE_PARTIAL
    assert report[tenancy.LAYER_EXPORTS]["status"] == tenancy.SCOPE_NONE
    assert report[tenancy.LAYER_SAVED_VIEWS]["status"] == tenancy.SCOPE_PARTIAL
    assert report[tenancy.LAYER_FEEDBACK]["status"] == tenancy.SCOPE_PARTIAL


def test_tenant_scope_report_evidence_references_real_symbols() -> None:
    report = tenancy.tenant_scope_report()
    valid_statuses = {
        tenancy.SCOPE_ENFORCED,
        tenancy.SCOPE_PARTIAL,
        tenancy.SCOPE_NONE,
    }
    for _layer, entry in report.items():
        assert entry["status"] in valid_statuses
        assert entry["evidence"].strip()
        assert "ADR-0003" in entry["blocked_by"]

    for layer, (symbol, path) in _LAYER_EVIDENCE_SYMBOLS.items():
        assert symbol in report[layer]["evidence"], layer
        assert symbol in _source(path), layer
