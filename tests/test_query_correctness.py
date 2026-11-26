"""Filter, sorting and query-contract tests that need no live database.

The in-memory tests use the golden fixture DataFrame and the shared filter
helper, then compare the dashboard charts with the RAG insight texts. The
repository tests only compile SQLAlchemy statements, so they verify the WHERE /
ORDER BY / LIMIT shape without contacting PostgreSQL. No custom markers.
"""

import asyncio
import json
import re

import pandas as pd
import pytest

import analytics
import metrics
import rag
import repository
import schemas
from filters import apply_filters

_ABBR_TO_NUMBER = {name[:3]: number for number, name in enumerate(metrics.MONTH_ORDER, 1)}
_REVENUE_RE = re.compile(r"Date: ([A-Z][a-z]{2})1 (\d{4}) - Total revenue is ([\d.]+)\.")


def _bind_present(sql: str, name: str) -> bool:
    """Accept either the generic ``:name`` or pyformat ``%(name)s`` rendering."""
    return f":{name}" in sql or f"%({name})s" in sql


@pytest.mark.parametrize(
    ("active_filters", "expected_indices"),
    [
        pytest.param(
            schemas.AnalyticsFilters(hotel="City Hotel"),
            [2, 3, 4, 6, 8, 10],
            id="hotel",
        ),
        pytest.param(
            schemas.AnalyticsFilters(country="GBR"),
            [0, 1, 7, 10],
            id="country",
        ),
        pytest.param(
            schemas.AnalyticsFilters(arrival_date_year=2015),
            [0, 1, 2, 3, 4, 5, 11],
            id="year",
        ),
        pytest.param(
            schemas.AnalyticsFilters(is_canceled=1),
            [1, 4, 8, 11],
            id="is-canceled",
        ),
        pytest.param(
            schemas.AnalyticsFilters(month_from=3, month_to=4),
            [2, 8, 9, 10, 11],
            id="month-range",
        ),
        pytest.param(
            schemas.AnalyticsFilters(month_from=6, month_to=7),
            [0, 1, 5],
            id="month-single",
        ),
        pytest.param(
            schemas.AnalyticsFilters(
                hotel="City Hotel", country="USA", arrival_date_year=2015
            ),
            [2],
            id="combined",
        ),
    ],
)
def test_apply_filters_selects_exact_expected_rows(
    golden_df: pd.DataFrame,
    active_filters: schemas.AnalyticsFilters,
    expected_indices: list[int],
) -> None:
    """Every filter contract selects precisely the intended golden rows."""
    original = golden_df.copy(deep=True)
    result = apply_filters(golden_df, active_filters)

    pd.testing.assert_frame_equal(
        result.reset_index(drop=True),
        golden_df.iloc[expected_indices].reset_index(drop=True),
    )
    pd.testing.assert_frame_equal(golden_df, original)


def test_hotel_and_country_filters_are_case_sensitive(golden_df: pd.DataFrame) -> None:
    """Exact matching never folds case or whitespace."""
    assert apply_filters(golden_df, schemas.AnalyticsFilters(hotel="city hotel")).empty
    assert apply_filters(golden_df, schemas.AnalyticsFilters(country="gbr")).empty
    assert apply_filters(golden_df, schemas.AnalyticsFilters(hotel=" City Hotel")).empty


def test_null_and_blank_values_are_excluded_when_a_filter_is_active(
    golden_df: pd.DataFrame,
) -> None:
    """Blanks are excluded from filtered reads and their downstream metrics."""
    countries = apply_filters(golden_df, schemas.AnalyticsFilters(country="GBR"))
    assert set(countries["country"]) == {"GBR"}
    assert metrics.bookings_by_country(countries)["country"].tolist() == ["GBR"]

    blank_months = golden_df.copy()
    blank_months.loc[0, "arrival_date_month"] = "   "
    blank_months.loc[1, "arrival_date_month"] = None
    ranged = apply_filters(
        blank_months, schemas.AnalyticsFilters(month_from=1, month_to=12)
    )
    assert 0 not in ranged.index and 1 not in ranged.index
    assert len(ranged) == len(golden_df) - 2
    # No active filter: the same rows remain available for the metrics layer.
    assert len(apply_filters(blank_months)) == len(golden_df)


def test_filtered_period_metrics_stay_chronological(golden_df: pd.DataFrame) -> None:
    """Filtering does not reintroduce alphabetical month ordering."""
    filtered = apply_filters(
        golden_df, schemas.AnalyticsFilters(arrival_date_year=2015)
    )
    revenue = metrics.revenue_by_period(filtered)
    assert revenue["date"].dt.strftime("%Y-%m-%d").tolist() == [
        "2015-02-01",
        "2015-04-01",
        "2015-07-01",
    ]
    for frame in (
        revenue,
        metrics.cancellation_rate_by_period(filtered),
        metrics.lead_time_by_period(filtered),
    ):
        dates = frame["date"].dt.strftime("%Y-%m-%d").tolist()
        assert dates == sorted(dates)

    shuffled = filtered.iloc[::-1]
    pd.testing.assert_frame_equal(
        metrics.revenue_by_period(shuffled).reset_index(drop=True),
        revenue.reset_index(drop=True),
    )
    monthly = metrics.monthly_bookings(filtered)
    assert monthly["month"].tolist() == list(metrics.MONTH_ORDER)
    assert int(monthly["bookings"].sum()) == len(filtered)


def test_dashboard_charts_and_rag_texts_agree_after_filtering(
    patch_read_sql, golden_df: pd.DataFrame
) -> None:
    """Both paths consume the same filtered rows and the same metric functions."""
    active_filters = schemas.AnalyticsFilters(hotel="City Hotel", arrival_date_year=2015)
    patch_read_sql(golden_df)
    charts = asyncio.run(
        analytics.generate_analytics(schemas.AnalyticsRequest(filters=active_filters))
    )

    filtered = apply_filters(golden_df, active_filters)
    revenue = metrics.revenue_by_period(filtered)
    trace = json.loads(charts["revenue_trend"])["data"][0]
    assert [str(value)[:10] for value in trace["x"]] == revenue[
        "date"
    ].dt.strftime("%Y-%m-%d").tolist()
    assert trace["y"] == pytest.approx(revenue["total_revenue"].tolist())

    geo_trace = json.loads(charts["geographical_dist"])["data"][0]
    geo = metrics.bookings_by_country(filtered)
    assert dict(zip(geo_trace["y"], geo_trace["x"])) == dict(
        zip(geo["country"], geo["bookings"])
    )

    parsed = {
        (_ABBR_TO_NUMBER[match.group(1)], int(match.group(2))): float(match.group(3))
        for text in rag.build_insight_texts(filtered)
        if (match := _REVENUE_RE.match(text))
    }
    expected = {
        (metrics.month_number(row["arrival_date_month"]), int(row["arrival_date_year"])): row[
            "total_revenue"
        ]
        for _, row in revenue.iterrows()
    }
    assert parsed == pytest.approx(expected, abs=0.01)


def test_repository_select_is_parameterized_and_column_bounded() -> None:
    """Analytical reads bind every value, project few columns and sort by year/month."""
    active_filters = schemas.AnalyticsFilters(
        hotel="City Hotel",
        country="GBR",
        arrival_date_year=2015,
        is_canceled=0,
        month_from=2,
        month_to=4,
    )
    statement = repository.build_booking_select(active_filters)
    compiled = statement.compile()
    sql = str(statement)
    literal = str(statement.compile(compile_kwargs={"literal_binds": True}))

    assert list(statement.selected_columns.keys()) == list(repository.ANALYTICAL_COLUMNS)
    assert "SELECT" in literal.upper()
    assert "SELECT *" not in literal.upper()
    assert "WHERE" in literal.upper()
    assert "ORDER BY" in literal.upper()
    assert "arrival_date_year" in literal

    for name, value in (
        ("p_hotel", "City Hotel"),
        ("p_country", "GBR"),
        ("p_arrival_date_year", 2015),
        ("p_is_canceled", 0),
        ("p_month_from", 2),
        ("p_month_to", 4),
    ):
        assert compiled.params[name] == value
        assert _bind_present(sql, name)
    # The filter value is bound, never interpolated into the SQL text.
    assert "City Hotel" not in sql


def test_repository_unfiltered_and_subset_selects_stay_bounded() -> None:
    """No filters still means no SELECT *, and callers can narrow the projection."""
    statement = repository.build_booking_select()
    assert list(statement.selected_columns.keys()) == list(repository.ANALYTICAL_COLUMNS)
    literal = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "WHERE" not in literal.upper()
    assert "ORDER BY" in literal.upper()

    subset = repository.build_booking_select(columns=["hotel", "country"])
    assert list(subset.selected_columns.keys()) == ["hotel", "country"]


def test_repository_sample_query_has_an_explicit_limit() -> None:
    """Row-level reads are always bounded, including the default."""
    statement = repository.build_sample_select(
        schemas.AnalyticsFilters(country="PRT"), limit=25
    )
    literal = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "LIMIT 25" in literal.upper()
    assert _bind_present(str(statement), "p_country")

    default_literal = str(
        repository.build_sample_select().compile(compile_kwargs={"literal_binds": True})
    )
    assert "LIMIT 100" in default_literal.upper()
    with pytest.raises(ValueError):
        repository.build_sample_select(limit=0)


def test_country_aggregate_columns_match_the_metric_columns(
    golden_df: pd.DataFrame,
) -> None:
    """The optional SQL aggregate exposes the same shape as metrics.bookings_by_country."""
    statement = repository.build_country_aggregate_select(
        schemas.AnalyticsFilters(hotel="City Hotel")
    )
    assert list(statement.selected_columns.keys()) == ["country", "bookings"]
    assert list(metrics.bookings_by_country(golden_df).columns) == ["country", "bookings"]
    literal = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "GROUP BY" in literal.upper()
    assert "LIMIT 10" in literal.upper()
