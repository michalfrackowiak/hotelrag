# Export

`backend/export.py` is a self-contained feature module: it owns its Pydantic
request/error models and its own FastAPI `APIRouter`. The application registers
that router under the configured API prefix, so the endpoint is
`POST /api/v1/export` in the default configuration.

Exports read rows through the same projected, parameterized repository path as
`/analytics` (`repository.fetch_filtered_bookings`) and re-apply the shared
`filters.apply_filters` contract in memory. The KPI summary and chart data
tables come from the shared `metrics.py` functions, so an export and a chart of
the same filtered view report identical numbers. No file is written to the
repository and no network service is contacted.

## Request

```json
{
  "format": "csv",
  "filters": {
    "hotel": "City Hotel",
    "arrival_date_year": 2015,
    "month_from": 3,
    "month_to": 4
  },
  "include_charts": true,
  "max_rows": 500
}
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `format` | `csv` or `html` | required (`pdf` is recognized only to produce a clear 400) | Output format. |
| `filters` | `AnalyticsFilters` or `null` | `null` | The same filters accepted by `/analytics`: `hotel`, `country`, `arrival_date_year`, `is_canceled`, `month_from`, `month_to`. Null means no filters. |
| `include_charts` | boolean | `false` | HTML only: adds static, accessible tables of revenue-by-period and bookings-by-month, using the same metrics as the charts. No JavaScript is emitted. Ignored for CSV, which always contains the row table. |
| `max_rows` | integer | `500` | Hard cap on exported booking rows. Must be between `1` and `1000` (inclusive); booleans and out-of-range values are rejected with `422`. |

Example:

```bash
curl -X POST http://localhost:8000/api/v1/export \
  -H 'Content-Type: application/json' \
  -d '{"format":"csv","filters":{"hotel":"City Hotel"},"max_rows":100}' \
  -o bookings.csv
```

The response is an attachment with a generated, input-independent filename
`hotel-export-<UTC timestamp>.csv` or `.html`. The timestamp is derived from the
generation time, not from the request, so it cannot contain path separators or
user text.

## Formats

### CSV

`Content-Type: text/csv; charset=utf-8`. The file has three parts:

1. A metadata header block of CSV rows whose **first cell is `#`**. Consumers
   should skip those rows before reading the table header. Each line is
   `#,<key>: <value>`; keys are listed below.
2. A header row with the policy-approved, projected analytical columns, in order:
   `hotel`, `is_canceled`, `lead_time`, `arrival_date_year`, `arrival_date_month`,
   `stays_in_week_nights`, `stays_in_weekend_nights`, `country`, `market_segment`,
   `dataset_version`.
   The database `id`, guest-identifying fields and the non-exportable `adr` and
   `revenue` columns are never exported at row level; revenue and ADR remain
   available as aggregate KPIs.
3. At most `max_rows` filtered rows in the repository's deterministic
   year/month/id order. Missing numeric values are written as empty cells and
   cell values are truncated to 300 characters.

### HTML

`Content-Type: text/html; charset=utf-8`. A standalone document with inline CSS
only: no JavaScript, no CDN links, no external fonts or images. It contains a
provenance list, a KPI summary table (revenue, ADR, RevPAR, occupancy, bookings,
cancellation rate, average lead time, average stay), the filtered row table, a
metric definitions table, and optional static chart data tables when
`include_charts` is true. Every data-derived value is escaped with
`html.escape`, so filter strings or booking values containing markup cannot
inject scripts or attributes. KPIs that cannot be computed (for example RevPAR
without a supply figure) display `not available` rather than an invented value.
An empty result still produces a valid report with zero data rows.

### PDF

PDF is **not supported**. There is no new runtime dependency and no PDF engine
decision in this phase. A request with `"format": "pdf"` returns `400` with
`code: "unsupported_format"` and a fixed message. Adding PDF will require an
explicit dependency/licensing decision (for example a pure-Python renderer or a
headless browser service) and a separate roadmap item; the HTML report is
intended to be printable to PDF by the browser in the meantime.

## Included metadata

Both formats contain the same provenance block, generated once per request:

| Key | Source | Meaning |
|---|---|---|
| `generated_at` | `provenance.build_provenance` | Timezone-aware UTC timestamp in ISO-8601 form. |
| `dataset_version` | `DATASET_VERSION` setting | Version of the source dataset. |
| `source` | `DATASET_SOURCE` setting | Name of the source dataset. |
| `app_version` | `provenance.app_version()` | Application version from `pyproject.toml` (fallback `0.1.0`). |
| `period` | `provenance.period_label(filters)` | Active arrival year/month range, or empty when unbounded. |
| `filters` | Active `AnalyticsFilters` | JSON object with only the explicitly set filters. |
| `metric_definitions` | `metric_definitions.METRIC_DEFINITIONS` | One concise definition per metric (name, unit, first sentence of the formula). HTML renders the full definitions, including null and cancelled-booking handling. |
| `row_limit` | `max_rows` from the request | Effective row cap applied to the export. |

The definitions are the same machine-readable contract used by `docs/METRICS.md`
and the chart/RAG paths: revenue, cancellation rate, ADR, stay length, lead
time, supply, RevPAR, occupancy, date, currency, timezone and cancelled booking.

## Limits and errors

- At most `1000` rows and at most `2 MiB` of encoded output per export. If a
  rendered payload exceeds the byte cap, the endpoint returns `413` with
  `code: "payload_too_large"`.
- `max_rows` outside `1..1000`, an unknown format, or malformed filters return
  `422` with the application's `validation_error` code.
- Repository or rendering failures are logged server-side with full details and
  returned as `500` `internal_error` with a fixed message; exception text,
  stack traces, file paths and connection details are never included in the
  response.
- All client-facing errors follow the unified shape
  `{ "detail": str, "code": str, "request_id": str | null }`.
