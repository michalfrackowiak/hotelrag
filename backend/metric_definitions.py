"""Machine-readable metric definitions used by analytics and documentation.

This module is deliberately dependency-free (standard library only): tooling and
tests can read the contract without importing pandas. The definitions describe
the behavior implemented in ``backend/metrics.py`` and the CSV derivation in
``backend/seed.py``; ``docs/METRICS.md`` is the human-readable rendering of the
same contract. Changing a definition requires updating the implementation, the
documentation, and the golden tests together.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class MetricDefinition:
    """Documented semantics of one metric or data convention.

    Every field holds a plain string or a tuple of strings so this module stays
    importable without third-party packages. ``source_columns`` names real
    columns of ``backend.models.HotelBooking`` (and the golden CSV where
    applicable), not derived DataFrame columns.
    """

    name: str
    formula: str
    unit: str
    currency: str
    source_columns: tuple[str, ...]
    null_handling: str
    canceled_booking_handling: str
    notes: str


METRIC_DEFINITIONS: dict[str, MetricDefinition] = {
    "revenue": MetricDefinition(
        name="revenue",
        formula=(
            "Gross revenue per booking = adr * (stays_in_week_nights + "
            "stays_in_weekend_nights); a stored revenue value is used verbatim and "
            "the formula is applied only when that value is missing or NaN. Period "
            "revenue is the sum of booking revenues."
        ),
        unit="EUR (euros)",
        currency="EUR",
        source_columns=(
            "revenue",
            "adr",
            "stays_in_week_nights",
            "stays_in_weekend_nights",
        ),
        null_handling=(
            "Missing or NaN revenue is derived from adr and total nights; missing "
            "or NaN adr/stay counts contribute zero nights to the derived amount. "
            "An explicit stored zero is preserved, never re-derived."
        ),
        canceled_booking_handling=(
            "Included: cancelled bookings are not filtered out of revenue sums; "
            "their stored or derived revenue counts unless a caller explicitly "
            "filters on is_canceled."
        ),
        notes=(
            "Gross amount per booking with no tax, fee or refund adjustment. "
            "seed.py rounds derived revenue to two decimals; metrics.py preserves "
            "stored values as-is. No FX conversion is performed (see currency)."
        ),
    ),
    "cancellation_rate": MetricDefinition(
        name="cancellation_rate",
        formula=(
            "cancellations / total_bookings * 100, where cancellations = count of "
            "is_canceled == 1 and total_bookings = count of all bookings in the "
            "period, including the cancelled ones."
        ),
        unit="percent (%)",
        currency="not applicable (ratio, no monetary value)",
        source_columns=("is_canceled", "arrival_date_year", "arrival_date_month"),
        null_handling=(
            "is_canceled is NOT NULL and constrained to {0, 1}, so it has no nulls "
            "in valid data; missing or unknown arrival year/month use the `date` "
            "fallbacks (year 0, January) for grouping."
        ),
        canceled_booking_handling=(
            "Cancelled bookings appear in BOTH numerator and denominator; the "
            "denominator deliberately includes cancelled bookings."
        ),
        notes=(
            "Returns 0.0 for a period with no bookings, and an empty typed frame "
            "when the is_canceled column is absent. Reports a share of bookings, "
            "not of nights or revenue."
        ),
    ),
    "adr": MetricDefinition(
        name="adr",
        formula=(
            "Average daily rate = arithmetic mean of the adr column over the "
            "bookings in a group; nights are not used as weights."
        ),
        unit="EUR per night",
        currency="EUR",
        source_columns=("adr", "hotel"),
        null_handling=(
            "Non-numeric and NaN adr values are coerced to NaN and excluded from "
            "the mean (and from the describe count); all other bookings contribute "
            "equally."
        ),
        canceled_booking_handling=(
            "Included: cancelled bookings contribute their adr unless a caller "
            "explicitly filters on is_canceled."
        ),
        notes=(
            "This is a per-booking mean of the stored daily rate, not revenue per "
            "occupied night. Zero-night bookings with an adr still contribute to "
            "the mean."
        ),
    ),
    "stay_length": MetricDefinition(
        name="stay_length",
        formula=(
            "total_stay = stays_in_week_nights + stays_in_weekend_nights; hotel "
            "summaries report the mean week, weekend and total nights per hotel."
        ),
        unit="nights",
        currency="not applicable (no monetary value)",
        source_columns=(
            "stays_in_week_nights",
            "stays_in_weekend_nights",
            "hotel",
        ),
        null_handling=(
            "Missing or NaN stay counts contribute zero nights in prepare_bookings "
            "and to derived revenue; no rows are dropped for a missing stay count."
        ),
        canceled_booking_handling=(
            "Included: nights of cancelled bookings are retained in stay averages "
            "unless a caller explicitly filters on is_canceled."
        ),
        notes=(
            "Zero-stay bookings (0 week + 0 weekend nights) are kept and counted in "
            "the means; the golden fixture checks that the City Hotel week mean "
            "includes its 0/0-stay row."
        ),
    ),
    "lead_time": MetricDefinition(
        name="lead_time",
        formula=(
            "Arithmetic mean of lead_time over the bookings in a group; nights "
            "are not used as weights. kpi_summary exposes this mean as "
            "avg_lead_time."
        ),
        unit="days",
        currency="not applicable (no monetary value)",
        source_columns=("lead_time",),
        null_handling=(
            "Non-numeric and NaN lead_time values are coerced to NaN and excluded "
            "from the mean; an absent column yields no value (None in kpi_summary)."
        ),
        canceled_booking_handling=(
            "Included unless a caller explicitly filters on is_canceled."
        ),
        notes=(
            "lead_time_by_period exposes the same mean per arrival month; "
            "kpi_summary exposes it over the whole filtered dataset."
        ),
    ),
    "supply": MetricDefinition(
        name="supply",
        formula=(
            "Supply is a SINGLE scalar figure: the first finite, non-null, "
            "strictly positive numeric value in the first recognised supply "
            "column (available_rooms, rooms_available, available_room_nights, "
            "available_room_stays, stays). If values vary, the first valid value "
            "is used; it is never summed across booking rows."
        ),
        unit="rooms (or room-nights, per source column)",
        currency="not applicable (no monetary value)",
        source_columns=(
            "available_rooms",
            "rooms_available",
            "available_room_nights",
            "available_room_stays",
            "stays",
        ),
        null_handling=(
            "Zero, negative, NaN and non-numeric values are ignored; a column "
            "with no usable value falls through to the next recognised column. "
            "No usable value means no valid denominator, so RevPAR and occupancy "
            "are None."
        ),
        canceled_booking_handling=(
            "No is_canceled filtering: supply describes the property, not a "
            "booking, and is unaffected by cancellations."
        ),
        notes=(
            "Supply/demand rule: nights stayed (stays_in_week_nights + "
            "stays_in_weekend_nights) are DEMAND / occupied nights, never supply. "
            "Repeating 10 rooms on 12 booking rows means 10 rooms, not 120."
        ),
    ),
    "revpar": MetricDefinition(
        name="revpar",
        formula=(
            "Revenue per available room = total revenue / supply, where supply "
            "is the single scalar defined above; reported only when a valid "
            "supply figure exists."
        ),
        unit="EUR per available room",
        currency="EUR",
        source_columns=(
            "revenue",
            "adr",
            "stays_in_week_nights",
            "stays_in_weekend_nights",
            "available_rooms",
        ),
        null_handling=(
            "None when no finite positive supply figure exists; revenue follows "
            "the `revenue` definition."
        ),
        canceled_booking_handling=(
            "Revenue follows the `revenue` definition (cancelled bookings "
            "included unless filtered); supply is not filtered on is_canceled."
        ),
        notes=(
            "Never derived from nights stayed: that would be revenue per "
            "occupied night, not RevPAR."
        ),
    ),
    "occupancy": MetricDefinition(
        name="occupancy",
        formula=(
            "Occupied room-nights / available room-nights * 100. The numerator "
            "is the first valid explicit occupancy figure (rooms_occupied, "
            "occupied_rooms, occupied_room_nights) when present, otherwise the "
            "total nights stayed (one stayed night = one occupied room-night)."
        ),
        unit="percent (%)",
        currency="not applicable (ratio, no monetary value)",
        source_columns=(
            "stays_in_week_nights",
            "stays_in_weekend_nights",
            "available_rooms",
            "rooms_occupied",
            "occupied_rooms",
            "occupied_room_nights",
        ),
        null_handling=(
            "None when no valid supply figure or no numerator source exists; "
            "zero, negative, NaN and non-numeric supply values are never used."
        ),
        canceled_booking_handling=(
            "Nights of cancelled bookings are included in the numerator unless "
            "a caller explicitly filters on is_canceled; supply is unaffected."
        ),
        notes=(
            "Only computed when a valid supply figure exists. Values above 100% "
            "are possible on synthetic fixtures and are not clamped."
        ),
    ),
    "date": MetricDefinition(
        name="date",
        formula=(
            "A period is identified by arrival_date_year plus the full "
            "arrival_date_month name. Internally it is represented as a first-of-"
            "month date (YYYY-MM-01) built from the month number; period series "
            "are sorted chronologically by that date and month number."
        ),
        unit="calendar month (first-of-month date)",
        currency="not applicable (no monetary value)",
        source_columns=("arrival_date_year", "arrival_date_month"),
        null_handling=(
            "Unknown, blank or non-string months fall back to January (month 1) and "
            "missing/invalid years to 0; an unparseable generated date becomes NaT "
            "rather than raising."
        ),
        canceled_booking_handling=(
            "No is_canceled filtering: cancelled bookings remain in their arrival "
            "period."
        ),
        notes=(
            "The day of month is not used for period grouping. Month names are "
            "full English names and are sorted by month number, not alphabetically; "
            "RAG texts render them as three-letter abbreviations."
        ),
    ),
    "currency": MetricDefinition(
        name="currency",
        formula=(
            "All monetary columns (adr, revenue) are expressed in EUR; no foreign "
            "exchange conversion or restatement is performed."
        ),
        unit="ISO currency code",
        currency="EUR (€)",
        source_columns=("adr", "revenue"),
        null_handling=(
            "Missing monetary values stay missing: NaN adr is excluded from ADR "
            "means, and NaN revenue is derived from adr and nights."
        ),
        canceled_booking_handling=(
            "No currency-specific filtering: cancelled bookings' amounts use the "
            "same EUR convention as all other rows."
        ),
        notes=(
            "EUR (€) is a display label for chart axes and insight text; the "
            "repository contains no exchange-rate data or multi-currency rows."
        ),
    ),
    "timezone": MetricDefinition(
        name="timezone",
        formula=(
            "Arrival dates are naive local/wall-clock year, month (and day) values; "
            "the derived first-of-month date is constructed directly from those "
            "components without any timezone offset."
        ),
        unit="naive local date (no timezone)",
        currency="not applicable (no monetary value)",
        source_columns=(
            "arrival_date_year",
            "arrival_date_month",
            "arrival_date_day_of_month",
        ),
        null_handling=(
            "Missing or unknown year/month use the same fallbacks as `date` (year "
            "0, January); no timezone is inferred for missing components."
        ),
        canceled_booking_handling=(
            "No is_canceled filtering: the convention applies to every booking."
        ),
        notes=(
            "No UTC conversion, no daylight-saving handling and no timezone-aware "
            "datetimes; the day-of-month column is stored but not used for period "
            "grouping."
        ),
    ),
    "canceled_booking": MetricDefinition(
        name="canceled_booking",
        formula=(
            "is_canceled == 1 means cancelled and is_canceled == 0 means not "
            "cancelled; cancellation rate = count(is_canceled == 1) / count(all "
            "bookings) * 100."
        ),
        unit="binary flag (0/1)",
        currency="not applicable (no monetary value)",
        source_columns=("is_canceled",),
        null_handling=(
            "is_canceled is NOT NULL and validated to {0, 1} by the model CHECK "
            "constraint and seed validation, so valid data has no nulls."
        ),
        canceled_booking_handling=(
            "Cancelled bookings are INCLUDED in booking counts and in the "
            "cancellation-rate denominator. Revenue from cancelled bookings is "
            "included in stored and summed revenue unless a caller explicitly "
            "filters on is_canceled == 0."
        ),
        notes=(
            "The database column is spelled is_canceled while documentation uses "
            "'cancelled'; there is no separate cancellation-date column."
        ),
    ),
}
