# Data performance

This note records the current SQL and Pandas data paths for Phase 4 P1
("Data performance"), the composite indexes added by migration `0002`, the
aggregations that can be computed in PostgreSQL, and the row-level pagination
contract. **No performance measurements have been captured on the reference
dataset/hardware yet** — the index notes below are *expected* access paths, not
observed results. Use the `EXPLAIN` recipe to measure before setting latency
budgets, and record the output rather than assuming an index is used.

## Current paths

### SQL read path (`backend/repository.py`)

- `build_booking_select()` projects only `ANALYTICAL_COLUMNS` (no `SELECT *`, no
  `id`) for the analytical reads. Every filter value is a `bindparam`, applied
  by `apply_filters_to_select()`; month ranges use the same 1..12 `CASE`
  mapping and January fallback as `metrics.month_number`.
- `_ordered()` sorts by `coalesce(arrival_date_year, 0)`, month number, then
  `id`, so repeated reads return rows in the same order.
- `fetch_filtered_bookings()` hands that statement to `pd.read_sql`. It is a
  filtered row read, **not** an aggregate: the whole filtered result is pulled
  into Pandas before any chart is built. This is the main scaling cost today.
- `fetch_sample_rows()` / `build_sample_select()` are bounded row-level reads
  (see [Pagination](#pagination)); `count_filtered_rows()` supplies totals.

### Pandas path (`backend/analytics.py`, `backend/metrics.py`, `backend/rag.py`)

- `analytics.generate_analytics()` loads the filtered frame, re-applies the
  shared filter contract in memory as a safety net, then calls
  `metrics.prepare_bookings()` (derived revenue and `total_stay`) and the seven
  `metrics.*` functions to build the charts and the KPI summary.
- The RAG insight rebuild uses the same `metrics.py` functions, so dashboard and
  chat numbers cannot drift apart.
- Pandas is doing work that PostgreSQL can do: grouping by year/month/hotel/
  country, summing revenue, counting bookings/cancellations, and averaging lead
  time, ADR and stay length.

## Aggregations pushed to PostgreSQL (implemented)

The builders below are *additive*: the existing repository functions and the
Pandas metrics are unchanged, and `analytics.py` is owned by a separate task,
so chart callers are not switched over here. Each `build_*` statement emits the
exact column names of its `metrics.py` twin and applies the same bound filters;
each `*_sql` helper returns those rows as a DataFrame via `pd.read_sql`.

| Builder / helper | Pandas equivalent | SQL grouping and order | Output columns |
|---|---|---|---|
| `build_revenue_by_period_select` / `revenue_by_period_sql` | `metrics.revenue_by_period` | `GROUP BY` raw year + month; `SUM(coalesce(revenue, adr * nights))`; `ORDER BY` year, month number | `arrival_date_year`, `arrival_date_month`, `date`, `total_revenue` |
| `build_cancellation_rate_by_period_select` / `cancellation_rate_by_period_sql` | `metrics.cancellation_rate_by_period` | inner `COUNT(*)` + `SUM(CASE WHEN is_canceled = 1 THEN 1 ELSE 0 END)`, outer `cancellations * 100 / NULLIF(total, 0)`; calendar order | `arrival_date_year`, `arrival_date_month`, `date`, `total_bookings`, `cancellations`, `cancellation_rate` |
| `build_country_aggregate_select` / `bookings_by_country_sql` | `metrics.bookings_by_country` | `GROUP BY trim(country)`, exclude null/blank, `ORDER BY count DESC, country`, `LIMIT top_n` | `country`, `bookings` |
| `build_lead_time_by_period_select` / `lead_time_by_period_sql` | `metrics.lead_time_by_period` | `GROUP BY` year + month, `AVG(lead_time)` (nulls skipped); calendar order | `arrival_date_year`, `arrival_date_month`, `date`, `avg_lead_time` |
| `build_adr_by_hotel_select` / `adr_by_hotel_sql` | `metrics.adr_by_hotel` | `GROUP BY hotel`, `COUNT`, `AVG`, `STDDEV_SAMP`, `MIN`, `MAX`, `PERCENTILE_CONT` quartiles `WITHIN GROUP`; `ORDER BY hotel` | `hotel`, `count`, `mean`, `std`, `min`, `25%`, `50%`, `75%`, `max` |
| `build_stay_by_hotel_select` / `stay_by_hotel_sql` | `metrics.stay_by_hotel` | `GROUP BY hotel`, `AVG(coalesce(nights, 0))`, outer total; `ORDER BY hotel` | `hotel`, `stays_in_week_nights`, `stays_in_weekend_nights`, `total_stay` |
| `build_monthly_bookings_select` / `monthly_bookings_sql` | `metrics.monthly_bookings` | `GROUP BY trim(month)`, exclude null/blank, `ORDER BY` month number | `month`, `bookings` |

Notes and caveats:

- Filter values are **always** bound parameters; none are interpolated into SQL
  text. Month names in the ordering `CASE` are fixed metric constants, not
  filter input.
- The `date` column uses PostgreSQL `make_date(year, month_number, 1)`; the
  Pandas twin uses `YYYY-MM-01` with an invalid date coerced to `NaT`. A null
  year (SQL `0` / Pandas `0`) and dirty whitespace-only months can group
  slightly differently. Verify against the golden fixtures before switching a
  chart over.
- `monthly_bookings_sql` does not zero-fill absent months; the Pandas metric
  reindexes to all twelve. Zero-filling in SQL would need a `generate_series`
  left join and is **recommended, not implemented**.
- `PERCENTILE_CONT` null handling may differ from `Series.describe()` on rows
  with a null `adr`. ADR is nullable in the schema, so check this on real data.
- `kpi_summary` remains a Pandas computation (it includes the single-scalar
  supply rule and RevPAR/occupancy); a SQL twin is **recommended, not
  implemented**.

## Indexes (implemented)

Migration `0001` already creates `ix_hotel_bookings_arrival_date_year`,
`ix_hotel_bookings_arrival_date_month`, `ix_hotel_bookings_hotel`,
`ix_hotel_bookings_country` and `ix_hotel_bookings_year_month`, plus the three
named `CHECK` constraints. Migration `0002` adds exactly these three composite
indexes, mirrored in `backend/models.py`:

| Index name | Columns | Query pattern it targets | Expected usage (unmeasured) |
|---|---|---|---|
| `ix_hotel_bookings_hotel_year_month` | `hotel`, `arrival_date_year`, `arrival_date_month` | hotel filter combined with a year/month filter or period grouping; the common dashboard slice | Index scan for an equality prefix on `hotel`; may be superseded by a sequential scan when most rows match |
| `ix_hotel_bookings_country_year` | `country`, `arrival_date_year` | country filter plus year filter / `bookings_by_country` drill-down | Index scan when `country` is selective; the country-only index from `0001` still serves country-only filters |
| `ix_hotel_bookings_canceled_year` | `is_canceled`, `arrival_date_year` | cancellation-rate by year and cancellation filter | Index scan only when `is_canceled` is selective (a 50/50 split often favours a sequential scan) |

`0002.downgrade()` drops only those three names, in reverse order; the
`0001` indexes, columns and constraints are untouched. Keep the names stable:
tests pin them against the model and the migration.

## Profiling recipe (how to re-run)

No numbers are recorded here yet. To collect them:

1. Apply migrations and refresh planner statistics after loading data:
   `alembic upgrade head`, then `ANALYZE hotel_bookings;` (run `VACUUM ANALYZE`
   if the table has just been bulk-loaded). Do this on a scratch/staging
   database, not production.
2. Profile the SQL path with `EXPLAIN (ANALYZE, BUFFERS)` using representative
   predicates, for example:

   ```sql
   EXPLAIN (ANALYZE, BUFFERS)
   SELECT hotel, arrival_date_year, arrival_date_month, SUM(revenue)
   FROM hotel_bookings
   WHERE hotel = 'City Hotel' AND arrival_date_year = 2015
   GROUP BY hotel, arrival_date_year, arrival_date_month;

   EXPLAIN (ANALYZE, BUFFERS)
   SELECT COUNT(*) FROM hotel_bookings WHERE country = 'GBR' AND arrival_date_year = 2015;

   EXPLAIN (ANALYZE, BUFFERS)
   SELECT arrival_date_year, COUNT(*), SUM(CASE WHEN is_canceled = 1 THEN 1 ELSE 0 END)
   FROM hotel_bookings WHERE is_canceled = 1
   GROUP BY arrival_date_year ORDER BY arrival_date_year;
   ```

   These literals are for ad-hoc `psql` only; application queries continue to
   use bound parameters.
3. Read the plan, not just the timing: look for `Index Scan using
   ix_hotel_bookings_...` versus `Seq Scan`, `actual` vs `estimated` rows,
   shared-hit/read buffers, sort node and total execution time. If an index is
   not chosen, check selectivity and `ANALYZE` before adding another index.
4. Compare with the index removed in the scratch database (downgrade `0002`,
   re-run the same `EXPLAIN`, upgrade again). Keep a result table with explicit
   dataset size, hardware, filter mix and timestamp; leave cells empty until
   measured. Never paste estimated numbers as measurements.
5. Profile the Pandas path separately in a throwaway script: time
   `repository.fetch_filtered_bookings(filters)` and each `metrics.*` call with
   `time.perf_counter()`, and compare the total with one `*_sql` helper over the
   same filters. Record row counts as well as elapsed time.
6. Re-run steps 2–5 after material data growth, a changed filter mix, or any
   index change; attach the plans to the performance section of the release
   review.

## Pagination

- `fetch_sample_rows(filters=None, limit=100, offset=0)` always emits `LIMIT`
  and `OFFSET` (including `OFFSET 0`) over the deterministic `_ordered()` sort,
  so pages do not overlap or repeat.
- Bounds: `limit` is an integer in `1..1000` (default `100`); `offset` is an
  integer in `0..100000` (default `0`). Invalid values raise `ValueError`
  before a statement is built; booleans and floats are rejected.
- `count_filtered_rows(filters=None)` returns the matching total with the same
  bound predicates, so clients can compute page counts.

## Implemented vs recommended

| Status | Item |
|---|---|
| Implemented | Three composite indexes in migration `0002` and `models.py`, with a matching downgrade |
| Implemented | SQL aggregate builders for revenue, cancellations, countries, lead time, per-hotel ADR/stay and monthly bookings (opt-in; chart callers unchanged) |
| Implemented | Validated, deterministic `LIMIT`/`OFFSET` row reads and a filtered count |
| Implemented | This profiling recipe and DB-free tests in `tests/test_data_performance.py` |
| Recommended (not implemented) | Switch `analytics.py` / RAG read paths to the `*_sql` helpers after golden-data equivalence checks |
| Recommended (not implemented) | Materialized aggregates or incremental refresh, debounced rebuilds, and filter-aware caching with tenant isolation |
| Recommended (not implemented) | Keyset pagination for deep scrolling instead of large `OFFSET` values; API-level page parameters |
| Recommended (not implemented) | Recorded `EXPLAIN` measurements, load tests, and any further partial/covering indexes justified by those plans |
