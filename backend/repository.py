"""Thin repository over the shared SQLAlchemy engine.

Every analytical read goes through here so the dashboard and the RAG insight
rebuild use the same WHERE predicates, column projection and deterministic
ordering. Filter values are always bound parameters, never interpolated into SQL
text. Aggregate/index source reads stay unbounded; row-level consumers must use
the bounded helpers (``fetch_filtered_bookings_page`` / ``fetch_sample_rows``),
which always carry an explicit LIMIT and OFFSET. This module performs no
aggregation in Pandas: the optional ``*_sql`` builders mirror the
column names of their ``metrics.py`` counterparts but group in PostgreSQL. No
connection details or credentials are logged.
"""

from collections.abc import Sequence

import pandas as pd
from models import HotelBooking
from sqlalchemy import Select, bindparam, case, func, select

import metrics
from data_gen import engine
from schemas import AnalyticsFilters, arrival_month_key

# models.py exposes the declarative class, not a module-level Table object.
hotel_bookings = HotelBooking.__table__

# Only the columns the shared metrics actually need; ``id`` is deliberately
# excluded from analytical reads so they are never a full-table SELECT *.
ANALYTICAL_COLUMNS: tuple[str, ...] = (
    "hotel",
    "is_canceled",
    "lead_time",
    "arrival_date_year",
    "arrival_date_month",
    "adr",
    "stays_in_week_nights",
    "stays_in_weekend_nights",
    "country",
    "revenue",
    # Optional global-filter dimensions (nullable; see migration 0003).
    "market_segment",
    "dataset_version",
)

_DEFAULT_SAMPLE_LIMIT = 100
_MAX_SAMPLE_LIMIT = 1000
_MAX_SAMPLE_OFFSET = 100_000
_DEFAULT_TOP_N = 10


def _validate_pagination(limit: int, offset: int) -> None:
    """Bound row-level reads before a statement is ever built.

    ``limit`` must be a positive integer no greater than
    ``_MAX_SAMPLE_LIMIT``; ``offset`` must be a non-negative integer no greater
    than ``_MAX_SAMPLE_OFFSET``. Rejecting bool/float values avoids surprising
    SQLAlchemy coercions, and the caps stop an accidental unbounded scan.
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if not 1 <= limit <= _MAX_SAMPLE_LIMIT:
        raise ValueError(f"limit must be between 1 and {_MAX_SAMPLE_LIMIT}")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise ValueError("offset must be an integer")
    if not 0 <= offset <= _MAX_SAMPLE_OFFSET:
        raise ValueError(f"offset must be between 0 and {_MAX_SAMPLE_OFFSET}")


def _month_number_sql(column):
    """SQL mirror of ``metrics.month_number`` (lower/trim, unknown -> January)."""
    normalized = func.lower(func.trim(column))
    return case(
        *(
            (normalized == name.lower(), number)
            for number, name in enumerate(metrics.MONTH_ORDER, start=1)
        ),
        else_=1,
    )


def apply_filters_to_select(statement: Select, filters: AnalyticsFilters | None) -> Select:
    """Add the shared filter predicates to ``statement`` using bound values."""
    if filters is None:
        return statement

    if filters.hotel is not None:
        statement = statement.where(hotel_bookings.c.hotel == bindparam("p_hotel", filters.hotel))
    if filters.country is not None:
        statement = statement.where(
            hotel_bookings.c.country == bindparam("p_country", filters.country)
        )
    if filters.arrival_date_year is not None:
        statement = statement.where(
            hotel_bookings.c.arrival_date_year
            == bindparam("p_arrival_date_year", filters.arrival_date_year)
        )
    if filters.is_canceled is not None:
        statement = statement.where(
            hotel_bookings.c.is_canceled == bindparam("p_is_canceled", filters.is_canceled)
        )
    if filters.market_segment is not None:
        statement = statement.where(
            hotel_bookings.c.market_segment == bindparam("p_market_segment", filters.market_segment)
        )
    if filters.dataset_version is not None:
        statement = statement.where(
            hotel_bookings.c.dataset_version
            == bindparam("p_dataset_version", filters.dataset_version)
        )

    date_active = filters.arrival_date_from is not None or filters.arrival_date_to is not None
    if date_active:
        year_col = hotel_bookings.c.arrival_date_year
        month_col = hotel_bookings.c.arrival_date_month
        # Null/blank year or month never matches an active date filter.
        statement = statement.where(
            year_col.is_not(None),
            month_col.is_not(None),
            func.trim(month_col) != "",
        )
        # Same year/month key as ``filters._arrival_keys``; the bound values are
        # integer keys, not user text, so nothing is interpolated into SQL.
        key = year_col * 12 + (_month_number_sql(month_col) - 1)
        if filters.arrival_date_from is not None:
            statement = statement.where(
                key
                >= bindparam(
                    "p_arrival_date_from",
                    arrival_month_key(filters.arrival_date_from),
                )
            )
        if filters.arrival_date_to is not None:
            statement = statement.where(
                key
                <= bindparam(
                    "p_arrival_date_to",
                    arrival_month_key(filters.arrival_date_to),
                )
            )

    month_active = filters.month_from is not None or filters.month_to is not None
    if month_active:
        month_col = hotel_bookings.c.arrival_date_month
        non_blank = month_col.is_not(None) & (func.trim(month_col) != "")
        statement = statement.where(non_blank)
        if filters.month_from is not None:
            statement = statement.where(
                _month_number_sql(month_col) >= bindparam("p_month_from", filters.month_from)
            )
        if filters.month_to is not None:
            statement = statement.where(
                _month_number_sql(month_col) <= bindparam("p_month_to", filters.month_to)
            )
    return statement


def _ordered(statement: Select) -> Select:
    """Order by calendar year/month with a stable id tiebreaker."""
    year = func.coalesce(hotel_bookings.c.arrival_date_year, 0)
    return statement.order_by(
        year,
        _month_number_sql(hotel_bookings.c.arrival_date_month),
        hotel_bookings.c.id,
    )


def build_booking_select(
    filters: AnalyticsFilters | None = None,
    columns: Sequence[str] | None = None,
    *,
    limit: int | None = None,
    offset: int = 0,
) -> Select:
    """Build the parameterized analytical select for the given filters/columns.

    ``limit=None`` keeps the historical full read used by chart and insight
    aggregation. When a ``limit`` is supplied it is validated together with
    ``offset`` and applied after the deterministic ordering, so row-level
    consumers get a reproducible, bounded page instead of the whole table.
    """
    selected = list(ANALYTICAL_COLUMNS if columns is None else columns)
    statement = select(*(hotel_bookings.c[name] for name in selected))
    ordered = _ordered(apply_filters_to_select(statement, filters))
    if limit is not None:
        _validate_pagination(limit, offset)
        ordered = ordered.limit(limit).offset(offset)
    return ordered


def fetch_filtered_bookings(
    filters: AnalyticsFilters | None = None,
    columns: Sequence[str] | None = None,
    *,
    limit: int | None = None,
    offset: int = 0,
) -> pd.DataFrame:
    """Return only the requested analytical columns for the requested filters.

    Aggregation callers leave ``limit`` unset. Callers that render or export
    individual rows should prefer :func:`fetch_filtered_bookings_page`.
    """
    return pd.read_sql(
        build_booking_select(filters, columns, limit=limit, offset=offset), con=engine
    )


def fetch_filtered_bookings_page(
    filters: AnalyticsFilters | None = None,
    columns: Sequence[str] | None = None,
    *,
    limit: int = _DEFAULT_SAMPLE_LIMIT,
    offset: int = 0,
) -> pd.DataFrame:
    """Bounded row-level variant of :func:`fetch_filtered_bookings`.

    A validated LIMIT/OFFSET is always emitted (OFFSET 0 by default), keeping
    the same filters, projection and deterministic order as the aggregate read
    while preventing exports/charts/source inspection from materializing the
    entire filtered table. ``columns`` should be an explicit allowlist for
    client-facing callers.
    """
    return fetch_filtered_bookings(filters, columns, limit=limit, offset=offset)


def build_sample_select(
    filters: AnalyticsFilters | None = None,
    limit: int = _DEFAULT_SAMPLE_LIMIT,
    offset: int = 0,
    columns: Sequence[str] | None = None,
) -> Select:
    """Build a bounded, deterministic row-level select.

    LIMIT and OFFSET are always emitted (OFFSET 0 by default) so a page is
    reproducible: ``_ordered`` adds the year/month/id tiebreakers. Both values
    are validated and never used as literal SQL text. Callers that expose rows
    to users can pass an explicit ``columns`` allowlist (for example
    ``ANALYTICAL_COLUMNS``) so internal columns are never projected by accident;
    ``None`` keeps the historical full-row behaviour for internal callers.
    """
    _validate_pagination(limit, offset)
    if columns is None:
        statement = select(hotel_bookings)
    else:
        statement = select(*(hotel_bookings.c[name] for name in columns))
    return _ordered(apply_filters_to_select(statement, filters)).limit(limit).offset(offset)


def fetch_sample_rows(
    filters: AnalyticsFilters | None = None,
    limit: int = _DEFAULT_SAMPLE_LIMIT,
    offset: int = 0,
    columns: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Return one bounded page of rows for inspection, never an unbounded read.

    ``columns`` is forwarded to :func:`build_sample_select`; client-facing
    callers should pass an allowlist so no internal column is exposed.
    """
    return pd.read_sql(build_sample_select(filters, limit, offset, columns), con=engine)


def build_count_select(filters: AnalyticsFilters | None = None) -> Select:
    """Build a COUNT(*) statement carrying the very same bound predicates."""
    return apply_filters_to_select(select(func.count()).select_from(hotel_bookings), filters)


def count_filtered_rows(filters: AnalyticsFilters | None = None) -> int:
    """Return the total number of rows matching ``filters`` for pagination."""
    with engine.connect() as connection:
        return int(connection.execute(build_count_select(filters)).scalar_one())


def build_country_aggregate_select(
    filters: AnalyticsFilters | None = None,
    top_n: int = _DEFAULT_TOP_N,
) -> Select:
    """Build the SQL-side country aggregation matching metrics.bookings_by_country."""
    country = func.trim(hotel_bookings.c.country)
    statement = (
        select(country.label("country"), func.count().label("bookings"))
        .where(country.is_not(None), country != "")
        .group_by(country)
        .order_by(func.count().desc(), country.asc())
        .limit(top_n)
    )
    return apply_filters_to_select(statement, filters)


def bookings_by_country_sql(
    filters: AnalyticsFilters | None = None,
    top_n: int = _DEFAULT_TOP_N,
) -> pd.DataFrame:
    """Return ``country`` / ``bookings`` columns computed in PostgreSQL."""
    return pd.read_sql(build_country_aggregate_select(filters, top_n), con=engine)


# --- SQL-side aggregates -----------------------------------------------------
# Each ``build_*`` statement returns exactly the columns of its ``metrics.py``
# counterpart and groups/orders in PostgreSQL. The ``*_sql`` helpers execute
# those statements; they are opt-in until the chart callers are migrated, so
# the existing Pandas metrics and their golden tests remain the reference.
# See docs/PERFORMANCE.md for caveats and the EXPLAIN profiling recipe.


def _period_year_sql():
    """Missing arrival years fall back to 0, as in ``metrics.prepare_bookings``."""
    return func.coalesce(hotel_bookings.c.arrival_date_year, 0)


def _period_month_sql():
    """Trim month names the same way ``metrics.prepare_bookings`` does."""
    return func.trim(hotel_bookings.c.arrival_date_month)


def _period_date_label():
    """First-of-month ``date`` mirroring ``metrics._with_period_date``."""
    return func.make_date(
        _period_year_sql(),
        _month_number_sql(hotel_bookings.c.arrival_date_month),
        1,
    ).label("date")


def _order_by_period(statement: Select, year, month) -> Select:
    """Sort grouped rows by calendar year/month, not alphabetically."""
    return statement.order_by(year, _month_number_sql(month), month)


def _revenue_sql():
    """Stored revenue wins; derive from adr and nights only when missing."""
    nights = func.coalesce(hotel_bookings.c.stays_in_week_nights, 0) + func.coalesce(
        hotel_bookings.c.stays_in_weekend_nights, 0
    )
    return func.coalesce(hotel_bookings.c.revenue, func.coalesce(hotel_bookings.c.adr, 0) * nights)


def build_revenue_by_period_select(
    filters: AnalyticsFilters | None = None,
) -> Select:
    """SQL twin of ``metrics.revenue_by_period`` with identical columns."""
    year = _period_year_sql()
    month = _period_month_sql()
    statement = (
        select(
            year.label("arrival_date_year"),
            month.label("arrival_date_month"),
            _period_date_label(),
            func.sum(_revenue_sql()).label("total_revenue"),
        )
        .group_by(hotel_bookings.c.arrival_date_year, hotel_bookings.c.arrival_date_month)
        .order_by(
            year,
            _month_number_sql(hotel_bookings.c.arrival_date_month),
            month,
        )
    )
    return apply_filters_to_select(statement, filters)


def revenue_by_period_sql(filters: AnalyticsFilters | None = None) -> pd.DataFrame:
    """Return the revenue-by-period frame aggregated in PostgreSQL."""
    return pd.read_sql(build_revenue_by_period_select(filters), con=engine)


def build_cancellation_rate_by_period_select(
    filters: AnalyticsFilters | None = None,
) -> Select:
    """SQL twin of ``metrics.cancellation_rate_by_period`` with identical columns."""
    year = _period_year_sql()
    month = _period_month_sql()
    grouped = select(
        year.label("arrival_date_year"),
        month.label("arrival_date_month"),
        func.count().label("total_bookings"),
        func.sum(case((hotel_bookings.c.is_canceled == 1, 1), else_=0)).label("cancellations"),
    ).group_by(hotel_bookings.c.arrival_date_year, hotel_bookings.c.arrival_date_month)
    sub = apply_filters_to_select(grouped, filters).subquery()
    statement = select(
        sub.c.arrival_date_year,
        sub.c.arrival_date_month,
        func.make_date(
            sub.c.arrival_date_year,
            _month_number_sql(sub.c.arrival_date_month),
            1,
        ).label("date"),
        sub.c.total_bookings,
        sub.c.cancellations,
        func.coalesce(
            sub.c.cancellations * 100.0 / func.nullif(sub.c.total_bookings, 0),
            0,
        ).label("cancellation_rate"),
    )
    return _order_by_period(
        statement,
        sub.c.arrival_date_year,
        sub.c.arrival_date_month,
    )


def cancellation_rate_by_period_sql(
    filters: AnalyticsFilters | None = None,
) -> pd.DataFrame:
    """Return the cancellation-rate frame aggregated in PostgreSQL."""
    return pd.read_sql(build_cancellation_rate_by_period_select(filters), con=engine)


def build_lead_time_by_period_select(
    filters: AnalyticsFilters | None = None,
) -> Select:
    """SQL twin of ``metrics.lead_time_by_period`` with identical columns."""
    year = _period_year_sql()
    month = _period_month_sql()
    statement = (
        select(
            year.label("arrival_date_year"),
            month.label("arrival_date_month"),
            _period_date_label(),
            func.avg(hotel_bookings.c.lead_time).label("avg_lead_time"),
        )
        .group_by(hotel_bookings.c.arrival_date_year, hotel_bookings.c.arrival_date_month)
        .order_by(
            year,
            _month_number_sql(hotel_bookings.c.arrival_date_month),
            month,
        )
    )
    return apply_filters_to_select(statement, filters)


def lead_time_by_period_sql(filters: AnalyticsFilters | None = None) -> pd.DataFrame:
    """Return the lead-time frame aggregated in PostgreSQL."""
    return pd.read_sql(build_lead_time_by_period_select(filters), con=engine)


def build_adr_by_hotel_select(filters: AnalyticsFilters | None = None) -> Select:
    """SQL twin of ``metrics.adr_by_hotel`` (``describe``) with identical columns.

    ``stddev_samp`` matches Pandas' sample standard deviation; ordered-set
    ``percentile_cont`` matches its linear-interpolation quartiles.
    """
    adr = hotel_bookings.c.adr
    statement = (
        select(
            hotel_bookings.c.hotel.label("hotel"),
            func.count(adr).label("count"),
            func.avg(adr).label("mean"),
            func.stddev_samp(adr).label("std"),
            func.min(adr).label("min"),
            func.percentile_cont(0.25).within_group(adr).label("25%"),
            func.percentile_cont(0.50).within_group(adr).label("50%"),
            func.percentile_cont(0.75).within_group(adr).label("75%"),
            func.max(adr).label("max"),
        )
        .group_by(hotel_bookings.c.hotel)
        .order_by(hotel_bookings.c.hotel)
    )
    return apply_filters_to_select(statement, filters)


def adr_by_hotel_sql(filters: AnalyticsFilters | None = None) -> pd.DataFrame:
    """Return the per-hotel ADR summary computed in PostgreSQL."""
    return pd.read_sql(build_adr_by_hotel_select(filters), con=engine)


def build_stay_by_hotel_select(filters: AnalyticsFilters | None = None) -> Select:
    """SQL twin of ``metrics.stay_by_hotel`` with identical columns.

    Missing stay counts are coalesced to 0 before averaging, matching the
    zero-fill in ``metrics.prepare_bookings``; zero-stay rows are retained.
    """
    grouped = select(
        hotel_bookings.c.hotel.label("hotel"),
        func.avg(func.coalesce(hotel_bookings.c.stays_in_week_nights, 0)).label(
            "stays_in_week_nights"
        ),
        func.avg(func.coalesce(hotel_bookings.c.stays_in_weekend_nights, 0)).label(
            "stays_in_weekend_nights"
        ),
    ).group_by(hotel_bookings.c.hotel)
    sub = apply_filters_to_select(grouped, filters).subquery()
    statement = select(
        sub.c.hotel,
        sub.c.stays_in_week_nights,
        sub.c.stays_in_weekend_nights,
        (sub.c.stays_in_week_nights + sub.c.stays_in_weekend_nights).label("total_stay"),
    ).order_by(sub.c.hotel)
    return statement


def stay_by_hotel_sql(filters: AnalyticsFilters | None = None) -> pd.DataFrame:
    """Return the per-hotel stay averages computed in PostgreSQL."""
    return pd.read_sql(build_stay_by_hotel_select(filters), con=engine)


def build_monthly_bookings_select(filters: AnalyticsFilters | None = None) -> Select:
    """SQL twin of ``metrics.monthly_bookings`` with identical columns.

    Like the Pandas metric it ignores null/blank months and sorts by calendar
    month number. Unlike it, a month with no rows is absent rather than
    zero-filled; see docs/PERFORMANCE.md.
    """
    month = _period_month_sql()
    statement = (
        select(
            month.label("month"),
            func.count().label("bookings"),
        )
        .where(month.is_not(None), month != "")
        .group_by(hotel_bookings.c.arrival_date_month)
        .order_by(_month_number_sql(month), month)
    )
    return apply_filters_to_select(statement, filters)


def monthly_bookings_sql(filters: AnalyticsFilters | None = None) -> pd.DataFrame:
    """Return the monthly booking counts computed in PostgreSQL."""
    return pd.read_sql(build_monthly_bookings_select(filters), con=engine)
