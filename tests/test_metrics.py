"""Unit tests for the shared, pure metric layer.

These tests use the same golden CSV/JSON fixtures as the chart regression
suite. They verify that the dashboard functions and the RAG insight texts agree
numerically, and that ordering, missing values, empty inputs and zero stays are
handled without mutating the caller's DataFrame.
"""

import re

import pandas as pd
import pytest

import metrics

_ABBR_TO_NUMBER = {name[:3]: number for number, name in enumerate(metrics.MONTH_ORDER, 1)}

_REVENUE_RE = re.compile(r"Date: ([A-Z][a-z]{2})1 (\d{4}) - Total revenue is ([\d.]+)\.")
_CANCEL_RE = re.compile(r"On ([A-Z][a-z]{2})1 (\d{4}), cancellation rate was ([\d.]+)%.")
_LEAD_RE = re.compile(r"On ([A-Z][a-z]{2})1 (\d{4}), average lead time was ([\d.]+) days.")
_COUNTRY_RE = re.compile(r"Country (\S+) had (\d+) bookings\.")
_ADR_RE = re.compile(r"Hotel type (.+) has ADR mean ([\d.]+)\.")
_STAY_RE = re.compile(r"Hotel type (.+) average stay is ([\d.]+) nights\.")
_MONTHLY_RE = re.compile(r"In (\w+), total bookings was (\d+)\.")


def _matches(pattern: re.Pattern[str], texts: list[str]) -> list[re.Match[str]]:
    """Return one match per text line that the pattern describes."""
    return [match for text in texts if (match := pattern.match(text))]


def test_dashboard_metrics_and_rag_insights_agree(golden_df: pd.DataFrame) -> None:
    """The RAG documents must quote the same numbers as the chart functions."""
    import rag  # imported here so the pure metric tests stay lightweight

    texts = rag.build_insight_texts(golden_df)

    revenue = metrics.revenue_by_period(golden_df)
    expected_revenue = {
        (metrics.month_number(row["arrival_date_month"]), int(row["arrival_date_year"])): row[
            "total_revenue"
        ]
        for _, row in revenue.iterrows()
    }
    parsed_revenue = {
        (_ABBR_TO_NUMBER[match.group(1)], int(match.group(2))): float(match.group(3))
        for match in _matches(_REVENUE_RE, texts)
    }
    assert len(_matches(_REVENUE_RE, texts)) == len(revenue)
    assert parsed_revenue.keys() == expected_revenue.keys()
    assert parsed_revenue == pytest.approx(expected_revenue, abs=0.01)

    cancellation = metrics.cancellation_rate_by_period(golden_df)
    expected_cancel = {
        (metrics.month_number(row["arrival_date_month"]), int(row["arrival_date_year"])): row[
            "cancellation_rate"
        ]
        for _, row in cancellation.iterrows()
    }
    parsed_cancel = {
        (_ABBR_TO_NUMBER[match.group(1)], int(match.group(2))): float(match.group(3))
        for match in _matches(_CANCEL_RE, texts)
    }
    assert parsed_cancel.keys() == expected_cancel.keys()
    assert parsed_cancel == pytest.approx(expected_cancel, abs=0.01)

    lead = metrics.lead_time_by_period(golden_df)
    expected_lead = {
        (metrics.month_number(row["arrival_date_month"]), int(row["arrival_date_year"])): row[
            "avg_lead_time"
        ]
        for _, row in lead.iterrows()
    }
    parsed_lead = {
        (_ABBR_TO_NUMBER[match.group(1)], int(match.group(2))): float(match.group(3))
        for match in _matches(_LEAD_RE, texts)
    }
    assert parsed_lead.keys() == expected_lead.keys()
    assert parsed_lead == pytest.approx(expected_lead, abs=0.01)

    expected_geo = dict(
        zip(
            metrics.bookings_by_country(golden_df)["country"],
            metrics.bookings_by_country(golden_df)["bookings"],
            strict=False,
        )
    )
    parsed_geo = {match.group(1): int(match.group(2)) for match in _matches(_COUNTRY_RE, texts)}
    assert parsed_geo == expected_geo

    expected_adr = metrics.adr_by_hotel(golden_df).set_index("hotel")["mean"].to_dict()
    parsed_adr = {match.group(1): float(match.group(2)) for match in _matches(_ADR_RE, texts)}
    assert parsed_adr == pytest.approx(expected_adr, abs=0.01)

    expected_stay = metrics.stay_by_hotel(golden_df).set_index("hotel")["total_stay"].to_dict()
    parsed_stay = {match.group(1): float(match.group(2)) for match in _matches(_STAY_RE, texts)}
    assert parsed_stay == pytest.approx(expected_stay, abs=0.01)

    expected_months = dict(
        zip(
            metrics.monthly_bookings(golden_df)["month"],
            metrics.monthly_bookings(golden_df)["bookings"],
            strict=False,
        )
    )
    parsed_months = {match.group(1): int(match.group(2)) for match in _matches(_MONTHLY_RE, texts)}
    assert parsed_months == expected_months
    assert len(_matches(_MONTHLY_RE, texts)) == len(metrics.MONTH_ORDER)


def test_period_metrics_sort_shuffled_rows_chronologically(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """Reversing the already-shuffled fixture cannot change period order."""
    shuffled = golden_df.iloc[::-1].reset_index(drop=True)
    cases = [
        (metrics.revenue_by_period(shuffled), "revenue_by_period", "total_revenue"),
        (metrics.lead_time_by_period(shuffled), "lead_time_by_period", "avg_lead_time"),
    ]
    for frame, key, column in cases:
        dates = frame["date"].dt.strftime("%Y-%m-%d").tolist()
        assert dates == [period["date"] for period in golden_expected[key]]
        assert dates == sorted(dates)
        assert frame["date"].is_monotonic_increasing
        assert frame[column].tolist() == pytest.approx(
            [period[column] for period in golden_expected[key]]
        )

    cancel = metrics.cancellation_rate_by_period(shuffled)
    expected_cancel = golden_expected["cancellation_by_period"]
    assert cancel["date"].dt.strftime("%Y-%m-%d").tolist() == [
        period["date"] for period in expected_cancel
    ]
    assert cancel["total_bookings"].tolist() == [
        period["total_bookings"] for period in expected_cancel
    ]
    assert cancel["cancellations"].tolist() == [
        period["cancellations"] for period in expected_cancel
    ]
    assert cancel["cancellation_rate"].tolist() == pytest.approx(
        [period["cancellation_rate"] for period in expected_cancel]
    )


def test_grouping_metrics_match_golden_counts_and_means(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """Country, ADR, stay and monthly values match the hand-computed fixture."""
    geo = metrics.bookings_by_country(golden_df)
    assert (
        dict(zip(geo["country"], geo["bookings"], strict=False))
        == golden_expected["geographical_dist"]
    )

    adr = metrics.adr_by_hotel(golden_df).set_index("hotel")
    for hotel, values in golden_expected["adr_by_hotel"].items():
        assert adr.loc[hotel, "count"] == len(values)
        assert adr.loc[hotel, "mean"] == pytest.approx(sum(values) / len(values))

    stay = metrics.stay_by_hotel(golden_df).set_index("hotel")
    for hotel, values in golden_expected["stay_by_hotel"].items():
        for column in ("stays_in_week_nights", "stays_in_weekend_nights"):
            assert stay.loc[hotel, column] == pytest.approx(values[column])
        assert stay.loc[hotel, "total_stay"] == pytest.approx(
            values["stays_in_week_nights"] + values["stays_in_weekend_nights"]
        )

    monthly = metrics.monthly_bookings(golden_df)
    assert monthly["month"].tolist() == golden_expected["monthly_trends"]["months"]
    assert monthly["bookings"].tolist() == golden_expected["monthly_trends"]["bookings"]


def test_month_number_fallback_never_crashes() -> None:
    """Full names map to 1..12; unknown or missing values default to January."""
    assert [metrics.month_number(name) for name in metrics.MONTH_ORDER] == list(range(1, 13))
    assert metrics.month_number("july") == 7
    for value in (None, float("nan"), "", "   ", "NotAMonth", 7):
        assert metrics.month_number(value) == 1


def test_null_and_blank_values_are_handled(golden_df: pd.DataFrame, golden_expected: dict) -> None:
    """Blank countries are excluded and unknown periods still produce dates."""
    extra = pd.DataFrame(
        [
            {"country": None, "arrival_date_month": "July"},
            {"country": "", "arrival_date_month": "July"},
            {"country": "   ", "arrival_date_month": "July"},
            {"country": "GBR", "arrival_date_month": "July"},
        ]
    )
    for column, value in {
        "hotel": "City Hotel",
        "is_canceled": 0,
        "lead_time": 1,
        "arrival_date_year": 2015,
        "adr": 10.0,
        "stays_in_week_nights": 1,
        "stays_in_weekend_nights": 0,
        "revenue": 10.0,
    }.items():
        extra[column] = value

    geo = metrics.bookings_by_country(pd.concat([golden_df, extra], ignore_index=True))
    counts = dict(zip(geo["country"], geo["bookings"], strict=False))
    assert set(counts) == set(golden_expected["geographical_dist"])
    assert counts["GBR"] == golden_expected["geographical_dist"]["GBR"] + 1

    unusual = pd.DataFrame(
        {
            "arrival_date_year": [None, 2015],
            "arrival_date_month": [None, "NotAMonth"],
            "revenue": [10.0, 20.0],
            "is_canceled": [0, 1],
            "lead_time": [5, 6],
            "hotel": ["City Hotel", "City Hotel"],
            "adr": [10.0, 20.0],
            "stays_in_week_nights": [1, 1],
            "stays_in_weekend_nights": [0, 0],
        }
    )
    for function in (
        metrics.revenue_by_period,
        metrics.cancellation_rate_by_period,
        metrics.lead_time_by_period,
    ):
        result = function(unusual)
        assert len(result) == 2
        assert result["date"].notna().any()


def test_empty_and_missing_columns_return_typed_results(
    empty_df: pd.DataFrame,
) -> None:
    """No metric may raise on header-only or column-less DataFrames."""
    expected_columns = [
        ["arrival_date_year", "arrival_date_month", "date", "total_revenue"],
        [
            "arrival_date_year",
            "arrival_date_month",
            "date",
            "total_bookings",
            "cancellations",
            "cancellation_rate",
        ],
        ["country", "bookings"],
        ["hotel", "count", "mean", "std", "min", "25%", "50%", "75%", "max"],
        ["hotel", "stays_in_week_nights", "stays_in_weekend_nights", "total_stay"],
        ["arrival_date_year", "arrival_date_month", "date", "avg_lead_time"],
        ["month", "bookings"],
    ]
    functions = [
        metrics.revenue_by_period,
        metrics.cancellation_rate_by_period,
        metrics.bookings_by_country,
        metrics.adr_by_hotel,
        metrics.stay_by_hotel,
        metrics.lead_time_by_period,
        metrics.monthly_bookings,
    ]
    for source in (empty_df, pd.DataFrame()):
        results = [function(source) for function in functions]
        for frame, columns in zip(results[:-1], expected_columns[:-1], strict=False):
            assert frame.empty
            assert list(frame.columns) == columns
        monthly = results[-1]
        assert list(monthly.columns) == expected_columns[-1]
        assert monthly["month"].tolist() == list(metrics.MONTH_ORDER)
        assert monthly["bookings"].tolist() == [0] * 12

    minimal = pd.DataFrame({"revenue": [1.0, 2.0]})
    for function in (
        metrics.cancellation_rate_by_period,
        metrics.bookings_by_country,
        metrics.adr_by_hotel,
        metrics.stay_by_hotel,
        metrics.lead_time_by_period,
    ):
        assert function(minimal).empty


def test_zero_stay_rows_are_kept_and_nan_stays_count_as_zero(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """The 0/0-stay booking stays in means and derives zero revenue."""
    zero = golden_expected["zero_stay_row"]
    row = golden_df.iloc[zero["row_index"]]
    assert row["stays_in_week_nights"] == zero["stays_in_week_nights"]
    assert row["stays_in_weekend_nights"] == zero["stays_in_weekend_nights"]

    prepared = metrics.prepare_bookings(golden_df)
    assert prepared.iloc[zero["row_index"]]["total_stay"] == 0
    assert prepared.iloc[zero["row_index"]]["revenue"] == pytest.approx(zero["revenue"])
    city = metrics.stay_by_hotel(golden_df).set_index("hotel").loc["City Hotel"]
    assert city["stays_in_week_nights"] == pytest.approx(
        golden_expected["stay_by_hotel"]["City Hotel"]["stays_in_week_nights"]
    )

    with_nan = golden_df.copy()
    with_nan.loc[zero["row_index"], ["stays_in_week_nights", "stays_in_weekend_nights"]] = float(
        "nan"
    )
    assert metrics.prepare_bookings(with_nan).iloc[zero["row_index"]]["total_stay"] == 0


def test_prepare_bookings_derives_revenue_without_mutating_input(
    golden_df: pd.DataFrame,
) -> None:
    """prepare_bookings works on a copy and fills only missing/NaN revenue."""
    original = golden_df.copy(deep=True)
    prepared = metrics.prepare_bookings(golden_df)
    pd.testing.assert_frame_equal(golden_df, original)
    assert "total_stay" not in golden_df.columns
    assert "total_stay" in prepared.columns
    assert prepared["revenue"].tolist() == pytest.approx(original["revenue"].tolist())

    without_revenue = golden_df.drop(columns=["revenue"])
    derived = metrics.prepare_bookings(without_revenue)
    assert "revenue" not in without_revenue.columns
    mask = without_revenue["adr"].notna()
    expected = without_revenue["adr"] * (
        without_revenue["stays_in_week_nights"] + without_revenue["stays_in_weekend_nights"]
    )
    assert derived.loc[mask, "revenue"].tolist() == pytest.approx(expected[mask].tolist())
    assert derived.loc[~mask, "revenue"].eq(0.0).all()

    with_nan = golden_df.copy()
    with_nan.loc[0, "revenue"] = float("nan")
    fixed = metrics.prepare_bookings(with_nan)
    assert pd.isna(with_nan.loc[0, "revenue"])
    assert fixed.loc[0, "revenue"] == pytest.approx(200.0)
