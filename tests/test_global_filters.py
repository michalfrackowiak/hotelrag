"""Regression tests for the Phase 3 global-filter contract.

The in-memory tests use the golden fixture plus a derived frame that carries
the optional ``market_segment`` / ``dataset_version`` columns added by migration
0003. Repository tests only compile SQLAlchemy statements, so no PostgreSQL is
needed. There are no custom markers and no third-party test utilities.
"""

import asyncio
import json

import pandas as pd
import pytest
from pydantic import ValidationError

import analytics
import provenance
import rag
import repository
import schemas
from filters import apply_filters
from schemas import arrival_month_key

_CHART_KEYS = (
    "revenue_trend",
    "cancellation_rate",
    "geographical_dist",
    "lead_time_dist",
    "adr_distribution",
    "stay_duration",
    "monthly_trends",
)


def _derived_frame(golden_df: pd.DataFrame) -> pd.DataFrame:
    """Add the optional filter columns to the 12 golden rows."""
    frame = golden_df.copy()
    frame["market_segment"] = [
        "Direct",
        "Corporate",
        "Transient",
        "Group",
        "Direct",
        "Corporate",
        "Transient",
        "Group",
        "Direct",
        "Corporate",
        "Transient",
        "Group",
    ]
    frame["dataset_version"] = [
        "dev",
        "dev",
        "v2",
        "v2",
        "dev",
        "v2",
        "dev",
        "v2",
        "dev",
        "v2",
        "dev",
        "v2",
    ]
    return frame


def _indices(frame: pd.DataFrame) -> list[int]:
    """Return the retained golden row positions in stable order."""
    return sorted(int(value) for value in frame.index)


# --- Schema contract ---------------------------------------------------------


def test_all_filters_default_to_none_and_keep_bodyless_requests() -> None:
    """New fields are optional, so existing body-less calls stay compatible."""
    filters = schemas.AnalyticsFilters()
    assert filters.hotel is None
    assert filters.country is None
    assert filters.market_segment is None
    assert filters.arrival_date_year is None
    assert filters.is_canceled is None
    assert filters.month_from is None and filters.month_to is None
    assert filters.arrival_date_from is None and filters.arrival_date_to is None
    assert filters.dataset_version is None
    assert filters.model_dump(exclude_none=True) == {}
    assert schemas.AnalyticsRequest().filters is None


def test_date_and_version_values_are_normalized() -> None:
    """ISO input is canonicalized and optional text is trimmed."""
    filters = schemas.AnalyticsFilters(
        arrival_date_from="2015-07",
        arrival_date_to=" 2015-08-31 ",
        dataset_version=" v2 ",
        market_segment=" Direct ",
    )
    assert filters.arrival_date_from == "2015-07-01"
    assert filters.arrival_date_to == "2015-08-31"
    assert filters.dataset_version == "v2"
    assert filters.market_segment == "Direct"


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"arrival_date_from": "July 2015"}, "arrival_date_from"),
        ({"arrival_date_to": "2015-13-01"}, "arrival_date_to"),
        ({"arrival_date_from": "2015-02-30"}, "arrival_date_from"),
        ({"dataset_version": "bad version"}, "dataset_version"),
        ({"dataset_version": "<script>"}, "dataset_version"),
        (
            {"arrival_date_from": "2016-01-01", "arrival_date_to": "2015-01-01"},
            "arrival_date_from",
        ),
        ({"month_from": 9, "month_to": 3}, "month_from"),
    ],
)
def test_invalid_filter_values_have_clear_errors(payload: dict, field: str) -> None:
    """Validation failures name the offending field rather than failing silently."""
    with pytest.raises(ValidationError) as exc_info:
        schemas.AnalyticsFilters(**payload)
    assert field in str(exc_info.value)


def test_blank_new_values_are_treated_as_unset() -> None:
    """Blank segment/version/date strings are the same as omitting them."""
    filters = schemas.AnalyticsFilters(
        market_segment="   ", dataset_version="", arrival_date_from="  "
    )
    assert filters.market_segment is None
    assert filters.dataset_version is None
    assert filters.arrival_date_from is None


def test_arrival_month_key_ignores_day_and_orders_across_years() -> None:
    """All days in one month share a key and December precedes January."""
    assert arrival_month_key("2015-07-31") == arrival_month_key("2015-07-01")
    assert arrival_month_key("2015-12-31") < arrival_month_key("2016-01-01")
    assert arrival_month_key("2016-01-31") > arrival_month_key("2015-11-01")


# --- DataFrame filters -------------------------------------------------------


def test_market_segment_and_dataset_version_select_exact_rows(
    golden_df: pd.DataFrame,
) -> None:
    """Both new exact-match filters use the same case-sensitive contract."""
    frame = _derived_frame(golden_df)
    assert _indices(apply_filters(frame, schemas.AnalyticsFilters(market_segment="Direct"))) == [
        0,
        4,
        8,
    ]
    assert _indices(apply_filters(frame, schemas.AnalyticsFilters(dataset_version="v2"))) == [
        2,
        3,
        5,
        7,
        9,
        11,
    ]
    assert apply_filters(frame, schemas.AnalyticsFilters(dataset_version="V2")).empty


def test_null_and_blank_values_are_excluded_by_new_filters(
    golden_df: pd.DataFrame,
) -> None:
    """An active filter never admits a null/blank value in its column."""
    frame = _derived_frame(golden_df)
    frame.loc[0, "market_segment"] = None
    frame.loc[1, "market_segment"] = "   "
    frame.loc[0, "dataset_version"] = None
    frame.loc[1, "dataset_version"] = "   "

    segments = apply_filters(frame, schemas.AnalyticsFilters(market_segment="Direct"))
    versions = apply_filters(frame, schemas.AnalyticsFilters(dataset_version="dev"))
    assert _indices(segments) == [4, 8]
    assert _indices(versions) == [4, 6, 8, 10]
    # With no filter the same rows remain available for the metrics layer.
    assert len(apply_filters(frame)) == len(frame)


@pytest.mark.parametrize(
    ("date_from", "date_to", "expected"),
    [
        ("2015-04-01", "2016-01-31", [0, 1, 2, 5, 6, 7, 11]),
        ("2015-11-01", "2016-02-28", [6, 7]),
        ("2015-07-31", "2015-07-01", [0, 1, 5]),
        ("2016-01-01", None, [6, 7, 8, 9, 10]),
    ],
)
def test_arrival_date_range_maps_to_year_month(
    golden_df: pd.DataFrame,
    date_from: str,
    date_to: str | None,
    expected: list[int],
) -> None:
    """Ranges are inclusive on the constructed year/month key, not on days."""
    filters = schemas.AnalyticsFilters(arrival_date_from=date_from, arrival_date_to=date_to)
    assert _indices(apply_filters(golden_df, filters)) == expected


def test_date_range_excludes_missing_year_or_blank_month(
    golden_df: pd.DataFrame,
) -> None:
    """Null/blank arrival components are dropped only while a range is active."""
    frame = golden_df.copy()
    frame.loc[0, "arrival_date_month"] = None
    frame.loc[1, "arrival_date_month"] = "   "
    frame.loc[2, "arrival_date_year"] = None
    filters = schemas.AnalyticsFilters(arrival_date_from="2015-01-01", arrival_date_to="2016-12-31")
    assert _indices(apply_filters(frame, filters)) == [3, 4, 5, 6, 7, 8, 9, 10, 11]


def test_new_filters_combine_with_existing_filters(golden_df: pd.DataFrame) -> None:
    """All active predicates are intersected, and the source frame is untouched."""
    frame = _derived_frame(golden_df)
    original = frame.copy(deep=True)
    filters = schemas.AnalyticsFilters(
        hotel="City Hotel",
        market_segment="Transient",
        dataset_version="v2",
        is_canceled=0,
    )
    assert _indices(apply_filters(frame, filters)) == [2]
    pd.testing.assert_frame_equal(frame, original)


# --- SQL predicates ----------------------------------------------------------


def test_repository_binds_every_new_filter() -> None:
    """SQL reads use bound parameters for all new filters, never literals."""
    filters = schemas.AnalyticsFilters(
        hotel="City Hotel",
        market_segment="Direct",
        dataset_version="v2",
        arrival_date_from="2015-04-01",
        arrival_date_to="2016-01-31",
    )
    statement = repository.build_booking_select(filters)
    compiled = statement.compile()
    sql = str(statement)
    expected = {
        "p_market_segment": "Direct",
        "p_dataset_version": "v2",
        "p_arrival_date_from": arrival_month_key("2015-04-01"),
        "p_arrival_date_to": arrival_month_key("2016-01-31"),
    }
    selected = list(statement.selected_columns.keys())
    assert "market_segment" in selected
    assert "dataset_version" in selected
    for name, value in expected.items():
        assert compiled.params[name] == value
        assert f":{name}" in sql or f"%({name})s" in sql
    assert "Direct" not in sql
    assert "v2" not in sql
    literal = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "WHERE" in literal.upper()


def test_new_predicates_reach_all_repository_read_shapes() -> None:
    """Sample, count and aggregate selects share the same filter predicates."""
    filters = schemas.AnalyticsFilters(dataset_version="dev")
    for statement in (
        repository.build_sample_select(filters),
        repository.build_count_select(filters),
        repository.build_country_aggregate_select(filters),
    ):
        assert "p_dataset_version" in str(statement)


def test_unfiltered_repository_select_has_no_where() -> None:
    """No filters still means no predicates and no SELECT *."""
    literal = str(repository.build_booking_select().compile(compile_kwargs={"literal_binds": True}))
    assert "WHERE" not in literal.upper()
    assert "SELECT *" not in literal.upper()


# --- Provenance, charts and answers ------------------------------------------


def test_provenance_contains_every_active_filter() -> None:
    """The active set is copied verbatim into chart/RAG provenance."""
    filters = schemas.AnalyticsFilters(
        hotel="City Hotel",
        market_segment="Direct",
        dataset_version="v2",
        arrival_date_from="2015-04-01",
        month_from=3,
        month_to=8,
    )
    meta = provenance.build_provenance(filters=filters).model_dump(mode="json")
    assert meta["filters"] == filters.model_dump(exclude_none=True)
    assert "arrival_date_to" not in meta["filters"]


def test_all_charts_and_endpoint_carry_active_filters(
    patch_read_sql, golden_df: pd.DataFrame
) -> None:
    """Every one of the seven views exposes the same filter set in layout.meta."""
    filters = schemas.AnalyticsFilters(
        hotel="City Hotel", dataset_version="dev", arrival_date_from="2015-01-01"
    )
    patch_read_sql(golden_df)
    charts = asyncio.run(analytics.generate_analytics(schemas.AnalyticsRequest(filters=filters)))
    assert set(_CHART_KEYS) <= set(charts)
    expected = filters.model_dump(exclude_none=True)
    for key in _CHART_KEYS:
        meta = json.loads(charts[key])["layout"]["meta"]
        assert meta["filters"] == expected


def test_rag_insights_record_active_filters(golden_df: pd.DataFrame) -> None:
    """Answers cite the same filters because the indexed insights carry them."""
    filters = schemas.AnalyticsFilters(
        hotel="City Hotel", market_segment="Direct", dataset_version="v2"
    )
    insights = rag.build_insight_texts(apply_filters(golden_df, filters), filters)
    assert insights
    for insight in insights:
        assert insight.metadata["filters"] == filters.model_dump(exclude_none=True)


def test_no_filters_keeps_frames_provenance_and_exports_unfiltered(
    golden_df: pd.DataFrame,
) -> None:
    """The empty-filter path is identical to the legacy no-filter behaviour."""
    empty = schemas.AnalyticsFilters()
    pd.testing.assert_frame_equal(apply_filters(golden_df, empty), golden_df)
    assert provenance.build_provenance(filters=empty).model_dump()["filters"] == {}
    charts = analytics.build_charts(golden_df, empty)
    for key in _CHART_KEYS:
        assert json.loads(charts[key])["layout"]["meta"]["filters"] == {}
