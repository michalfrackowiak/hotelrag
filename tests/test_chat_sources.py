"""Hermetic tests for citation source inspection.

No database, network, Ollama or FAISS index is used: repository reads are
injected as plain functions and the route is called directly. The frontend's
pure request-building helper is loaded from its source with ``ast`` so Streamlit
is never imported. No custom markers are needed.
"""

import ast
import asyncio
from decimal import Decimal
from pathlib import Path

import chat_sources
import data_protection
import pandas as pd
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import repository
import schemas

_MAIN_PATH = Path(__file__).resolve().parents[1] / "frontend" / "main.py"
_CITATION_FILTERS = {
    "hotel": "City Hotel",
    "month_from": 2,
    "month_to": 3,
    "is_canceled": 0,
    "dataset_version": "v-test-1",
}


def _load_frontend_helper():
    """Execute only the pure helper from main.py, without importing Streamlit."""
    tree = ast.parse(_MAIN_PATH.read_text(encoding="utf-8"))
    nodes = [
        node
        for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name == "_source_request_from_citation")
        or (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "_SOURCE_PAGE_SIZE"
                for target in node.targets
            )
        )
    ]
    assert len(nodes) == 2
    namespace: dict = {}
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, "<frontend-helpers>", "exec"), namespace)  # noqa: S102
    return namespace["_source_request_from_citation"], namespace["_SOURCE_PAGE_SIZE"]


# ---------------------------------------------------------------------------
# Bounded rows and allowlisted projection
# ---------------------------------------------------------------------------


def test_source_payload_uses_bounded_sample_and_allowlisted_columns() -> None:
    captured: dict[str, object] = {}

    def _sample(filters, *, limit, offset, columns):
        captured["sample"] = (filters, limit, offset, list(columns))
        return pd.DataFrame([{name: index for name in columns} for index in range(limit)])

    def _count(filters):
        captured["count_filters"] = filters
        return 500

    request = chat_sources.SourceInspectRequest(
        filters=_CITATION_FILTERS, limit=7, offset=3, metric="total_revenue"
    )
    payload = chat_sources.build_source_payload(request, _sample, _count)

    assert len(payload["rows"]) == 7
    assert payload["count"] == 500
    assert payload["limit"] == 7
    assert payload["offset"] == 3
    assert payload["columns"] == list(chat_sources.allowed_source_columns())
    assert "adr" not in payload["columns"]
    assert "revenue" not in payload["columns"]
    assert "id" not in payload["columns"]
    assert "arrival_date_day_of_month" not in payload["columns"]
    assert captured["sample"] == (
        request.filters,
        7,
        3,
        list(chat_sources.allowed_source_columns()),
    )
    assert captured["count_filters"] is request.filters


def test_source_columns_are_derived_from_the_policy() -> None:
    assert chat_sources.allowed_source_columns() == data_protection.export_columns(
        repository.ANALYTICAL_COLUMNS
    )
    for name in ("adr", "revenue", "id", "arrival_date_day_of_month"):
        assert name not in chat_sources.allowed_source_columns()


def test_sensitive_sample_values_are_dropped_before_the_response() -> None:
    """Even an injectable sample that returns raw money cannot leak it."""

    def _sample(filters, **kwargs):
        return pd.DataFrame(
            [{"hotel": "City Hotel", "adr": 123.45, "revenue": 999.0, "country": "GBR"}]
        )

    payload = chat_sources.build_source_payload(
        chat_sources.SourceInspectRequest(), _sample, lambda filters: 1
    )

    assert payload["rows"] == [{"hotel": "City Hotel", "country": "GBR"}]
    assert "adr" not in payload["columns"] and "revenue" not in payload["columns"]


def test_changed_policy_changes_source_columns_and_rounds_reviewed_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry change takes effect on every payload, without a code edit."""
    allowed = tuple(name for name in data_protection.exportable_columns() if name != "country")
    monkeypatch.setattr(data_protection, "exportable_columns", lambda: (*allowed, "adr"))

    assert "country" not in chat_sources.allowed_source_columns()
    assert "adr" in chat_sources.allowed_source_columns()

    def _sample(filters, **kwargs):
        return pd.DataFrame([{"hotel": "City Hotel", "adr": 123.45, "country": "GBR"}])

    payload = chat_sources.build_source_payload(
        chat_sources.SourceInspectRequest(), _sample, lambda filters: 1
    )

    assert payload["columns"] == list(chat_sources.allowed_source_columns())
    assert "country" not in payload["rows"][0]
    assert payload["rows"][0]["adr"] == 120  # rounded by the policy, never raw


def test_repository_sample_select_propagates_filters_and_bounds() -> None:
    """The shared repository builder binds every citation filter and paginates."""
    filters = schemas.AnalyticsFilters(**_CITATION_FILTERS)
    statement = repository.build_sample_select(
        filters, limit=5, offset=10, columns=repository.ANALYTICAL_COLUMNS
    )
    sql = str(statement)
    literal = str(statement.compile(compile_kwargs={"literal_binds": True})).upper()

    assert list(statement.selected_columns.keys()) == list(repository.ANALYTICAL_COLUMNS)
    assert "LIMIT 5" in literal
    assert "OFFSET 10" in literal
    for name in ("p_hotel", "p_month_from", "p_month_to", "p_is_canceled", "p_dataset_version"):
        assert name in sql
    # Filter values are bound, never interpolated into SQL text.
    assert "City Hotel" not in sql


def test_metric_names_come_from_the_shared_dictionary() -> None:
    assert chat_sources._METRIC_NAMES == tuple(
        sorted(chat_sources.metric_definitions.METRIC_DEFINITIONS)
    )


# ---------------------------------------------------------------------------
# Filters, count and JSON-safe rows
# ---------------------------------------------------------------------------


def test_citation_provenance_is_echoed_and_filters_reach_both_reads() -> None:
    seen: dict[str, object] = {}

    def _sample(filters, **kwargs):
        seen["sample_filters"] = filters
        return pd.DataFrame([{"hotel": "City Hotel", "adr": None}])

    def _count(filters):
        seen["count_filters"] = filters
        return 1

    request = chat_sources.SourceInspectRequest(
        filters=_CITATION_FILTERS,
        period="2015 months 2-3",
        dimension="date",
        metric="total_revenue",
    )
    payload = chat_sources.build_source_payload(request, _sample, _count)

    assert seen["sample_filters"] is request.filters
    assert seen["count_filters"] is request.filters
    assert payload["filters"] == _CITATION_FILTERS
    assert payload["period"] == "2015 months 2-3"
    assert payload["dimension"] == "date"
    assert payload["metric"] == "total_revenue"


def test_count_is_independent_of_page_size_and_never_negative() -> None:
    request = chat_sources.SourceInspectRequest(limit=2)

    def _sample(filters, *, limit, offset, columns):
        return pd.DataFrame([{"hotel": "City Hotel"}] * limit)

    first = chat_sources.build_source_payload(request, _sample, lambda filters: 99)
    second = chat_sources.build_source_payload(
        chat_sources.SourceInspectRequest(limit=25), _sample, lambda filters: 99
    )
    assert len(first["rows"]) == 2
    assert len(second["rows"]) == 25
    assert first["count"] == second["count"] == 99

    empty = chat_sources.build_source_payload(request, _sample, lambda filters: -5)
    assert empty["count"] == 0


def test_json_value_converts_missing_and_numeric_cells_safely() -> None:
    class _NumpyLike:
        """Stand-in for a numpy scalar exposing ``.item()``."""

        def __init__(self, value: object) -> None:
            self.value = value

        def item(self) -> object:
            return self.value

    assert chat_sources._json_value(Decimal("12.34")) == 12.34
    assert chat_sources._json_value(Decimal("NaN")) is None
    assert chat_sources._json_value(float("inf")) is None
    assert chat_sources._json_value(_NumpyLike(7)) == 7
    assert chat_sources._json_value(_NumpyLike(float("nan"))) is None
    assert chat_sources._json_value(pd.NA) is None
    assert chat_sources._json_value("City Hotel") == "City Hotel"


def test_safe_rows_uses_string_keys_and_null_for_missing_values() -> None:
    frame = pd.DataFrame([{"hotel": "City Hotel", "adr": pd.NA}])
    rows = chat_sources._safe_rows(frame)

    assert rows == [{"hotel": "City Hotel", "adr": None}]
    assert all(isinstance(key, str) for key in rows[0])


# ---------------------------------------------------------------------------
# Safe errors and validation
# ---------------------------------------------------------------------------


def test_route_returns_fixed_errors_without_exception_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "SUPER_SECRET_CONNECTION_STRING_12345"
    request = chat_sources.SourceInspectRequest()

    def _explode(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(chat_sources, "build_source_payload", _explode)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(chat_sources.inspect_citation_source(request))
    assert caught.value.status_code == 503
    assert caught.value.detail == "Source inspection unavailable"
    assert secret not in str(caught.value.detail)

    def _bad_page(*args, **kwargs):
        raise ValueError(secret)

    monkeypatch.setattr(chat_sources, "build_source_payload", _bad_page)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(chat_sources.inspect_citation_source(request))
    assert caught.value.status_code == 400
    assert caught.value.detail == "Invalid source inspection parameters"
    assert secret not in str(caught.value.detail)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": chat_sources._MAX_PAGE_SIZE + 1},
        {"offset": -1},
        {"offset": chat_sources._MAX_OFFSET + 1},
        {"filters": {"is_canceled": 2}},
        {"filters": {"month_from": 12, "month_to": 1}},
    ],
)
def test_invalid_inspection_requests_are_rejected(kwargs: dict) -> None:
    with pytest.raises(ValidationError):
        chat_sources.SourceInspectRequest(**kwargs)


def test_blank_provenance_labels_become_none() -> None:
    request = chat_sources.SourceInspectRequest(
        period="   ", dimension="", metric="  total_revenue  "
    )
    assert (request.period, request.dimension, request.metric) == (
        None,
        None,
        "total_revenue",
    )


# ---------------------------------------------------------------------------
# Frontend helper (separable from Streamlit rendering)
# ---------------------------------------------------------------------------


def test_frontend_request_helper_builds_bounded_payload_from_citation() -> None:
    helper, page_size = _load_frontend_helper()
    citation = {
        "metric": "total_revenue",
        "period": "2015 months 2-3",
        "filters": {"hotel": "City Hotel", "month_from": 2},
        "score": 0.25,
    }

    payload = helper(citation)

    assert payload == {
        "filters": {"hotel": "City Hotel", "month_from": 2},
        "period": "2015 months 2-3",
        "metric": "total_revenue",
        "limit": page_size,
        "offset": 0,
    }
    assert 1 <= page_size <= chat_sources._MAX_PAGE_SIZE


def test_frontend_request_helper_tolerates_missing_or_invalid_fields() -> None:
    helper, page_size = _load_frontend_helper()

    payload = helper({"filters": "not a dict", "period": 42, "metric": ""})

    assert payload["filters"] == {}
    assert payload["period"] is None
    assert payload["metric"] is None
    assert payload["limit"] == page_size
    assert payload["offset"] == 0
