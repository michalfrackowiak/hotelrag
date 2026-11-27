"""Hermetic tests for CSV/HTML export.

No PostgreSQL, Ollama or network access is used: the repository read is patched
to return the golden fixture DataFrame, and a minimal in-process FastAPI app
registers only the export router. This keeps the tests independent of the main
application's router registration.
"""

import csv
import io
import re
from datetime import datetime
from pathlib import Path

import data_protection
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import export
import repository
from config import settings

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_ERROR_KEYS = {"detail", "code", "request_id"}


@pytest.fixture
def golden_df() -> pd.DataFrame:
    """The hand-crafted 12-row golden booking dataset."""
    return pd.read_csv(_FIXTURES / "golden_bookings.csv")


@pytest.fixture
def client() -> TestClient:
    """In-process client with only the export router registered."""
    app = FastAPI()
    app.include_router(export.router)
    return TestClient(app)


@pytest.fixture
def patch_rows(monkeypatch: pytest.MonkeyPatch, golden_df: pd.DataFrame):
    """Redirect the repository read to a fixture copy; return a re-patcher."""

    def _patch(rows: pd.DataFrame | None = None) -> None:
        frame = golden_df if rows is None else rows
        monkeypatch.setattr(
            repository,
            "fetch_filtered_bookings",
            lambda *args, **kwargs: frame.copy(),
        )

    _patch()
    return _patch


def _comment_metadata(text: str) -> dict[str, str]:
    """Parse the ``#,key: value`` metadata rows from a CSV export."""
    metadata: dict[str, str] = {}
    for row in csv.reader(io.StringIO(text)):
        if row and row[0] == "#":
            key, _, value = row[1].partition(":")
            metadata[key.strip()] = value.strip()
    return metadata


def _csv_table(text: str) -> list[list[str]]:
    """Return the non-comment CSV rows (header plus data)."""
    return [row for row in csv.reader(io.StringIO(text)) if row and row[0] != "#"]


def _html_row_table(body: str) -> str:
    """Isolate the row-level ``Filtered bookings`` table from an HTML report."""
    match = re.search(r"<h2>Filtered bookings[^<]*</h2>(.*?)<h2>", body, re.DOTALL)
    assert match is not None
    return match.group(1)


def _assert_error(response, status: int, code: str) -> dict:
    """Assert the unified safe error shape and return the decoded body."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == _ERROR_KEYS
    assert body["code"] == code
    assert isinstance(body["detail"], str) and body["detail"]
    assert "Traceback" not in response.text
    return body


# --- CSV ---------------------------------------------------------------------


def test_csv_export_has_metadata_header_and_only_filtered_rows(
    client: TestClient, patch_rows
) -> None:
    response = client.post("/export", json={"format": "csv", "filters": {"hotel": "City Hotel"}})

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert re.fullmatch(
        r'attachment; filename="hotel-export-\d{8}T\d{6}Z\.csv"',
        response.headers["content-disposition"],
    )

    metadata = _comment_metadata(response.text)
    assert metadata["dataset_version"] == settings.dataset_version
    assert metadata["source"] == settings.dataset_source
    assert metadata["app_version"]
    assert "City Hotel" in metadata["filters"]
    assert "month" not in metadata["filters"]
    assert "revenue" in metadata["metric_definitions"]
    assert "adr" in metadata["metric_definitions"]
    assert "cancellation_rate" in metadata["metric_definitions"]
    generated = datetime.fromisoformat(metadata["generated_at"])
    assert generated.tzinfo is not None
    assert metadata["row_level_columns"] == ", ".join(export.allowed_export_columns())
    assert "adr" not in metadata["row_level_columns"].split(", ")
    assert "revenue" not in metadata["row_level_columns"].split(", ")
    assert metadata["row_limit"] == str(export.DEFAULT_MAX_ROWS)

    table = _csv_table(response.text)
    assert table[0] == list(export.allowed_export_columns())
    assert "adr" not in table[0]
    assert "revenue" not in table[0]
    data = table[1:]
    assert len(data) == 6  # six City Hotel rows in the golden fixture
    assert {row[0] for row in data} == {"City Hotel"}


def test_csv_export_caps_rows_and_validates_max_rows(client: TestClient, patch_rows) -> None:
    bounded = client.post("/export", json={"format": "csv", "max_rows": 3})
    assert bounded.status_code == 200, bounded.text
    assert len(_csv_table(bounded.text)) - 1 == 3
    assert _comment_metadata(bounded.text)["row_limit"] == "3"

    for invalid in (0, -1, export.MAX_EXPORT_ROWS + 1, True):
        response = client.post("/export", json={"format": "csv", "max_rows": invalid})
        assert response.status_code == 422, response.text


def test_csv_export_handles_empty_result(client: TestClient, patch_rows) -> None:
    empty = pd.DataFrame(columns=list(repository.ANALYTICAL_COLUMNS))
    patch_rows(empty)

    response = client.post("/export", json={"format": "csv"})

    assert response.status_code == 200, response.text
    assert _csv_table(response.text) == [list(export.allowed_export_columns())]


def test_csv_row_columns_are_derived_from_the_policy(client: TestClient, patch_rows) -> None:
    """The export header follows exportable_columns(), not repository order alone."""
    assert export.allowed_export_columns() == data_protection.export_columns(
        repository.ANALYTICAL_COLUMNS
    )
    for name in ("adr", "revenue", "id", "arrival_date_day_of_month"):
        assert name not in export.allowed_export_columns()

    response = client.post("/export", json={"format": "csv"})
    assert response.status_code == 200, response.text
    assert set(_csv_table(response.text)[0]) == set(export.allowed_export_columns())


def test_changed_policy_changes_csv_columns_and_rounds_reviewed_values(
    client: TestClient, patch_rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry change takes effect without touching export.py."""
    allowed = tuple(name for name in data_protection.exportable_columns() if name != "hotel")
    monkeypatch.setattr(data_protection, "exportable_columns", lambda: (*allowed, "adr"))

    assert "hotel" not in export.allowed_export_columns()
    assert "adr" in export.allowed_export_columns()

    rows = pd.DataFrame(
        [
            {
                "hotel": "Resort Hotel",
                "adr": 123.45,
                "revenue": 999.0,
                "is_canceled": 0,
                "lead_time": 10,
                "arrival_date_year": 2015,
                "arrival_date_month": "July",
                "stays_in_week_nights": 2,
                "stays_in_weekend_nights": 0,
                "country": "GBR",
                "market_segment": "Transient",
                "dataset_version": "dev",
            }
        ]
    )
    patch_rows(rows)

    response = client.post("/export", json={"format": "csv"})
    assert response.status_code == 200, response.text
    table = _csv_table(response.text)
    assert "hotel" not in table[0]
    assert "adr" in table[0]
    assert "123.45" not in response.text  # sensitive value is rounded by the policy
    assert "120" in table[1][table[0].index("adr")]


# --- HTML --------------------------------------------------------------------


def test_html_export_escapes_filter_and_data_values(client: TestClient, patch_rows) -> None:
    hostile = '"><script>alert(1)</script>'
    rows = pd.DataFrame(
        [
            {
                "hotel": hostile,
                "is_canceled": 0,
                "lead_time": 10,
                "arrival_date_year": 2015,
                "arrival_date_month": "July",
                "adr": 100.0,
                "stays_in_week_nights": 2,
                "stays_in_weekend_nights": 0,
                "country": "<img src=x onerror=alert(2)>",
                "revenue": 200.0,
                "market_segment": "Transient",
                "dataset_version": "dev",
            }
        ]
    )
    patch_rows(rows)

    response = client.post("/export", json={"format": "html", "filters": {"hotel": hostile}})

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")
    assert re.fullmatch(
        r'attachment; filename="hotel-export-\d{8}T\d{6}Z\.html"',
        response.headers["content-disposition"],
    )
    body = response.text
    assert "<script>" not in body
    assert "<img src=x" not in body
    assert "&lt;script&gt;" in body
    assert "&lt;img src=x onerror=alert(2)&gt;" in body
    assert "javascript:" not in body
    assert "<script" not in body.lower()


def test_html_export_has_kpis_definitions_and_optional_static_chart_tables(
    client: TestClient, patch_rows
) -> None:
    plain = client.post("/export", json={"format": "html"})
    assert plain.status_code == 200, plain.text
    assert "KPI summary" in plain.text
    assert "Metric definitions" in plain.text
    assert "cancellation_rate" in plain.text
    assert "Cancellation rate" in plain.text
    assert "not available" in plain.text  # no supply data in the golden fixture
    assert "Chart data tables" not in plain.text

    with_charts = client.post("/export", json={"format": "html", "include_charts": True})
    assert with_charts.status_code == 200, with_charts.text
    assert "Chart data tables" in with_charts.text
    assert "Revenue by period" in with_charts.text
    assert "Bookings by month" in with_charts.text
    assert "<script" not in with_charts.text.lower()


def test_html_export_keeps_aggregate_kpis_without_row_level_sensitive_columns(
    client: TestClient, patch_rows
) -> None:
    response = client.post("/export", json={"format": "html"})
    assert response.status_code == 200, response.text
    body = response.text

    # Aggregates are allowed by the policy and still use the raw sensitive data.
    for label in (
        "Total revenue (EUR)",
        "ADR (EUR per night)",
        "RevPAR (EUR per available room)",
    ):
        assert f"<td>{label}</td>" in body
    assert "2565.00" in body  # total revenue of the golden fixture

    row_table = _html_row_table(body)
    assert "<th>hotel</th>" in row_table
    assert "<th>adr</th>" not in row_table
    assert "<th>revenue</th>" not in row_table


def test_html_export_reports_provenance_fields(client: TestClient, patch_rows) -> None:
    response = client.post(
        "/export",
        json={"format": "html", "filters": {"country": "GBR"}},
    )

    assert response.status_code == 200, response.text
    body = response.text
    assert settings.dataset_version in body
    assert settings.dataset_source in body
    assert "app_version" in body
    assert "generated_at" in body
    assert "GBR" in body
    assert "metric_definitions" in body
    assert "row_level_columns" in body
    stamp = re.search(r"<dt>generated_at</dt><dd>([^<]+)</dd>", body)
    assert stamp is not None
    generated = datetime.fromisoformat(stamp.group(1))
    assert generated.tzinfo is not None  # UTC ISO-8601 timestamp


# --- Errors ------------------------------------------------------------------


def test_pdf_is_unsupported_with_stable_error_code(client: TestClient) -> None:
    response = client.post("/export", json={"format": "pdf"})

    body = _assert_error(response, 400, "unsupported_format")
    assert "PDF" in body["detail"]


def test_unknown_format_is_a_validation_error(client: TestClient) -> None:
    response = client.post("/export", json={"format": "spreadsheet"})

    assert response.status_code == 422, response.text


def test_repository_failure_returns_safe_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "postgresql://user:hunter2@internal-host/hotel"

    def fail(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(repository, "fetch_filtered_bookings", fail)

    response = client.post("/export", json={"format": "csv"})

    body = _assert_error(response, 500, "internal_error")
    assert secret not in str(body)
    assert secret not in response.text
    assert "RuntimeError" not in response.text


def test_payload_cap_returns_safe_error(
    client: TestClient, patch_rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export, "MAX_EXPORT_BYTES", 10)

    response = client.post("/export", json={"format": "csv"})

    _assert_error(response, 413, "payload_too_large")
