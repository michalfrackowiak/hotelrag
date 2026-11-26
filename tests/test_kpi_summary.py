"""Tests for the headline KPI summary and its exposure through /analytics.

Expected values are recomputed from the golden CSV with the standard library so
the test does not reuse the DataFrame helpers it is meant to check. The endpoint
test also verifies that the seven existing chart keys and their Plotly data are
left untouched by the new ``kpi_summary`` field.
"""

import asyncio
import csv
import json
from pathlib import Path

import pandas as pd
import pytest

import analytics
import metrics
from schemas import AnalyticsResponse

_GOLDEN_CSV = Path(__file__).resolve().parent / "fixtures" / "golden_bookings.csv"

_CHART_KEYS = {
    "revenue_trend",
    "cancellation_rate",
    "geographical_dist",
    "lead_time_dist",
    "adr_distribution",
    "stay_duration",
    "monthly_trends",
}


def _golden_values() -> dict[str, float | int]:
    """Hand-compute the KPIs from the CSV using only the standard library."""
    with _GOLDEN_CSV.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    revenues = [float(row["revenue"]) for row in rows]
    # One row has a blank ADR; it is excluded from the mean, as documented.
    adrs = [float(row["adr"]) for row in rows if row["adr"].strip()]
    lead_times = [int(row["lead_time"]) for row in rows]
    stays = [
        int(row["stays_in_week_nights"]) + int(row["stays_in_weekend_nights"])
        for row in rows
    ]
    cancellations = sum(int(row["is_canceled"]) for row in rows)

    return {
        "total_revenue": sum(revenues),
        "adr": sum(adrs) / len(adrs),
        "bookings": len(rows),
        "cancellation_rate": cancellations / len(rows) * 100,
        "avg_lead_time": sum(lead_times) / len(lead_times),
        "avg_stay": sum(stays) / len(stays),
    }


def test_kpi_summary_matches_hand_computed_golden_values(golden_df: pd.DataFrame) -> None:
    """Every available KPI agrees with the stdlib calculation over the CSV."""
    expected = _golden_values()
    original = golden_df.copy(deep=True)
    summary = metrics.kpi_summary(golden_df)

    for key, value in expected.items():
        assert summary[key] == pytest.approx(value), key

    # Literal cross-checks so a shared bug in both calculations is visible.
    assert summary["total_revenue"] == 2565.0
    assert summary["bookings"] == 12
    assert summary["adr"] == pytest.approx(980 / 11)
    assert summary["cancellation_rate"] == pytest.approx(100 / 3)
    assert summary["avg_lead_time"] == pytest.approx(65.0)
    assert summary["avg_stay"] == pytest.approx(25 / 12)

    pd.testing.assert_frame_equal(golden_df, original)


def test_revpar_and_occupancy_are_none_without_room_data(
    golden_df: pd.DataFrame,
) -> None:
    """Nights stayed are demand, not supply: no room data means no RevPAR."""
    assert "available_rooms" not in golden_df.columns
    summary = metrics.kpi_summary(golden_df)

    assert summary["revpar"] is None
    assert summary["occupancy"] is None


def test_revpar_and_occupancy_use_supply_when_present(
    golden_df: pd.DataFrame,
) -> None:
    """With an available-room denominator both metrics are computed, not guessed."""
    with_rooms = golden_df.copy()
    with_rooms["available_rooms"] = 10.0
    summary = metrics.kpi_summary(with_rooms)

    assert summary["revpar"] == pytest.approx(2565.0 / 10)
    assert summary["occupancy"] == pytest.approx(25.0 / 10 * 100)

    # Supply is one scalar: skip zero, then use the first valid value even when
    # later rows differ. It is never summed across booking rows.
    mixed = golden_df.copy()
    mixed["available_rooms"] = [0.0, 5.0] + [10.0] * 10
    assert metrics.kpi_summary(mixed)["revpar"] == pytest.approx(2565.0 / 5)

    # A zero/unusable denominator is not a valid basis for either metric.
    without_supply = golden_df.copy()
    without_supply["available_rooms"] = 0.0
    invalid = metrics.kpi_summary(without_supply)
    assert invalid["revpar"] is None
    assert invalid["occupancy"] is None


def test_empty_and_missing_column_data_return_safe_defaults(
    empty_df: pd.DataFrame,
) -> None:
    """Empty or partial frames produce zeros/None without raising."""
    for frame in (empty_df, pd.DataFrame()):
        summary = metrics.kpi_summary(frame)
        assert summary["total_revenue"] == 0.0
        assert summary["bookings"] == 0
        assert summary["cancellation_rate"] == 0.0
        assert summary["adr"] is None
        assert summary["avg_lead_time"] is None
        assert summary["avg_stay"] is None
        assert summary["revpar"] is None
        assert summary["occupancy"] is None

    partial = metrics.kpi_summary(pd.DataFrame({"revenue": [1.0, 2.0]}))
    assert partial["total_revenue"] == 3.0
    assert partial["bookings"] == 2
    assert partial["cancellation_rate"] == 0.0
    assert partial["adr"] is None
    assert partial["avg_lead_time"] is None
    assert partial["avg_stay"] is None
    assert partial["revpar"] is None
    assert partial["occupancy"] is None


@pytest.fixture
def analytics_payload(patch_read_sql, golden_df: pd.DataFrame) -> dict:
    """Call the real endpoint once against the golden DataFrame."""
    patch_read_sql(golden_df)
    return asyncio.run(analytics.generate_analytics())


def test_analytics_response_adds_kpi_summary_without_changing_charts(
    analytics_payload: dict, golden_expected: dict
) -> None:
    """The response has eight keys: the seven charts plus the KPI summary."""
    assert set(analytics_payload) == _CHART_KEYS | {"kpi_summary"}

    for name in _CHART_KEYS:
        assert isinstance(analytics_payload[name], str)
        assert json.loads(analytics_payload[name])["data"]

    revenue_trace = json.loads(analytics_payload["revenue_trend"])["data"][0]
    assert revenue_trace["y"] == pytest.approx(
        [period["total_revenue"] for period in golden_expected["revenue_by_period"]]
    )

    summary = analytics_payload["kpi_summary"]
    expected = _golden_values()
    for key, value in expected.items():
        assert summary[key] == pytest.approx(value), key
    assert summary["revpar"] is None
    assert summary["occupancy"] is None

    validated = AnalyticsResponse.model_validate(analytics_payload)
    assert validated.kpi_summary.bookings == 12
    assert validated.kpi_summary.revpar is None
    assert validated.kpi_summary.occupancy is None
    assert set(validated.model_dump()) == _CHART_KEYS | {"kpi_summary"}
