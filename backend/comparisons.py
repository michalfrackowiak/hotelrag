"""Pure comparison helpers built on the shared metric layer.

Every function in this module takes a DataFrame and returns a plain dictionary;
none of them reads the database, calls a network service or mutates its input.
Values are always obtained from ``backend.metrics`` (the same functions the
charts and the RAG documents use), so a comparison can never disagree with a
dashboard figure. Percent changes are omitted when the baseline is zero or
missing: division by zero is never attempted and unavailable figures are never
invented.
"""

import math

import pandas as pd

import metrics
from filters import apply_filters
from schemas import AnalyticsFilters

# The metrics a comparison can be requested for. ``schemas.ComparisonRequest``
# validates against this same tuple (imported lazily to avoid a circular import).
SUPPORTED_METRICS: tuple[str, ...] = (
    "revenue",
    "cancellation_rate",
    "adr",
    "lead_time",
    "bookings",
    "avg_stay",
    "revpar",
    "occupancy",
)

_DIMENSION_COLUMNS = {
    "hotel": "hotel",
    "country": "country",
    "segment": "market_segment",
}

# Keys of ``metrics.kpi_summary`` for metrics without a dedicated period frame.
_KPI_KEYS = {
    "adr": "adr",
    "lead_time": "avg_lead_time",
    "bookings": "bookings",
    "avg_stay": "avg_stay",
    "revpar": "revpar",
    "occupancy": "occupancy",
}


def _validate_metric(metric: object) -> str:
    """Normalize and validate a metric name without touching any data."""
    name = metric.strip() if isinstance(metric, str) else metric
    if name not in SUPPORTED_METRICS:
        raise ValueError(f"Unsupported comparison metric: {metric!r}")
    return name


def _metric_title(metric: str) -> str:
    """Return a human-readable metric name for labels."""
    return metric.replace("_", " ").title()


def _resolved_filters(filters: AnalyticsFilters | dict | None):
    """Accept the shared filter model or a plain dict of the same fields."""
    if isinstance(filters, dict):
        return AnalyticsFilters(**filters)
    return filters


def _filtered_frame(df: pd.DataFrame, filters: AnalyticsFilters | dict | None) -> pd.DataFrame:
    """Return a filtered copy; the caller's frame is never modified."""
    return apply_filters(df, _resolved_filters(filters))


def _period_keys(period: dict) -> tuple[int | None, int | None]:
    """Read year/month from a period dict, accepting the CSV column names too."""
    year = period.get("year", period.get("arrival_date_year"))
    month = period.get("month", period.get("arrival_date_month"))
    try:
        normalized_year = int(year) if year is not None and not pd.isna(year) else None
    except (TypeError, ValueError):
        normalized_year = None
    if month is None or (isinstance(month, float) and math.isnan(month)):
        return normalized_year, None
    if isinstance(month, bool):
        return normalized_year, None
    if isinstance(month, int):
        return normalized_year, month if 1 <= month <= 12 else None
    if isinstance(month, str):
        number = metrics.month_number(month)
        return normalized_year, number
    return normalized_year, None


def _select_period(
    df: pd.DataFrame, year: int | None, month: int | None
) -> pd.DataFrame:
    """Return the rows of ``df`` in the requested arrival year/month."""
    prepared = metrics.prepare_bookings(df)
    if year is not None:
        years = pd.to_numeric(prepared["arrival_date_year"], errors="coerce")
        prepared = prepared[years == year]
    if month is not None:
        months = prepared["arrival_date_month"].map(metrics.month_number)
        prepared = prepared[months == month]
    return prepared


def _metric_value(
    df: pd.DataFrame,
    metric: str,
    year: int | None = None,
    month: int | None = None,
) -> float | None:
    """Compute one value using only the canonical functions in ``metrics``."""
    if year is not None or month is not None:
        subset = _select_period(df, year, month)
    else:
        subset = metrics.prepare_bookings(df)

    if metric == "revenue":
        frame = metrics.revenue_by_period(subset)
        return float(frame["total_revenue"].sum()) if not frame.empty else 0.0
    if metric == "cancellation_rate":
        frame = metrics.cancellation_rate_by_period(subset)
        if frame.empty:
            return 0.0
        bookings = int(frame["total_bookings"].sum())
        if bookings == 0:
            return 0.0
        return float(frame["cancellations"].sum()) / bookings * 100

    value = metrics.kpi_summary(subset)[_KPI_KEYS[metric]]
    return float(value) if value is not None else None


def _safe_absolute(current: float | None, baseline: float | None) -> float | None:
    """Return the signed difference, or None when either side is unavailable."""
    if current is None or baseline is None:
        return None
    return float(current - baseline)


def _safe_percent(current: float | None, baseline: float | None) -> float | None:
    """Return a percentage change, or None for a zero/missing baseline."""
    if current is None or baseline is None or baseline == 0:
        return None
    change = (current - baseline) / baseline * 100
    return float(change) if math.isfinite(change) else None


def _period_text(period: dict) -> str:
    """Render one period dict as a short label such as ``March 2016``."""
    year, month = _period_keys(period)
    if month is not None:
        name = metrics.MONTH_ORDER[month - 1]
        return f"{name} {year}" if year is not None else name
    return str(year) if year is not None else "all periods"


def _result(
    *,
    metric: str,
    kind: str,
    label: str,
    current_value: float | None = None,
    baseline_value: float | None = None,
    available: bool = True,
    message: str | None = None,
    overall_value: float | None = None,
    rows: list[dict] | None = None,
) -> dict:
    """Build the common result shape returned by every public function."""
    return {
        "metric": metric,
        "kind": kind,
        "label": label,
        "current_value": current_value,
        "baseline_value": baseline_value,
        "absolute_change": _safe_absolute(current_value, baseline_value),
        "percent_change": _safe_percent(current_value, baseline_value),
        "available": available,
        "message": message,
        "overall_value": overall_value,
        "rows": rows or [],
    }


def _unavailable(metric: str, kind: str, message: str) -> dict:
    """Return an explicit, empty result when no comparison can be made."""
    return _result(
        metric=metric,
        kind=kind,
        label=f"{_metric_title(metric)} {kind} comparison unavailable",
        available=False,
        message=message,
    )


def compare_periods(
    df: pd.DataFrame,
    metric: str,
    current: dict,
    baseline: dict,
    filters: AnalyticsFilters | dict | None = None,
) -> dict:
    """Compare ``metric`` between two arrival periods.

    ``current`` and ``baseline`` accept ``year``/``month`` keys (1..12 or a full
    month name); the CSV column names ``arrival_date_year`` /
    ``arrival_date_month`` work too. Values come from the shared metric layer,
    and a zero or absent baseline yields ``percent_change=None`` rather than a
    divide-by-zero error. The input frame is never mutated.
    """
    name = _validate_metric(metric)
    bookings = _filtered_frame(df, filters)

    current_year, current_month = _period_keys(current)
    baseline_year, baseline_month = _period_keys(baseline)
    current_value = _metric_value(bookings, name, current_year, current_month)
    baseline_value = _metric_value(bookings, name, baseline_year, baseline_month)

    return _result(
        metric=name,
        kind="period_comparison",
        label=(
            f"{_metric_title(name)}: {_period_text(current)} vs "
            f"{_period_text(baseline)}"
        ),
        current_value=current_value,
        baseline_value=baseline_value,
        available=True,
    )


def year_over_year(
    df: pd.DataFrame,
    metric: str,
    year: int,
    baseline_year: int,
    filters: AnalyticsFilters | dict | None = None,
) -> dict:
    """Compare one arrival year with another using the shared metrics."""
    result = compare_periods(
        df, metric, {"year": year}, {"year": baseline_year}, filters
    )
    result["kind"] = "year_over_year"
    result["label"] = (
        f"{_metric_title(result['metric'])} year-over-year: {year} vs {baseline_year}"
    )
    return result


def period_over_period(
    df: pd.DataFrame,
    metric: str,
    year: int,
    month: int,
    baseline_year: int,
    baseline_month: int,
    filters: AnalyticsFilters | dict | None = None,
) -> dict:
    """Compare one arrival month with another using the shared metrics."""
    result = compare_periods(
        df,
        metric,
        {"year": year, "month": month},
        {"year": baseline_year, "month": baseline_month},
        filters,
    )
    result["kind"] = "period_over_period"
    result["label"] = (
        f"{_metric_title(result['metric'])} period-over-period: "
        f"{_period_text({'year': year, 'month': month})} vs "
        f"{_period_text({'year': baseline_year, 'month': baseline_month})}"
    )
    return result


def compare_dimension(
    df: pd.DataFrame,
    metric: str,
    dimension: str,
    filters: AnalyticsFilters | dict | None = None,
) -> dict:
    """Compare ``metric`` across hotel, country or market segment.

    Each group is compared with the leading group (sorted by value, then name)
    so the result contains pairwise absolute and percentage changes without
    inventing anything. A missing dimension column (or no usable values) yields
    an explicit unavailable result with no figures. The input is never mutated.
    """
    name = _validate_metric(metric)
    column = _DIMENSION_COLUMNS.get(dimension)
    if column is None:
        return _unavailable(name, str(dimension), f"Unsupported dimension: {dimension}")

    bookings = _filtered_frame(df, filters)
    if bookings.empty or column not in bookings.columns:
        return _unavailable(
            name, str(dimension), f"{column} data is unavailable for this dataset"
        )

    values = bookings[column].astype("string").str.strip()
    keep = (values.notna() & (values != "")).fillna(False)
    if not bool(keep.any()):
        return _unavailable(
            name, str(dimension), f"{column} has no usable values in this dataset"
        )

    groups: list[tuple[str, float | None]] = []
    for group in values[keep].astype(object).unique():
        value = _metric_value(bookings[(values == group).fillna(False)], name)
        groups.append((str(group), value))
    groups.sort(
        key=lambda item: (
            item[1] is None,
            -(item[1] if item[1] is not None else 0.0),
            item[0],
        )
    )

    baseline_group, baseline_value = groups[0]
    if baseline_value is None:
        return _unavailable(
            name, str(dimension), f"no usable {name} values in this dataset"
        )
    overall_value = _metric_value(bookings, name)
    rows = [
        {
            "group": group,
            "value": value,
            "absolute_change": _safe_absolute(value, baseline_value),
            "percent_change": _safe_percent(value, baseline_value),
            "label": f"{_metric_title(name)}: {group} vs {baseline_group}",
        }
        for group, value in groups
    ]

    return _result(
        metric=name,
        kind=str(dimension),
        label=f"{_metric_title(name)} by {dimension} vs {baseline_group}",
        current_value=overall_value,
        baseline_value=baseline_value,
        available=True,
        overall_value=overall_value,
        rows=rows,
    )
