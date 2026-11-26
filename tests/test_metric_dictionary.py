"""Tests for the metric dictionary definitions.

These checks keep ``backend/metric_definitions.py`` aligned with the real schema
and with the behavior implemented in ``backend/metrics.py``. The last two tests
use the golden fixtures to verify the documented revenue formula and the
cancellation-rate denominator, including cancelled bookings.
"""

import csv
import re
from dataclasses import fields
from pathlib import Path

import pandas as pd
import pytest

import metrics
from metric_definitions import METRIC_DEFINITIONS, MetricDefinition

EXPECTED_KEYS = {
    "revenue",
    "cancellation_rate",
    "adr",
    "stay_length",
    "date",
    "currency",
    "timezone",
    "canceled_booking",
    "lead_time",
    "supply",
    "revpar",
    "occupancy",
}

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _model_columns() -> set[str]:
    """Read real column names from the SQLAlchemy model source (no DB needed)."""
    source = (_BACKEND_DIR / "models.py").read_text(encoding="utf-8")
    return set(re.findall(r"^[ \t]*([a-z_][a-z0-9_]*):[ \t]*Mapped\[", source, re.MULTILINE))


def _golden_columns() -> set[str]:
    """Read the golden CSV header, which lists the stored data columns."""
    with (_FIXTURES_DIR / "golden_bookings.csv").open(encoding="utf-8", newline="") as handle:
        return set(next(csv.reader(handle)))


def test_all_eight_metrics_are_defined() -> None:
    """Exactly the eight roadmap metrics must have a definition."""
    assert set(METRIC_DEFINITIONS) == EXPECTED_KEYS
    for name, definition in METRIC_DEFINITIONS.items():
        assert isinstance(definition, MetricDefinition)
        assert definition.name == name


def test_every_definition_has_all_required_fields() -> None:
    """No definition may leave a required field blank or use the wrong type."""
    for name, definition in METRIC_DEFINITIONS.items():
        for field in fields(MetricDefinition):
            value = getattr(definition, field.name)
            if field.name == "source_columns":
                assert isinstance(value, tuple), f"{name}.{field.name}"
                assert value, f"{name}.{field.name}"
                assert all(isinstance(column, str) and column.strip() for column in value)
            else:
                assert isinstance(value, str), f"{name}.{field.name}"
                assert value.strip(), f"{name}.{field.name}"


def test_source_columns_are_real_schema_columns() -> None:
    """Definitions must reference columns from models.py / the golden CSV."""
    model_columns = _model_columns()
    golden_columns = _golden_columns()
    assert golden_columns <= model_columns  # fixture is a subset of the real schema

    # Supply/RevPAR/occupancy describe candidate room-supply columns that the
    # current schema does not have; they are documented as unavailable until
    # such a column exists, so only metrics over stored data are checked here.
    semantic_only = {"supply", "revpar", "occupancy"}
    for name, definition in METRIC_DEFINITIONS.items():
        columns = set(definition.source_columns)
        if name in semantic_only:
            assert columns, f"{name} must document its candidate supply columns"
            continue
        assert columns <= model_columns, f"{name} references an unknown column"
        assert columns & golden_columns, f"{name} has no stored data column"


def test_documented_revenue_formula_matches_golden(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """adr * (week + weekend nights) reproduces the golden stored revenue."""
    formula = METRIC_DEFINITIONS["revenue"].formula
    assert "adr" in formula
    assert "stays_in_week_nights" in formula
    assert "stays_in_weekend_nights" in formula

    with_adr = golden_df[golden_df["adr"].notna()]
    derived = with_adr["adr"] * (
        with_adr["stays_in_week_nights"] + with_adr["stays_in_weekend_nights"]
    )
    assert derived.tolist() == pytest.approx(with_adr["revenue"].tolist())

    # Explicit stored values (including the blank-ADR row) are preserved.
    prepared = metrics.prepare_bookings(golden_df)
    assert prepared["revenue"].tolist() == pytest.approx(golden_df["revenue"].tolist())
    without_stored = metrics.prepare_bookings(golden_df.drop(columns=["revenue"]))["revenue"]
    assert without_stored[with_adr.index].tolist() == pytest.approx(
        with_adr["revenue"].tolist()
    )
    assert without_stored[golden_df["adr"].isna()].eq(0.0).all()

    totals = metrics.revenue_by_period(golden_df)["total_revenue"].tolist()
    assert totals == pytest.approx(
        [period["total_revenue"] for period in golden_expected["revenue_by_period"]]
    )


def test_documented_cancellation_denominator_matches_golden(
    golden_df: pd.DataFrame, golden_expected: dict
) -> None:
    """The cancellation rate divides by all bookings, cancelled ones included."""
    definition = METRIC_DEFINITIONS["cancellation_rate"]
    assert "total_bookings" in definition.formula
    assert "is_canceled == 1" in definition.formula
    assert "included" in METRIC_DEFINITIONS["canceled_booking"].canceled_booking_handling

    result = metrics.cancellation_rate_by_period(golden_df)
    expected = golden_expected["cancellation_by_period"]
    assert result["total_bookings"].tolist() == [
        period["total_bookings"] for period in expected
    ]
    assert result["cancellations"].tolist() == [period["cancellations"] for period in expected]
    assert result["cancellation_rate"].tolist() == pytest.approx(
        [period["cancellations"] / period["total_bookings"] * 100 for period in expected]
    )

    # Counting all 12 rows (4 of them cancelled) proves the denominator is not
    # restricted to non-cancelled bookings.
    assert result["total_bookings"].sum() == golden_expected["dataset"]["row_count"]
    assert result["cancellations"].sum() == golden_expected["dataset"]["cancelled_row_count"]
    assert golden_df["is_canceled"].isin([0, 1]).all()
