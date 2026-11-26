# Global filters

Global filters are the shared row-selection contract for the dashboard,
comparisons, exports, saved views and RAG insight generation. They are defined
once in `backend/schemas.py` as `AnalyticsFilters`, validated there, and applied
by two paths that must agree:

- `backend/filters.py:apply_filters` — a pure in-memory DataFrame filter.
- `backend/repository.py:apply_filters_to_select` — bound SQL `WHERE`
  predicates used by every analytical read (`build_booking_select`, row-level
  sampling, counts and the optional SQL aggregates).

No metric is recalculated by the filter layer: both paths hand their output to
the same functions in `backend/metrics.py`. Chart data keys are unchanged.

## Filter reference

Every field is optional and defaults to `null`/`None`. A body-less
`POST /analytics` and `AnalyticsFilters()` therefore still mean "all bookings".

| Field | Type | Semantics | Null / blank handling |
|---|---|---|---|
| `hotel` | string | Case-sensitive exact match on `hotel`. | Rows with null/blank `hotel` do not match an active filter. |
| `country` | string | Case-sensitive exact match on `country`. | Null/blank countries are excluded while active; no match when absent. |
| `market_segment` | string | Case-sensitive exact match on `market_segment` (e.g. `Direct`, `Corporate`). Blank input is normalised to "no filter". | Null/blank segments are excluded while active. |
| `is_canceled` | int `0` or `1` | Equality on the cancellation flag. `1` = cancelled. | Non-numeric/null flags never match; schema rejects values outside `{0, 1}`. |
| `arrival_date_year` | int | Equality on `arrival_date_year`. | Missing/invalid years never match. |
| `month_from` | int `1..12` | Inclusive start of the calendar-month range (month number, not name). | Null/blank month names are excluded while a month range is active. |
| `month_to` | int `1..12` | Inclusive end of the calendar-month range. | Same as `month_from`. |
| `arrival_date_from` | ISO date string | Inclusive start of the arrival-date range. | Requires a usable year and a non-blank month; see [Date range mapping](#date-range-mapping). |
| `arrival_date_to` | ISO date string | Inclusive end of the arrival-date range. | Same as `arrival_date_from`. |
| `dataset_version` | string | Case-sensitive exact match on the row's `dataset_version`, allowing a view to pin an imported source version. Blank input is normalised to "no filter". | Rows with null/blank version are excluded while active. |

Text filters are exact matches: they do not trim, fold case or do substring
matching (except that `market_segment` and `dataset_version` are trimmed and an
empty result becomes "no filter"). A filter on a column that is absent from an
in-memory frame is ignored, matching the pre-existing hotel/country behaviour;
in the database, migration 0003 guarantees both new columns exist.

Filters combine with logical AND. `arrival_date_year`, `month_from`/`month_to`
and `arrival_date_from`/`arrival_date_to` may be used together: each adds its
own predicate, so the result is the intersection of all active conditions.

### Date range mapping

Booking rows store arrival year and month, not a full date. An ISO value is
parsed into a year and month and compared through a monotonic key:

```
key = year * 12 + (month - 1)
```

- `YYYY-MM-DD` is accepted; the day is **ignored**, so `2015-07-31` and
  `2015-07-01` select the same July 2015 rows.
- `YYYY-MM` is accepted as shorthand for the first of that month and is
  normalised to `YYYY-MM-DD` in the validated model.
- Both bounds are inclusive, and ranges may cross year boundaries
  (e.g. `2015-11-01` → `2016-02-28`).
- Invalid values (wrong shape, impossible month/day) raise a validation error
  naming the field: `arrival_date_from must be a valid ISO date (YYYY-MM-DD)`.
- An inverted range (`arrival_date_from` after `arrival_date_to`) is rejected;
  `month_from > month_to` is rejected the same way.
- In SQL, the key is built from the bound year and the shared month-number CASE
  expression. Only integer keys are bound (`p_arrival_date_from`,
  `p_arrival_date_to`); user text is never interpolated into SQL text.

`month_from`/`month_to` remain a month-of-year range that applies across every
year in the data. For a chronological range spanning years, use
`arrival_date_from`/`arrival_date_to` instead.

### Dataset version

`dataset_version` filters on a **row-level** column added by migration 0003.
It is nullable with a default of `dev`, so rows imported before the migration
or without a version column in the CSV remain valid and are best-effort pinned
by importing with `dataset_version` in the CSV. The application-level provenance
version (`settings.dataset_version`, `DATASET_VERSION`) still records which
source version produced an artifact; the filter selects rows that carry that
version. Version identifiers must be non-empty, at most 64 characters, and use
only letters, digits, `.`, `_`, `:` or `-`; other values receive a clear
validation error.

`backend/seed.py` automatically includes any model column present in the CSV,
so a CSV with `market_segment` and/or `dataset_version` columns populates them
without a seed-code change. When the CSV omits them, `market_segment` stays
`NULL` and `dataset_version` gets the `dev` default. Text-field trimming and
blank-to-null normalisation are only applied to the older CSV text columns;
newly added columns are stored as provided, so imports that want nulls should
leave the cell empty or omit the column.

## Where active filters are displayed

- **Sidebar:** the 🎛️ *Global filters* controls hold the current selection.
- **Main area:** a prominent "🔎 Active filters" panel appears immediately
  above the KPI strip, all charts and the comparison table, and stays visible
  above the chat answers. With no filters it explicitly says all bookings are
  shown.
- **Every chart:** `backend/analytics.py` attaches provenance to all seven
  figures via `layout.meta`, whose `filters` object contains every active
  field. Chart data keys and traces are unchanged.
- **Chat answers:** retrieved insights carry the same `filters` object in their
  metadata, surfaced as the `filters` field of each `Citation` and rendered in
  the frontend's Sources panel.
- **Exports:** CSV metadata comments and the HTML provenance block include the
  active filters, dataset version, source, generation time and metric
  definitions.

## Endpoints and paths that honour filters

| Endpoint / path | How filters are used |
|---|---|
| `POST /analytics` | `AnalyticsRequest.filters` → SQL predicates + in-memory re-apply; all charts and the KPI summary use the same filtered rows. |
| `POST /compare` | `ComparisonRequest.filters` → same repository path; dimension comparisons can additionally group by `market_segment`. |
| `POST /export` | `ExportRequest.filters` → same repository path; provenance embeds the active filters in CSV/HTML. |
| `POST/GET/PUT /views` | Saved views persist and restore the identical `AnalyticsFilters` object, including all new fields. |
| RAG index rebuild (`rag.update_insights` / `ensure_index_ready`) | Accepts `AnalyticsFilters` to build insights for a filtered slice; insight metadata (and thus citations) records the active filters. |
| `POST /ask` | `AskRequest` has **no** `filters` field, so chat requests are unchanged. Answers still display filters through citation metadata from the indexed insights, and the global panel shows the dashboard's active filters next to the conversation. To answer questions for a specific slice, rebuild the index with those filters. |

No custom marker or extra dependency is required by this contract. Validation
errors use the API's unified `422` error schema with a field-specific message.
