"""Canonical, pure analytics metrics shared by the dashboard and RAG documents.

Every public function takes a DataFrame and returns a new DataFrame; none of
them reads the database, calls a network service, or mutates its input. The
charts in ``analytics.py`` and the insight texts in ``rag.py`` are both built
from these definitions so their numbers can never drift apart.

The semantics implemented here are documented for humans in ``docs/METRICS.md``
and encoded as ``METRIC_DEFINITIONS`` in ``backend/metric_definitions.py``.
Consult those before changing a formula, null rule or month ordering: the
definitions, this implementation and the golden tests must stay in sync.
"""

import math

import pandas as pd

MONTH_ORDER = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_MONTH_NUMBERS = {name: number for number, name in enumerate(MONTH_ORDER, start=1)}


def month_number(name: object) -> int:
    """Map a full month name to 1..12.

    Unknown, blank or missing values fall back to January (1) so callers can
    always build a valid date and sort deterministically instead of crashing.
    """
    if not isinstance(name, str):
        return 1
    return _MONTH_NUMBERS.get(name.strip().lower().title(), 1)


def _numeric(df: pd.DataFrame, column: str) -> pd.Series:
    """Return a numeric series for ``column``, using zeros when it is absent."""
    if column not in df.columns:
        return pd.Series(0.0, index=df.index)
    return pd.to_numeric(df[column], errors="coerce").fillna(0)


def prepare_bookings(df: pd.DataFrame) -> pd.DataFrame:
    """Return a prepared copy of ``df`` with revenue, stay and period columns.

    Revenue is derived from ADR and total nights only when it is missing or
    NaN; explicit revenue values (including zero) are preserved. Missing or NaN
    week/weekend nights are zero-filled *in the returned frame* so grouped stay
    means include those zeros, matching the SQL ``COALESCE`` twin and keeping
    ``week + weekend == total_stay``. The caller's DataFrame is never modified.
    See the ``revenue`` and ``stay_length`` entries in
    ``backend.metric_definitions.METRIC_DEFINITIONS``.
    """
    result = df.copy()

    if "arrival_date_year" not in result.columns:
        result["arrival_date_year"] = 0
    if "arrival_date_month" not in result.columns:
        result["arrival_date_month"] = "Unknown"

    result["arrival_date_year"] = (
        pd.to_numeric(result["arrival_date_year"], errors="coerce").fillna(0).astype(int)
    )
    result["arrival_date_month"] = result["arrival_date_month"].apply(
        lambda value: value.strip() if isinstance(value, str) else "Unknown"
    )

    week = _numeric(result, "stays_in_week_nights")
    weekend = _numeric(result, "stays_in_weekend_nights")
    # Persist the zero-filled series. Computing a mean over the raw columns
    # silently dropped NaN nights while SQL coalesced them to zero, so the
    # dashboard and its SQL twin disagreed and week + weekend != total_stay.
    result["stays_in_week_nights"] = week
    result["stays_in_weekend_nights"] = weekend
    adr = _numeric(result, "adr")
    total_stay = week + weekend
    result["total_stay"] = total_stay

    derived_revenue = adr * total_stay
    if "revenue" in result.columns:
        revenue = pd.to_numeric(result["revenue"], errors="coerce")
        result["revenue"] = revenue.where(revenue.notna(), derived_revenue)
    else:
        result["revenue"] = derived_revenue

    return result


def _empty_frame(dtypes: dict[str, str]) -> pd.DataFrame:
    """Build an empty DataFrame with stable, documented column dtypes."""
    return pd.DataFrame({name: pd.Series(dtype=dtype) for name, dtype in dtypes.items()})


_PERIOD_DTYPES = {
    "arrival_date_year": "int64",
    "arrival_date_month": "object",
    "date": "datetime64[ns]",
}


def _with_period_date(frame: pd.DataFrame) -> pd.DataFrame:
    """Add a first-of-month ``date`` and sort by calendar order."""
    result = frame.copy()
    months = result["arrival_date_month"].map(month_number)
    years = pd.to_numeric(result["arrival_date_year"], errors="coerce").fillna(0).astype(int)
    result["date"] = pd.to_datetime(
        [f"{year:04d}-{month:02d}-01" for year, month in zip(years, months, strict=False)],
        format="%Y-%m-%d",
        errors="coerce",
    )
    result["_month_number"] = months
    result = result.sort_values(
        ["date", "_month_number", "arrival_date_month"], kind="stable"
    ).drop(columns="_month_number")
    return result.reset_index(drop=True)


def revenue_by_period(df: pd.DataFrame) -> pd.DataFrame:
    """Total revenue per arrival year/month, sorted chronologically.

    Implements the ``revenue`` and ``date`` definitions in ``docs/METRICS.md``.
    """
    bookings = prepare_bookings(df)
    if bookings.empty:
        return _empty_frame({**_PERIOD_DTYPES, "total_revenue": "float64"})

    grouped = (
        bookings.groupby(["arrival_date_year", "arrival_date_month"], as_index=False)["revenue"]
        .sum()
        .rename(columns={"revenue": "total_revenue"})
    )
    dated = _with_period_date(grouped)
    return dated[["arrival_date_year", "arrival_date_month", "date", "total_revenue"]]


def cancellation_rate_by_period(df: pd.DataFrame) -> pd.DataFrame:
    """Booking counts, cancellations and cancellation percentage per period.

    The denominator includes cancelled bookings, per the ``cancellation_rate``
    and ``canceled_booking`` entries in ``METRIC_DEFINITIONS`` / ``docs/METRICS.md``.
    """
    bookings = prepare_bookings(df)
    if bookings.empty or "is_canceled" not in bookings.columns:
        return _empty_frame(
            {
                **_PERIOD_DTYPES,
                "total_bookings": "int64",
                "cancellations": "int64",
                "cancellation_rate": "float64",
            }
        )

    grouped = bookings.groupby(["arrival_date_year", "arrival_date_month"], as_index=False).agg(
        total_bookings=("is_canceled", "count"),
        cancellations=("is_canceled", "sum"),
    )
    safe_total = grouped["total_bookings"].where(grouped["total_bookings"] != 0)
    grouped["cancellation_rate"] = (grouped["cancellations"] / safe_total * 100).fillna(0.0)
    dated = _with_period_date(grouped)
    return dated[
        [
            "arrival_date_year",
            "arrival_date_month",
            "date",
            "total_bookings",
            "cancellations",
            "cancellation_rate",
        ]
    ]


def bookings_by_country(df: pd.DataFrame, top_n: int = 10) -> pd.DataFrame:
    """Top ``top_n`` countries by booking count, excluding null/blank values."""
    columns = {"country": "object", "bookings": "int64"}
    bookings = prepare_bookings(df)
    if bookings.empty or "country" not in bookings.columns:
        return _empty_frame(columns)

    countries = bookings["country"].astype("string").str.strip()
    keep = (countries.notna() & (countries != "")).fillna(False)
    counts = countries[keep].astype(object).value_counts().head(top_n)
    return pd.DataFrame(
        {"country": counts.index.astype(object), "bookings": counts.values.astype(int)}
    )


def adr_by_hotel(df: pd.DataFrame) -> pd.DataFrame:
    """Per-hotel ADR ``describe`` summary (count, mean, std, quartiles, max).

    Uses the ``adr`` definition in ``docs/METRICS.md``: unweighted mean, nulls excluded.
    """
    columns = {
        "hotel": "object",
        "count": "float64",
        "mean": "float64",
        "std": "float64",
        "min": "float64",
        "25%": "float64",
        "50%": "float64",
        "75%": "float64",
        "max": "float64",
    }
    bookings = prepare_bookings(df)
    if bookings.empty or "hotel" not in bookings.columns or "adr" not in bookings.columns:
        return _empty_frame(columns)
    adr = pd.to_numeric(bookings["adr"], errors="coerce")
    return adr.groupby(bookings["hotel"]).describe().reset_index()


def stay_by_hotel(df: pd.DataFrame) -> pd.DataFrame:
    """Per-hotel mean week, weekend and total nights stayed.

    Uses the ``stay_length`` definition in ``docs/METRICS.md``; zero-stay rows are kept.
    """
    columns = {
        "hotel": "object",
        "stays_in_week_nights": "float64",
        "stays_in_weekend_nights": "float64",
        "total_stay": "float64",
    }
    bookings = prepare_bookings(df)
    if bookings.empty or "hotel" not in bookings.columns:
        return _empty_frame(columns)
    return (
        bookings.groupby("hotel")[["stays_in_week_nights", "stays_in_weekend_nights", "total_stay"]]
        .mean()
        .reset_index()
    )


def lead_time_by_period(df: pd.DataFrame) -> pd.DataFrame:
    """Mean booking lead time per arrival year/month, sorted chronologically."""
    bookings = prepare_bookings(df)
    if bookings.empty or "lead_time" not in bookings.columns:
        return _empty_frame({**_PERIOD_DTYPES, "avg_lead_time": "float64"})

    grouped = (
        bookings.groupby(["arrival_date_year", "arrival_date_month"], as_index=False)["lead_time"]
        .mean()
        .rename(columns={"lead_time": "avg_lead_time"})
    )
    dated = _with_period_date(grouped)
    return dated[["arrival_date_year", "arrival_date_month", "date", "avg_lead_time"]]


def monthly_bookings(df: pd.DataFrame) -> pd.DataFrame:
    """Booking counts for all twelve months in calendar order, zero-filled."""
    bookings = prepare_bookings(df)
    counts = bookings["arrival_date_month"].astype(object).value_counts()
    result = (
        counts.reindex(list(MONTH_ORDER), fill_value=0)
        .rename_axis("month")
        .reset_index(name="bookings")
    )
    return result[["month", "bookings"]]


# Supply columns that represent AVAILABLE room inventory (capacity), not the
# nights that guests actually stayed. RevPAR and occupancy need this denominator;
# ``stays_in_week_nights`` / ``stays_in_weekend_nights`` count occupied nights
# (demand) and must never be re-labelled as available supply.
_AVAILABLE_ROOM_COLUMNS = (
    "available_rooms",
    "rooms_available",
    "available_room_nights",
    "available_room_stays",
    "stays",
)
_OCCUPIED_ROOM_COLUMNS = (
    "rooms_occupied",
    "occupied_rooms",
    "occupied_room_nights",
)


def _optional_numeric(frame: pd.DataFrame, column: str) -> pd.Series | None:
    """Return a numeric series for ``column`` or None when it is absent.

    Unlike ``_numeric``, missing values stay NaN so they can be excluded from a
    mean instead of being silently counted as zeros.
    """
    if column not in frame.columns:
        return None
    return pd.to_numeric(frame[column], errors="coerce")


def _first_positive_value(frame: pd.DataFrame, columns: tuple[str, ...]) -> float | None:
    """Return the first usable supply/occupancy figure as a SINGLE scalar.

    Supply is a property of the dataset (rooms available), not a per-booking
    amount: it is NEVER summed across booking rows. A value repeated on every
    row yields that one value, not ``value * row_count``. Within the first
    recognised column that has a usable figure, the first non-null, numeric,
    finite and strictly positive value wins (if values vary, the first is used).
    Zero, negative, NaN and non-numeric entries are ignored; a column with no
    such value falls through to the next recognised column. None means there is
    no valid denominator/numerator at all.
    """
    for column in columns:
        series = _optional_numeric(frame, column)
        if series is None:
            continue
        for value in series:
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(number) and number > 0:
                return number
    return None


def kpi_summary(df: pd.DataFrame) -> dict[str, float | int | None]:
    """Headline booking KPIs for the filtered dataset.

    ``total_revenue``, ``adr``, ``bookings``, ``cancellation_rate``,
    ``avg_lead_time`` and ``avg_stay`` reuse the formulas already implemented by
    ``prepare_bookings`` and the period metric functions, so the KPI strip and
    the charts can never disagree. ``adr``, ``avg_lead_time`` and ``avg_stay``
    are None when there are no usable values; counts and the cancellation rate
    fall back to zero for an empty input, matching the documented period results.

    ``avg_stay`` is None when neither stay column exists in the input, because
    ``prepare_bookings`` zero-fills absent stays; rows where both columns exist
    and are zero still contribute a genuine 0.0 average.

    ``revpar`` (revenue / available room inventory) and ``occupancy`` (occupied
    room-nights / available room-nights * 100) are returned as None when the
    dataset has no usable available-room figure. Supply is a single scalar: the
    first finite, non-null, positive value in the first recognised supply column,
    never a sum over booking rows (repeating 10 rooms on 12 rows means 10 rooms,
    not 120; if values differ the first is used). Booking data records nights
    stayed, not rooms offered for sale, so inventing a supply denominator from
    ``stays_in_week_nights`` / ``stays_in_weekend_nights`` would misreport
    revenue-per-occupied-night as RevPAR. When a supply figure *is* present,
    occupied room-nights come from an explicit occupancy column when available,
    otherwise from the total nights stayed (one stayed night equals one occupied
    room-night); occupancy is None if neither source exists.

    The caller's DataFrame is never modified.
    """
    has_stay_columns = (
        "stays_in_week_nights" in df.columns or "stays_in_weekend_nights" in df.columns
    )
    bookings = prepare_bookings(df)
    count = int(len(bookings))

    total_revenue = float(bookings["revenue"].sum()) if count else 0.0

    adr_values = _optional_numeric(bookings, "adr")
    adr = float(adr_values.mean()) if adr_values is not None and adr_values.notna().any() else None

    lead_values = _optional_numeric(bookings, "lead_time")
    avg_lead_time = (
        float(lead_values.mean()) if lead_values is not None and lead_values.notna().any() else None
    )

    avg_stay = float(bookings["total_stay"].mean()) if count and has_stay_columns else None

    canceled = _optional_numeric(bookings, "is_canceled")
    if canceled is None or count == 0:
        cancellation_rate = 0.0
    else:
        cancellation_rate = int((canceled == 1).sum()) / count * 100

    available = _first_positive_value(bookings, _AVAILABLE_ROOM_COLUMNS)
    occupied = _first_positive_value(bookings, _OCCUPIED_ROOM_COLUMNS)
    if available is not None and occupied is None and has_stay_columns:
        occupied = float(bookings["total_stay"].sum())

    revpar = total_revenue / available if available is not None and available > 0 else None
    occupancy = (
        occupied / available * 100
        if available is not None and available > 0 and occupied is not None
        else None
    )

    return {
        "total_revenue": total_revenue,
        "adr": adr,
        "revpar": revpar,
        "occupancy": occupancy,
        "bookings": count,
        "cancellation_rate": cancellation_rate,
        "avg_lead_time": avg_lead_time,
        "avg_stay": avg_stay,
    }
