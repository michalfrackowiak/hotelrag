"""Golden-data tests for the pure comparison layer and ``POST /compare``.

Comparisons reuse the shared metrics, so the expected values below are derived
from the same hand-computed fixtures as the chart tests. Database reads are
patched by the shared ``patch_read_sql`` fixture; no service is contacted.
"""

import asyncio

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import comparisons
import config
import main

_API = config.settings.api_prefix
_RESULT_KEYS = {
    "metric",
    "kind",
    "label",
    "current_value",
    "baseline_value",
    "absolute_change",
    "percent_change",
    "available",
    "message",
    "overall_value",
    "rows",
}
_ERROR_BODY_KEYS = {"detail", "code", "request_id"}


@pytest.fixture
def client() -> TestClient:
    """In-process client that exposes the application's own 500 responses."""
    return TestClient(main.app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# Time-based comparisons
# ---------------------------------------------------------------------------


def test_year_over_year_revenue_matches_golden_totals(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """2016 revenue (1520) vs 2015 revenue (1045) uses the golden period sums."""
    original = golden_df.copy(deep=True)
    result = comparisons.year_over_year(golden_df, "revenue", 2016, 2015)

    baseline = sum(
        row["total_revenue"]
        for row in golden_expected["revenue_by_period"]
        if row["date"].startswith("2015")
    )
    current = sum(
        row["total_revenue"]
        for row in golden_expected["revenue_by_period"]
        if row["date"].startswith("2016")
    )

    assert result["kind"] == "year_over_year"
    assert result["metric"] == "revenue"
    assert result["available"] is True
    assert result["baseline_value"] == pytest.approx(baseline) == 1045.0
    assert result["current_value"] == pytest.approx(current) == 1520.0
    assert result["absolute_change"] == pytest.approx(475.0)
    assert result["percent_change"] == pytest.approx(475.0 / 1045.0 * 100)
    assert isinstance(result["label"], str)
    assert "2016" in result["label"] and "2015" in result["label"]
    pd.testing.assert_frame_equal(golden_df, original)


def test_period_over_period_cancellation_rate_matches_golden(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """July 2015's 1/3 cancellation rate is compared with April 2015's 1/2."""
    result = comparisons.period_over_period(
        golden_df, "cancellation_rate", 2015, 7, 2015, 4
    )
    golden_rates = {
        row["date"]: row["cancellation_rate"]
        for row in golden_expected["cancellation_by_period"]
    }

    assert result["kind"] == "period_over_period"
    assert result["current_value"] == pytest.approx(golden_rates["2015-07-01"])
    assert result["baseline_value"] == pytest.approx(golden_rates["2015-04-01"])
    assert result["absolute_change"] == pytest.approx(
        golden_rates["2015-07-01"] - golden_rates["2015-04-01"]
    )
    assert result["percent_change"] == pytest.approx(-100.0 / 3.0)
    assert "July 2015" in result["label"] and "April 2015" in result["label"]


def test_compare_periods_accepts_month_names_and_shared_filters(
    golden_df: pd.DataFrame,
) -> None:
    """Month names and AnalyticsFilters resolve to the same filtered value."""
    from schemas import AnalyticsFilters

    result = comparisons.compare_periods(
        golden_df,
        "revenue",
        {"arrival_date_year": 2015, "arrival_date_month": "July"},
        {"year": 2015, "month": 4},
        filters=AnalyticsFilters(hotel="Resort Hotel"),
    )

    # Only the July Resort Hotel rows (200 + 200 + 75) vs April's 180.
    assert result["current_value"] == pytest.approx(475.0)
    assert result["baseline_value"] == pytest.approx(180.0)
    assert result["absolute_change"] == pytest.approx(295.0)


def test_percent_change_is_none_when_baseline_is_zero() -> None:
    """A zero baseline yields no percentage, never a divide-by-zero result."""
    frame = pd.DataFrame(
        {
            "hotel": ["City Hotel", "City Hotel"],
            "is_canceled": [0, 0],
            "lead_time": [1, 2],
            "arrival_date_year": [2015, 2016],
            "arrival_date_month": ["January", "February"],
            "adr": [10.0, 20.0],
            "stays_in_week_nights": [0, 1],
            "stays_in_weekend_nights": [0, 0],
            "country": ["GBR", "GBR"],
            "revenue": [0.0, 100.0],
        }
    )

    result = comparisons.compare_periods(frame, "revenue", {"year": 2016}, {"year": 2015})

    assert result["baseline_value"] == 0.0
    assert result["current_value"] == pytest.approx(100.0)
    assert result["absolute_change"] == pytest.approx(100.0)
    assert result["percent_change"] is None
    assert result["available"] is True


# ---------------------------------------------------------------------------
# Dimension comparisons
# ---------------------------------------------------------------------------


def test_hotel_comparison_matches_golden_revenue(golden_df: pd.DataFrame) -> None:
    """Hotel groups use shared revenue totals and change vs the leading group."""
    result = comparisons.compare_dimension(golden_df, "revenue", "hotel")

    assert result["kind"] == "hotel"
    assert result["available"] is True
    assert result["baseline_value"] == pytest.approx(1895.0)  # Resort Hotel
    assert result["current_value"] == pytest.approx(2565.0)  # all bookings
    assert [row["group"] for row in result["rows"]] == ["Resort Hotel", "City Hotel"]
    assert [row["value"] for row in result["rows"]] == pytest.approx([1895.0, 670.0])
    assert result["rows"][0]["absolute_change"] == pytest.approx(0.0)
    assert result["rows"][1]["absolute_change"] == pytest.approx(-1225.0)
    assert result["rows"][1]["percent_change"] == pytest.approx(-1225.0 / 1895.0 * 100)


def test_country_comparison_matches_golden_revenue(golden_df: pd.DataFrame) -> None:
    """Blank countries are excluded, matching metrics.bookings_by_country."""
    result = comparisons.compare_dimension(golden_df, "revenue", "country")

    assert result["kind"] == "country"
    assert result["available"] is True
    assert {row["group"]: row["value"] for row in result["rows"]} == pytest.approx(
        {"GBR": 700.0, "USA": 370.0, "FRA": 255.0, "PRT": 0.0}
    )
    assert [row["group"] for row in result["rows"]][0] == "GBR"
    usa = next(row for row in result["rows"] if row["group"] == "USA")
    assert usa["absolute_change"] == pytest.approx(-330.0)
    assert usa["percent_change"] == pytest.approx(-330.0 / 700.0 * 100)


def test_missing_segment_is_unavailable_without_inventing_figures(
    golden_df: pd.DataFrame,
) -> None:
    """Without a market_segment column, report no figures (fixture now has one)."""
    result = comparisons.compare_dimension(
        golden_df.drop(columns=["market_segment"]), "revenue", "segment"
    )

    assert result["kind"] == "segment"
    assert result["available"] is False
    assert result["rows"] == []
    assert result["current_value"] is None
    assert result["baseline_value"] is None
    assert result["absolute_change"] is None
    assert result["percent_change"] is None
    assert "market_segment" in (result["message"] or "")


# ---------------------------------------------------------------------------
# Empty and invalid inputs
# ---------------------------------------------------------------------------


def test_empty_data_returns_safe_results(empty_df: pd.DataFrame) -> None:
    """No comparison raises or invents numbers for a header-only dataset."""
    yoy = comparisons.year_over_year(empty_df, "revenue", 2016, 2015)
    assert yoy["current_value"] == 0.0
    assert yoy["baseline_value"] == 0.0
    assert yoy["absolute_change"] == 0.0
    assert yoy["percent_change"] is None

    pop = comparisons.period_over_period(empty_df, "cancellation_rate", 2016, 1, 2015, 1)
    assert pop["current_value"] == 0.0
    assert pop["baseline_value"] == 0.0
    assert pop["percent_change"] is None

    hotel = comparisons.compare_dimension(empty_df, "revenue", "hotel")
    assert hotel["available"] is False
    assert hotel["rows"] == []
    assert hotel["current_value"] is None

    columnless = comparisons.year_over_year(pd.DataFrame(), "adr", 2016, 2015)
    assert columnless["current_value"] is None
    assert columnless["baseline_value"] is None
    assert columnless["percent_change"] is None


def test_unsupported_metric_and_dimension_are_explicit() -> None:
    """Invalid requests fail loudly instead of silently returning zero figures."""
    with pytest.raises(ValueError, match="Unsupported comparison metric"):
        comparisons.year_over_year(pd.DataFrame(), "not_a_metric", 2016, 2015)

    result = comparisons.compare_dimension(pd.DataFrame(), "revenue", "unknown")
    assert result["available"] is False
    assert result["rows"] == []
    assert result["percent_change"] is None


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


def test_compare_endpoint_returns_expected_response_shape(
    client: TestClient, patch_read_sql, golden_df: pd.DataFrame
) -> None:
    """The endpoint wraps one ComparisonResult and uses the shared read path."""
    patch_read_sql(golden_df)

    response = client.post(
        f"{_API}/compare",
        json={
            "metric": "revenue",
            "kind": "year_over_year",
            "year": 2016,
            "baseline_year": 2015,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"result"}
    result = body["result"]
    assert set(result) == _RESULT_KEYS
    assert result["metric"] == "revenue"
    assert result["kind"] == "year_over_year"
    assert result["current_value"] == pytest.approx(1520.0)
    assert result["baseline_value"] == pytest.approx(1045.0)
    assert result["absolute_change"] == pytest.approx(475.0)
    assert result["percent_change"] == pytest.approx(475.0 / 1045.0 * 100)
    assert result["available"] is True
    assert result["rows"] == []


def test_compare_endpoint_reports_unavailable_segment_safely(
    client: TestClient, patch_read_sql, golden_df: pd.DataFrame
) -> None:
    """A dimension absent from the data returns an empty, explicit result."""
    patch_read_sql(golden_df.drop(columns=["market_segment"]))

    response = client.post(
        f"{_API}/compare", json={"metric": "revenue", "kind": "segment"}
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["available"] is False
    assert result["rows"] == []
    assert result["current_value"] is None
    assert result["percent_change"] is None


def test_compare_endpoint_rejects_invalid_payloads(client: TestClient) -> None:
    """Unsupported metrics and missing periods use the unified 422 response."""
    for payload in (
        {"metric": "unknown_metric", "kind": "hotel"},
        {"metric": "revenue", "kind": "year_over_year"},
        {"metric": "revenue", "kind": "period_over_period", "year": 2016},
    ):
        response = client.post(f"{_API}/compare", json=payload)
        assert response.status_code == 422
        body = response.json()
        assert set(body) == _ERROR_BODY_KEYS
        assert body["code"] == "validation_error"


def test_compare_endpoint_returns_404_for_empty_data(
    client: TestClient, patch_read_sql, empty_df: pd.DataFrame
) -> None:
    """Empty filtered data uses the same safe 404 as the analytics endpoint."""
    patch_read_sql(empty_df)

    response = client.post(
        f"{_API}/compare", json={"metric": "revenue", "kind": "country"}
    )

    assert response.status_code == 404
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "not_found"
    assert body["detail"] == "No data found"


def test_compare_endpoint_does_not_leak_database_errors(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Internal read failures return the generic 500 payload."""
    secret = "SUPER_SECRET_COMPARISON_CONNECTION_STRING"

    def _explode(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(main.repository.pd, "read_sql", _explode)

    response = client.post(
        f"{_API}/compare", json={"metric": "revenue", "kind": "hotel"}
    )

    assert response.status_code == 500
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "internal_error"
    assert body["detail"] == "Internal server error"
    assert secret not in response.text


def test_endpoint_coroutine_is_directly_callable(
    patch_read_sql, golden_df: pd.DataFrame
) -> None:
    """The coroutine can be exercised like the analytics endpoint's tests do."""
    from schemas import ComparisonRequest

    patch_read_sql(golden_df)
    result = asyncio.run(
        main.generate_comparison(
            ComparisonRequest(
                metric="cancellation_rate",
                kind="period_over_period",
                year=2015,
                month=7,
                baseline_year=2015,
                baseline_month=4,
            )
        )
    )

    assert set(result) == {"result"}
    assert result["result"]["current_value"] == pytest.approx(100.0 / 3)
    assert result["result"]["baseline_value"] == pytest.approx(50.0)
