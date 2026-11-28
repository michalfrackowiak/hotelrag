"""Golden-data regression tests for ``analytics.generate_analytics``.

Every test calls the real coroutine with ``asyncio.run`` and asserts against
literal values in ``fixtures/golden_expected.json``. ``analytics.pd.read_sql``
is patched by the conftest fixtures, so no database is ever contacted.
"""

import asyncio
import base64
import json
import struct
from datetime import datetime

import pandas as pd
import pytest
from fastapi import HTTPException

import analytics
import metrics
import repository

_EXPECTED_CHART_KEYS = {
    "revenue_trend",
    "cancellation_rate",
    "geographical_dist",
    "lead_time_dist",
    "adr_distribution",
    "stay_duration",
    "monthly_trends",
}


def _decode_plotly_arrays(value):
    """Decode Plotly 6.x binary array encoding into plain Python lists.

    Plotly may serialize numeric arrays as ``{"dtype": "f8", "bdata": ...}``
    instead of a JSON list. Tests assert against literal values, so normalize
    those objects recursively before comparing.
    """
    if isinstance(value, dict):
        if "bdata" in value and "dtype" in value:
            raw = base64.b64decode(value["bdata"])
            code = str(value["dtype"]).lower()
            width = code[1:] if len(code) > 1 else "8"
            formats = {
                "f4": "f",
                "f8": "d",
                "i1": "b",
                "i2": "h",
                "i4": "i",
                "i8": "q",
                "u1": "B",
                "u2": "H",
                "u4": "I",
                "u8": "Q",
            }
            fmt = formats.get(("f" if code.startswith("f") else code[0]) + width)
            if fmt is None:
                return value
            size = struct.calcsize(fmt)
            return [item[0] for item in struct.iter_unpack(fmt, raw[: len(raw) // size * size])]
        return {key: _decode_plotly_arrays(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_plotly_arrays(item) for item in value]
    return value


def _traces(fig_json: str) -> list[dict]:
    """Return the Plotly traces stored in a chart JSON string."""
    return _decode_plotly_arrays(json.loads(fig_json)["data"])


def _date_key(value: str) -> str:
    """Normalize a Plotly-serialized datetime to ``YYYY-MM-DD``."""
    return str(value)[:10]


def _non_null(values: list) -> list:
    """Drop JSON nulls and NaNs (``v == v`` is false only for NaN)."""
    return [value for value in values if value is not None and value == value]


@pytest.fixture
def golden_charts(patch_read_sql, golden_df: pd.DataFrame) -> dict:
    """Run the endpoint once against the golden DataFrame and return raw chart JSON.

    Callers pass each string to ``_traces()``, which parses it exactly once.
    """
    patch_read_sql(golden_df)
    return asyncio.run(analytics.generate_analytics())


def test_revenue_trends_are_chronological_and_match_golden_totals(
    golden_charts: dict, golden_expected: dict
) -> None:
    trace = _traces(golden_charts["revenue_trend"])[0]
    dates = [_date_key(value) for value in trace["x"]]
    expected = golden_expected["revenue_by_period"]

    assert dates == [period["date"] for period in expected]
    assert trace["y"] == pytest.approx([period["total_revenue"] for period in expected])

    # The CSV rows are shuffled and month names sort alphabetically as
    # April < February < July; the chart must follow calendar order instead.
    months = [datetime.strptime(date, "%Y-%m-%d").strftime("%B") for date in dates]
    assert months[:3] == ["February", "April", "July"]
    assert months[:3] != sorted(months[:3])


def test_cancellation_counts_and_rates_match_golden_periods(
    golden_df: pd.DataFrame, golden_charts: dict, golden_expected: dict
) -> None:
    trace = _traces(golden_charts["cancellation_rate"])[0]
    dates = [_date_key(value) for value in trace["x"]]
    expected = golden_expected["cancellation_by_period"]

    assert dates == [period["date"] for period in expected]
    assert trace["y"] == pytest.approx([period["cancellation_rate"] for period in expected])

    # Counts are checked against the literal fixture rows named by the golden
    # file, without reimplementing the endpoint's groupby in the test.
    for period in expected:
        period_rows = golden_df.iloc[period["row_indices"]]
        assert len(period_rows) == period["total_bookings"]
        assert int(period_rows["is_canceled"].sum()) == period["cancellations"]

    assert len(golden_df) == golden_expected["dataset"]["row_count"]
    assert int(golden_df["is_canceled"].sum()) == golden_expected["dataset"]["cancelled_row_count"]


def test_geographical_dist_matches_golden_counts_and_drops_blank_country(
    golden_df: pd.DataFrame, golden_charts: dict, golden_expected: dict
) -> None:
    trace = _traces(golden_charts["geographical_dist"])[0]
    country_counts = dict(zip(trace["y"], trace["x"], strict=False))

    assert country_counts == golden_expected["geographical_dist"]
    assert set(trace["y"]) == set(golden_expected["missing_values"]["expected_country_labels"])
    assert int(golden_df["country"].isna().sum()) == len(
        golden_expected["missing_values"]["blank_country_rows"]
    )


def test_adr_distribution_groups_by_hotel_and_excludes_blank_adr(
    golden_charts: dict, golden_expected: dict
) -> None:
    traces = _traces(golden_charts["adr_distribution"])
    by_hotel = {trace["name"]: sorted(_non_null(trace["y"])) for trace in traces}

    assert set(by_hotel) == set(golden_expected["adr_by_hotel"])
    for hotel, expected_values in golden_expected["adr_by_hotel"].items():
        assert by_hotel[hotel] == pytest.approx(expected_values)
        assert (
            len(by_hotel[hotel])
            == golden_expected["missing_values"]["expected_adr_point_counts"][hotel]
        )


def test_stay_duration_by_hotel_matches_golden_means_including_zero_stay_row(
    golden_df: pd.DataFrame, golden_charts: dict, golden_expected: dict
) -> None:
    traces = _traces(golden_charts["stay_duration"])
    by_metric = {trace["name"]: dict(zip(trace["x"], trace["y"], strict=False)) for trace in traces}

    assert set(by_metric) == {"stays_in_week_nights", "stays_in_weekend_nights"}
    for metric, series in by_metric.items():
        expected = {
            hotel: values[metric] for hotel, values in golden_expected["stay_by_hotel"].items()
        }
        assert series == pytest.approx(expected)

    zero = golden_expected["zero_stay_row"]
    row = golden_df.iloc[zero["row_index"]]
    assert row["hotel"] == zero["hotel"]
    assert row["stays_in_week_nights"] == zero["stays_in_week_nights"]
    assert row["stays_in_weekend_nights"] == zero["stays_in_weekend_nights"]
    assert row["revenue"] == zero["revenue"]

    # The 0/0-stay row is retained in the City Hotel week-night mean: 7/6, not
    # the 7/5 that would result from dropping it.
    city_week_mean = by_metric["stays_in_week_nights"]["City Hotel"]
    assert city_week_mean == pytest.approx(
        golden_expected["stay_by_hotel"]["City Hotel"]["stays_in_week_nights"]
    )
    assert abs(city_week_mean - 7 / 5) > 0.1


def test_monthly_trends_zero_fill_missing_months_in_calendar_order(
    golden_charts: dict, golden_expected: dict
) -> None:
    trace = _traces(golden_charts["monthly_trends"])[0]

    assert trace["x"] == golden_expected["monthly_trends"]["months"]
    assert trace["y"] == golden_expected["monthly_trends"]["bookings"]
    assert len(trace["x"]) == 12
    assert trace["x"] != sorted(trace["x"])  # calendar order, not alphabetical


def test_lead_time_trends_are_chronological_and_match_golden_means(
    golden_charts: dict, golden_expected: dict
) -> None:
    trace = _traces(golden_charts["lead_time_dist"])[0]
    dates = [_date_key(value) for value in trace["x"]]
    expected = golden_expected["lead_time_by_period"]

    assert dates == [period["date"] for period in expected]
    assert trace["y"] == pytest.approx([period["avg_lead_time"] for period in expected])


def test_golden_dataset_with_missing_values_returns_all_seven_parseable_charts(
    patch_read_sql, golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    patch_read_sql(golden_df)
    result = asyncio.run(analytics.generate_analytics())

    assert set(result) == _EXPECTED_CHART_KEYS | {"kpi_summary"}
    for name in _EXPECTED_CHART_KEYS:
        assert _traces(result[name]), name

    # Blank values are present in the source, but neither chart crashes.
    assert int(golden_df["country"].isna().sum()) == len(
        golden_expected["missing_values"]["blank_country_rows"]
    )
    assert int(golden_df["adr"].isna().sum()) == len(
        golden_expected["missing_values"]["blank_adr_rows"]
    )


def test_empty_dataset_returns_404_with_safe_detail(
    patch_read_sql, empty_df: pd.DataFrame, golden_expected: dict
) -> None:
    patch_read_sql(empty_df)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(analytics.generate_analytics())

    error = exc_info.value
    assert error.status_code == golden_expected["empty_dataset"]["status_code"]
    assert error.detail == golden_expected["empty_dataset"]["detail"]
    assert "password" not in str(error.detail).lower()


def test_null_stay_counts_match_golden_means_and_the_sql_twin(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """F7: NaN nights are zero-filled before the mean, as SQL COALESCE does.

    The golden zero-stay row is already 0/0, so replacing its counts with NaN
    must leave every expected mean unchanged. Before the fix Pandas excluded
    the row from the week/weekend means while ``total_stay`` included it as 0,
    so the dashboard and SQL disagreed and week + weekend != total.
    """
    frame = golden_df.copy()
    row_index = golden_expected["zero_stay_row"]["row_index"]
    frame.loc[row_index, "stays_in_week_nights"] = float("nan")
    frame.loc[row_index, "stays_in_weekend_nights"] = float("nan")

    prepared = metrics.prepare_bookings(frame)
    assert prepared.loc[row_index, "stays_in_week_nights"] == 0
    assert prepared.loc[row_index, "stays_in_weekend_nights"] == 0
    assert (
        prepared["stays_in_week_nights"] + prepared["stays_in_weekend_nights"]
        == prepared["total_stay"]
    ).all()

    city = metrics.stay_by_hotel(frame).set_index("hotel").loc["City Hotel"]
    expected = golden_expected["stay_by_hotel"]["City Hotel"]
    for column in ("stays_in_week_nights", "stays_in_weekend_nights"):
        assert city[column] == pytest.approx(expected[column])
    assert city["total_stay"] == pytest.approx(
        expected["stays_in_week_nights"] + expected["stays_in_weekend_nights"]
    )
    assert city["stays_in_week_nights"] + city["stays_in_weekend_nights"] == pytest.approx(
        city["total_stay"]
    )

    sql = str(
        repository.build_stay_by_hotel_select().compile(compile_kwargs={"literal_binds": True})
    ).lower()
    assert sql.count("coalesce") >= 2  # both stay columns coalesced before avg
    assert pd.isna(frame.loc[row_index, "stays_in_week_nights"])  # caller's frame untouched
