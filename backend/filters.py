"""Pure, shared row filtering for the dashboard and RAG read paths.

Filters are validated once by ``schemas.AnalyticsFilters``; this module only
applies them to an in-memory DataFrame. It never reads a database, calls a
network service or mutates process state. Month numbers, the January fallback
for unknown months and all downstream sorting/null rules stay in
``backend.metrics``: callers feed the result of :func:`apply_filters` to those
metrics so both paths derive identical numbers. Date ranges use the shared
``schemas.arrival_month_key`` so the Pandas and SQL paths compare the same
year/month key.
"""

import pandas as pd

import metrics
from schemas import AnalyticsFilters, arrival_month_key


def _is_blank(value: object) -> bool:
    """Return True for whitespace-only strings; NaN/None is handled separately."""
    return isinstance(value, str) and not value.strip()


def _arrival_keys(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Return a validity mask and year/month keys for arrival-date ranges.

    Rows with a missing/unparseable year or a null/blank month are marked
    invalid, so they are excluded while a date filter is active. Unknown month
    names still use ``metrics.month_number`` (January fallback) for the key, but
    null/blank values never fall back to January for filtering.
    """
    years = pd.to_numeric(df["arrival_date_year"], errors="coerce")
    months = df["arrival_date_month"]
    valid = years.notna() & ~months.isna() & ~months.map(_is_blank)
    keys = years * 12 + (months.map(metrics.month_number) - 1)
    return valid, keys


def apply_filters(
    df: pd.DataFrame, filters: AnalyticsFilters | None = None
) -> pd.DataFrame:
    """Return a filtered copy of ``df`` without mutating the caller's frame.

    Exact-match filters (hotel, country, market segment, dataset version),
    equality filters (year, cancellation) and the month range follow the same
    contract as before. An ISO arrival-date range is mapped to a monotonic
    year/month key via :func:`schemas.arrival_month_key`; day precision is not
    available in the booking data. When a filter is active, rows whose filtered
    column is null or blank are excluded: exact and equality matching already
    does this, month ranges drop null/blank months explicitly, and date ranges
    require both a usable year and a non-blank month. A filter on a column that
    is absent from the frame is ignored, matching the existing hotel/country
    behaviour.
    """
    result = df.copy()
    if filters is None:
        return result

    if filters.hotel is not None and "hotel" in result.columns:
        result = result[result["hotel"] == filters.hotel]
    if filters.country is not None and "country" in result.columns:
        result = result[result["country"] == filters.country]
    if (
        filters.market_segment is not None
        and "market_segment" in result.columns
    ):
        result = result[result["market_segment"] == filters.market_segment]
    if (
        filters.dataset_version is not None
        and "dataset_version" in result.columns
    ):
        result = result[result["dataset_version"] == filters.dataset_version]
    if filters.arrival_date_year is not None and "arrival_date_year" in result.columns:
        years = pd.to_numeric(result["arrival_date_year"], errors="coerce")
        result = result[years == filters.arrival_date_year]
    if filters.is_canceled is not None and "is_canceled" in result.columns:
        canceled = pd.to_numeric(result["is_canceled"], errors="coerce")
        result = result[canceled == filters.is_canceled]

    month_active = filters.month_from is not None or filters.month_to is not None
    if month_active and "arrival_date_month" in result.columns:
        raw_months = result["arrival_date_month"]
        months = raw_months.map(metrics.month_number)
        mask = ~raw_months.isna() & ~raw_months.map(_is_blank)
        if filters.month_from is not None:
            mask &= months >= filters.month_from
        if filters.month_to is not None:
            mask &= months <= filters.month_to
        result = result[mask]

    date_active = (
        filters.arrival_date_from is not None
        or filters.arrival_date_to is not None
    )
    if (
        date_active
        and "arrival_date_year" in result.columns
        and "arrival_date_month" in result.columns
    ):
        valid, keys = _arrival_keys(result)
        mask = valid
        if filters.arrival_date_from is not None:
            mask &= keys >= arrival_month_key(filters.arrival_date_from)
        if filters.arrival_date_to is not None:
            mask &= keys <= arrival_month_key(filters.arrival_date_to)
        result = result[mask]

    return result
