# Chat sources

Chat answers can carry **citations** that point back to the analytical insight
that grounded them. This page describes those citations, the bounded row
inspector exposed for each one, and the privacy rules that keep the inspector
safe. It implements Phase 3 *Chat sources*.

## Citation fields

`backend/schemas.py:Citation` is produced by `rag._citations_from` from the
metadata of retrieved insight documents. An `AskResponse` carries a
`citations` list (empty for refusals and clarifications).

| Field | Type | Meaning |
|---|---|---|
| `metric` | string | Metric column name of the insight, e.g. `total_revenue`, `cancellation_rate`, `bookings`, `adr`, `avg_lead_time`, `total_stay`. |
| `source` | string | Dataset source from `DATASET_SOURCE` (provenance). |
| `dataset_version` | string | Dataset version from `DATASET_VERSION` (provenance). |
| `period` | string or null | Human-readable arrival period derived from the filters, e.g. `2015 months 2-3`. |
| `filters` | object | The active `AnalyticsFilters` fields (unset fields omitted). This is the exact slice used to build the insight. |
| `supporting_values` | list of objects | Small aggregate rows behind the insight (e.g. `{"year": 2015, "month": "Feb", "total_revenue": 240.0}`). |
| `text` | string | The indexed insight text that was fed to the model. |
| `score` | number or null | Retrieval score when the store provides one. |

The frontend renders these in an expandable **📚 Sources** panel beside each
assistant answer: metric, source and version, period, active filters, the first
five supporting values, the insight text and the retrieval score.

> **Note:** the current `Citation` model does not include the document's
> `dimensions` metadata. The inspection endpoint nevertheless accepts an
> optional `dimension` label so clients that have it can pass it through; the
> frontend omits it and relies on `filters` (which already encode the period
> and dimensions used for the aggregation).

## Source-inspection endpoint

A new self-contained router lives in `backend/chat_sources.py`. It is **not**
registered by this change because `backend/main.py` is owned by the parent
session. Register it there with these exact lines:

```python
# near the other router imports at the top of backend/main.py
from chat_sources import router as chat_sources_router

# alongside the existing app.include_router(...) calls
app.include_router(chat_sources_router, prefix=settings.api_prefix)
```

Once registered, the endpoint is:

```
POST /api/v1/chat-sources
```

### Request body

| Field | Type | Default | Notes |
|---|---|---|---|
| `filters` | `AnalyticsFilters` object or null | `null` | Pass the citation's `filters` verbatim. Validated by the shared schema; bound as SQL parameters. |
| `period` | string (max 120) or null | `null` | Citation period label. Echoed only; never parsed into SQL. |
| `dimension` | string (max 64) or null | `null` | Optional provenance label. Echoed only. |
| `metric` | string (max 64) or null | `null` | Citation metric name. Echoed only. |
| `limit` | integer `1..1000` | `25` | Page size; the upper bound is `repository._MAX_SAMPLE_LIMIT`. |
| `offset` | integer `0..100000` | `0` | Page start; the upper bound is `repository._MAX_SAMPLE_OFFSET`. |

Blank `period`, `dimension` and `metric` strings are normalized to `null`.
Unknown fields in `filters` are ignored by Pydantic, as elsewhere in the API.

### Response body

| Field | Meaning |
|---|---|
| `filters` | Normalized active filters (the same shape as the citation's). |
| `period`, `dimension`, `metric` | Echoed provenance labels. |
| `metric_names` | Sorted names from the shared `metric_definitions.METRIC_DEFINITIONS` dictionary. |
| `columns` | The allowlist of columns actually exposed (`repository.ANALYTICAL_COLUMNS`). |
| `count` | Total number of rows matching `filters` (from `count_filtered_rows`). |
| `limit`, `offset` | The page that was read. |
| `rows` | Up to `limit` JSON-safe row objects in deterministic arrival year/month/id order. Missing values become `null`. |

The frontend shows "Showing *n* of *count* matching rows", the active filters,
the metric names and a compact dataframe. If the request fails, it shows a
safe warning and leaves the answer and its citations untouched.

### Limits and safety

- Rows are read through `repository.fetch_sample_rows(filters, limit, offset,
  columns=ANALYTICAL_COLUMNS)`, which always emits `LIMIT` and `OFFSET` over a
  deterministic sort. There is no code path that returns unbounded rows.
- The total is read through `repository.count_filtered_rows(filters)`, using
  the identical bound predicates, so `count` and the sample always describe
  the same slice.
- No raw SQL, table names, column names or expressions are accepted from the
  client. Filter values are bound parameters; `period` and `dimension` are
  display-only strings.
- Malformed filters or out-of-range pagination produce the API's unified `422`
  validation error. A rejected pagination value reached at read time produces
  `400 Invalid source inspection parameters`. Database or other internal
  failures are logged server-side and return `503 Source inspection
  unavailable`. No exception text, SQL text or connection detail is returned.

## Privacy

- Only `repository.ANALYTICAL_COLUMNS` are projected: `hotel`, `is_canceled`,
  `lead_time`, `arrival_date_year`, `arrival_date_month`, `adr`,
  `stays_in_week_nights`, `stays_in_weekend_nights`, `country`, `revenue`,
  `market_segment`, `dataset_version`. The surrogate `id` and
  `arrival_date_day_of_month` are never returned, and the booking schema
  contains no guest name, email, phone or other PII columns to expose.
- The inspection is read-only: no endpoint mutates bookings, sessions, saved
  views or the FAISS index.
- Request timeouts, session ids and error handling for `/ask` are unchanged;
  the inspector makes its own bounded request with the same configured
  `(connect, read)` timeout and never stores raw exception messages.

## Tests

`tests/test_chat_sources.py` covers bounded pagination, filter and count
propagation from a citation, JSON-safe row conversion, safe error responses and
the frontend's pure request-building helper. Tests are hermetic: no database,
network, Ollama or FAISS index is required, and no custom pytest markers are
used.
