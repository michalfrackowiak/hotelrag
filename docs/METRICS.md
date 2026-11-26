# Metrics dictionary

This dictionary fixes the meaning of every number shown by the dashboard
(`backend/analytics.py`) and quoted by chat answers (`backend/rag.py`).

**`backend/metric_definitions.py` is the machine-readable source of truth**;
`backend/metrics.py` implements these definitions. Both consumers call the same
pure functions in `backend/metrics.py`, so charts and RAG insight texts use
identical formulas, month ordering and missing-value handling. The golden
fixtures in `tests/fixtures/` and the tests `tests/test_metrics.py`,
`tests/test_metric_dictionary.py` and `tests/test_kpi_summary.py` check that
agreement. Change the definition, the implementation, the docs and the tests
together.

## Summary

| Metric | Definition | Unit | Source columns |
|---|---|---|---|
| `revenue` | Gross per-booking `adr × (week nights + weekend nights)`; stored values win, derived only when missing/NaN | EUR | `revenue`, `adr`, `stays_in_week_nights`, `stays_in_weekend_nights` |
| `cancellation_rate` | Cancelled bookings / all bookings × 100 (cancelled included in denominator) | percent (%) | `is_canceled`, `arrival_date_year`, `arrival_date_month` |
| `adr` | Arithmetic mean of `adr`, unweighted by nights | EUR per night | `adr`, `hotel` |
| `stay_length` | `stays_in_week_nights + stays_in_weekend_nights`; zero-stay rows retained | nights | `stays_in_week_nights`, `stays_in_weekend_nights`, `hotel` |
| `lead_time` | Arithmetic mean of `lead_time` over bookings, unweighted by nights | days | `lead_time` |
| `supply` | Single scalar available-room figure (first valid positive value), never summed across booking rows | rooms / room-nights | `available_rooms`, `rooms_available`, `available_room_nights`, `available_room_stays`, `stays` |
| `revpar` | `total_revenue / supply`; only when a valid supply figure exists | EUR per available room | `revenue`, `available_rooms` |
| `occupancy` | Occupied room-nights / supply × 100; only when a valid supply figure exists | percent (%) | `stays_in_week_nights`, `stays_in_weekend_nights`, `available_rooms` |
| `date` | Arrival year + full month name, internally first of month, sorted by month number | calendar month | `arrival_date_year`, `arrival_date_month` |
| `currency` | Monetary values are EUR with no FX conversion; display label only | ISO code (EUR) | `adr`, `revenue` |
| `timezone` | Naive local/wall-clock dates; no UTC conversion or DST handling | naive local date | `arrival_date_year`, `arrival_date_month`, `arrival_date_day_of_month` |
| `canceled_booking` | `is_canceled` ∈ {0, 1}; `1` = cancelled | binary flag | `is_canceled` |

## Revenue

- **Formula:** gross revenue per booking is `adr * (stays_in_week_nights +
  stays_in_weekend_nights)`. A stored `revenue` value is used verbatim; the
  formula is applied only when that value is missing or NaN. Period revenue is
  the sum of booking revenues.
- **Null handling:** missing/NaN revenue is derived; missing/NaN `adr` or stay
  counts contribute zero to the derived amount, and an explicit stored zero is
  preserved.
- **Cancelled bookings:** included. Cancelled bookings are not filtered out of
  revenue sums, so their stored or derived revenue counts unless a caller
  explicitly filters on `is_canceled`.
- **Caveats:** gross amount with no tax, fee or refund adjustment. The seed
  command rounds derived revenue to cents; `metrics.py` preserves stored values
  as-is. No FX conversion is applied (see [Currency](#currency)).

## Cancellation rate

- **Formula:** `cancellations / total_bookings * 100`, where `cancellations` is
  the count of `is_canceled == 1` and `total_bookings` is the count of all
  bookings in the period **including the cancelled ones**.
- **Null handling:** `is_canceled` is NOT NULL and constrained to `{0, 1}`, so
  valid data has no nulls; missing/unknown arrival year or month use the
  [`date`](#date) fallbacks for grouping.
- **Cancelled bookings:** counted in both numerator and denominator.
- **Caveats:** a period with no bookings reports `0.0`; a frame without
  `is_canceled` returns an empty, typed result. The rate is a share of bookings,
  not of nights or revenue.

## ADR

- **Formula:** arithmetic mean of the `adr` column over the bookings in a
  group; nights are not used as weights.
- **Null handling:** non-numeric and NaN `adr` values become NaN and are excluded
  from the mean (and from the reported count); all other bookings count equally.
- **Cancelled bookings:** included unless a caller explicitly filters on
  `is_canceled`.
- **Caveats:** this is a per-booking mean of the stored daily rate, not revenue
  per occupied night. A zero-night booking with an `adr` still contributes to
  the mean.

## Stay length

- **Formula:** `total_stay = stays_in_week_nights + stays_in_weekend_nights`;
  the per-hotel view reports mean week, weekend and total nights.
- **Null handling:** missing/NaN stay counts contribute zero nights; no rows are
  dropped for a missing stay count.
- **Cancelled bookings:** included in stay averages unless a caller explicitly
  filters on `is_canceled`.
- **Caveats:** zero-stay bookings (`0 + 0` nights) are retained and counted in
  the means. The golden fixture checks that the City Hotel week mean includes
  its zero-stay row.

## Lead time

- **Formula:** arithmetic mean of `lead_time` over the bookings in a group;
  `kpi_summary` exposes it as `avg_lead_time`.
- **Null handling:** non-numeric and NaN values are coerced to NaN and excluded
  from the mean; an absent column yields no value (`None` in the KPI summary).
- **Cancelled bookings:** included unless a caller explicitly filters on
  `is_canceled`.
- **Caveats:** `lead_time_by_period` returns the same mean per arrival month.

## Supply and demand (single-scalar rule)

- **Formula:** supply is a **single scalar**, the first finite, non-null,
  strictly positive numeric value in the first recognised supply column
  (`available_rooms`, `rooms_available`, `available_room_nights`,
  `available_room_stays`, `stays`). If values vary, the first valid value is
  used; it is **never summed across booking rows**.
- **Null handling:** zero, negative, NaN and non-numeric values are ignored; a
  column with no usable value falls through to the next recognised column. If
  none exists, there is no valid denominator and both RevPAR and occupancy are
  `None`.
- **Cancelled bookings:** supply describes the property, not a booking, so it is
  not filtered by `is_canceled`.
- **Caveats:** nights stayed (`stays_in_week_nights + stays_in_weekend_nights`)
  are **demand / occupied nights**, never supply. Repeating `available_rooms =
  10` on 12 booking rows means 10 rooms, not 120.

## RevPAR

- **Formula:** revenue per available room = `total_revenue / supply` using the
  single scalar above.
- **Null handling:** `None` when no finite positive supply figure exists;
  revenue follows the [Revenue](#revenue) definition.
- **Cancelled bookings:** revenue follows the revenue definition (cancelled
  bookings included unless filtered); supply is unaffected.
- **Caveats:** RevPAR is never derived from nights stayed — that would be
  revenue per occupied night, not revenue per available room.

## Occupancy

- **Formula:** occupied room-nights / available room-nights × 100. The numerator
  is the first valid explicit occupancy figure (`rooms_occupied`,
  `occupied_rooms`, `occupied_room_nights`) when present, otherwise the total
  nights stayed (one stayed night = one occupied room-night).
- **Null handling:** `None` when there is no valid supply figure or no numerator
  source (neither an occupancy column nor stay columns).
- **Cancelled bookings:** included in the numerator unless a caller explicitly
  filters on `is_canceled`.
- **Caveats:** computed only when a valid supply figure exists; values above
  100% are possible on synthetic fixtures and are not clamped.

## Date, currency and timezone

### Date

- **Formula:** a period is arrival year + full month name. Internally it is a
  first-of-month date (`YYYY-MM-01`) built from the month number, and period
  series are sorted chronologically by that date and month number.
- **Null handling:** unknown, blank or non-string months fall back to January;
  missing/invalid years to `0`; an unparseable generated date becomes NaT rather
  than raising.
- **Cancelled bookings:** no filtering — cancelled bookings stay in their
  arrival period.
- **Caveats:** day of month is not used for grouping; full English month names
  are sorted by month number (not alphabetically), and RAG texts render them as
  three-letter abbreviations.

### Currency

- **Formula:** `adr` and `revenue` are EUR; no FX conversion or restatement.
- **Null handling:** missing values stay missing: NaN `adr` is excluded from ADR
  means and NaN revenue is derived from `adr` and nights.
- **Cancelled bookings:** no special treatment — the same EUR convention applies.
- **Caveats:** EUR (`€`) is a display label for chart axes and insight text. The
  repository contains no exchange-rate data or multi-currency rows.

### Timezone

- **Formula:** arrival dates are naive local/wall-clock year, month (and day)
  values; the derived first-of-month date is built directly from them.
- **Null handling:** missing/unknown year or month use the same fallbacks as
  `date`; no timezone is inferred for missing components.
- **Cancelled bookings:** no filtering — the convention applies to every row.
- **Caveats:** no UTC conversion, no daylight-saving handling and no
  timezone-aware datetimes. `arrival_date_day_of_month` is stored but not used
  for period grouping.

## Canceled booking

- **Formula:** `is_canceled == 1` means cancelled, `0` means not cancelled;
  cancellation rate is `count(is_canceled == 1) / count(all bookings) * 100`.
- **Null handling:** `is_canceled` is NOT NULL and validated to `{0, 1}` by the
  model constraint and seed validation, so valid data has no nulls.
- **Cancelled bookings:** included in booking counts and in the cancellation-rate
  denominator. **Revenue from cancelled bookings is included in stored and
  summed revenue unless a caller explicitly filters on `is_canceled == 0`** —
  this is a deliberate choice, not an oversight.
- **Caveats:** the column is spelled `is_canceled` while documentation uses
  "cancelled"; there is no separate cancellation-date column.
