"""Provenance regression tests for chart JSON and RAG document metadata.

The charts and insights are generated from the same golden DataFrame used by
the analytics suite. Only the new ``layout.meta`` / document metadata are
asserted here; the numeric golden assertions remain in the existing tests.
"""

import asyncio
import json
from datetime import datetime

import pandas as pd
import pytest

import analytics
import rag
import schemas
from config import settings
from provenance import build_provenance

_EXPECTED_CHART_KEYS = {
    "revenue_trend",
    "cancellation_rate",
    "geographical_dist",
    "lead_time_dist",
    "adr_distribution",
    "stay_duration",
    "monthly_trends",
}
_REQUIRED_KEYS = {
    "dataset_version",
    "source",
    "filters",
    "metric_names",
    "dimensions",
    "period",
    "generated_at",
    "app_version",
}
_CHART_PROVENANCE = {
    "revenue_trend": (["total_revenue"], ["date"]),
    "cancellation_rate": (["cancellation_rate"], ["date"]),
    "geographical_dist": (["bookings"], ["country"]),
    "lead_time_dist": (["avg_lead_time"], ["date"]),
    "adr_distribution": (["adr"], ["hotel"]),
    "stay_duration": (
        ["stays_in_week_nights", "stays_in_weekend_nights"],
        ["hotel"],
    ),
    "monthly_trends": (["bookings"], ["month"]),
}
_RAG_CATEGORIES = {
    ("total_revenue", ("date",)),
    ("cancellation_rate", ("date",)),
    ("bookings", ("country",)),
    ("avg_lead_time", ("date",)),
    ("adr", ("hotel",)),
    ("total_stay", ("hotel",)),
    ("bookings", ("month",)),
}


def _chart_meta(payload: str) -> dict:
    """Parse a chart JSON string and return its layout metadata."""
    return json.loads(payload)["layout"]["meta"]


def _assert_common_provenance(meta: dict, filters: dict) -> None:
    """Assert the fields shared by charts, helper output and RAG documents."""
    assert _REQUIRED_KEYS <= set(meta)
    assert meta["dataset_version"] == settings.dataset_version
    assert meta["source"] == settings.dataset_source
    assert meta["filters"] == filters
    assert isinstance(meta["generated_at"], str)
    parsed = datetime.fromisoformat(meta["generated_at"])
    assert parsed.tzinfo is not None


def test_build_provenance_normalizes_filters_and_uses_aware_utc() -> None:
    active = schemas.AnalyticsFilters(hotel="City Hotel", month_from=3)
    provenance = build_provenance(
        filters=active,
        metric_names=("total_revenue",),
        dimensions=["date"],
        period="2015 months 3-12",
    ).model_dump(mode="json")

    _assert_common_provenance(provenance, {"hotel": "City Hotel", "month_from": 3})
    assert provenance["metric_names"] == ["total_revenue"]
    assert provenance["dimensions"] == ["date"]
    assert provenance["period"] == "2015 months 3-12"
    assert provenance["app_version"] == "0.1.0"


def test_every_chart_has_provenance_with_correct_metrics_and_dimensions(
    patch_read_sql, golden_df: pd.DataFrame
) -> None:
    patch_read_sql(golden_df)
    charts = asyncio.run(analytics.generate_analytics())

    assert set(charts) == _EXPECTED_CHART_KEYS | {"kpi_summary"}
    for name, payload in charts.items():
        if name == "kpi_summary":
            continue
        parsed = json.loads(payload)
        assert parsed["data"], name  # chart traces are untouched
        meta = _chart_meta(payload)
        _assert_common_provenance(meta, {})
        expected_metrics, expected_dimensions = _CHART_PROVENANCE[name]
        assert meta["metric_names"] == expected_metrics, name
        assert meta["dimensions"] == expected_dimensions, name
        assert meta["period"] is None, name


def test_active_filters_appear_in_every_chart_provenance(
    patch_read_sql, golden_df: pd.DataFrame
) -> None:
    active = schemas.AnalyticsFilters(
        hotel="City Hotel", arrival_date_year=2015, month_from=3, month_to=4
    )
    patch_read_sql(golden_df)
    charts = asyncio.run(
        analytics.generate_analytics(schemas.AnalyticsRequest(filters=active))
    )

    for name, payload in charts.items():
        if name == "kpi_summary":
            continue
        meta = _chart_meta(payload)
        _assert_common_provenance(
            meta,
            {
                "hotel": "City Hotel",
                "arrival_date_year": 2015,
                "month_from": 3,
                "month_to": 4,
            },
        )
        assert meta["period"] == "2015 months 3-4", name


def test_rag_documents_carry_equivalent_provenance(
    monkeypatch: pytest.MonkeyPatch, golden_df: pd.DataFrame
) -> None:
    active = schemas.AnalyticsFilters(country="GBR")
    captured: dict[str, list] = {}

    class _FakeStore:
        """Minimal FAISS stand-in that records what would be indexed."""

        def save_local(self, path: str) -> None:
            return None

        def as_retriever(self) -> object:
            return object()

    def fake_from_texts(cls, texts, embedding, metadatas):
        captured["texts"] = list(texts)
        captured["metadatas"] = list(metadatas)
        return _FakeStore()

    monkeypatch.setattr(rag.FAISS, "from_texts", classmethod(fake_from_texts))
    monkeypatch.setattr(rag, "OllamaEmbeddings", lambda **kwargs: object())
    monkeypatch.setattr(rag, "OllamaLLM", lambda **kwargs: object())
    monkeypatch.setattr(
        rag, "create_history_aware_retriever", lambda llm, retriever, prompt: retriever
    )
    monkeypatch.setattr(
        rag, "create_stuff_documents_chain", lambda llm, prompt: object()
    )
    monkeypatch.setattr(rag, "create_retrieval_chain", lambda retriever, chain: object())
    monkeypatch.setattr(rag, "vector_store", None)
    monkeypatch.setattr(rag, "qa_chain", None)
    monkeypatch.setattr(
        rag.pd, "read_sql", lambda *args, **kwargs: golden_df.copy()
    )

    rag.update_insights(active)

    texts = captured["texts"]
    metadatas = captured["metadatas"]
    assert texts and len(texts) == len(metadatas)
    categories = set()
    for meta in metadatas:
        assert set(meta) == {
            "type",
            "metric",
            "source",
            "dataset_version",
            "filters",
            "period",
            "generated_at",
            "dimensions",
            "supporting_values",
        }
        assert meta["type"] == "insight"
        assert meta["source"] == settings.dataset_source
        assert meta["dataset_version"] == settings.dataset_version
        assert meta["filters"] == active.model_dump(exclude_none=True)
        assert meta["period"] is None
        assert datetime.fromisoformat(meta["generated_at"]).tzinfo is not None
        assert meta["metric"]
        assert meta["dimensions"]
        assert isinstance(meta["supporting_values"], list) and meta["supporting_values"]
        assert all(isinstance(value, dict) for value in meta["supporting_values"])
        categories.add((meta["metric"], tuple(meta["dimensions"])))
    assert _RAG_CATEGORIES <= categories
