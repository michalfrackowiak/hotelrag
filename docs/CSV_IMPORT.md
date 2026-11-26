# CSV import

`backend/imports.py` provides a self-contained import workflow: column mapping,
validation, duplicate detection, row-level error reports, dry runs, bounded
inserts, an audit-style history and rollback. It owns its own FastAPI
`APIRouter`, which the application registers under the configured API prefix
(e.g. `/api/v1/imports/...`).

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/imports/preview` | Dry run. Returns mapping, counts and row errors. Makes **no** database or file changes. |
| `POST` | `/imports` | Validate and commit an import. Returns counts and the new `import_id`. |
| `GET` | `/imports` | List import history entries, newest first. |
| `GET` | `/imports/{import_id}` | Return one history entry; `404` when unknown. |
| `POST` | `/imports/{import_id}/rollback` | Delete the rows inserted by that import; `404` when unknown. |

All endpoints accept a CSV multipart upload field named `file` where applicable.
The optional request header `X-User-ID` is recorded for auditing. It is **not**
authentication: when absent, the user is recorded as `anonymous`.

Example:

```bash
curl -F "file=@bookings.csv" http://localhost:8000/api/v1/imports/preview
curl -H "X-User-ID: analyst-1" -F "file=@bookings.csv" \
  http://localhost:8000/api/v1/imports
curl -X POST -H "X-User-ID: analyst-1" \
  http://localhost:8000/api/v1/imports/<import_id>/rollback
```

## Column mapping

Header names are normalized before matching: lowercased, trimmed, punctuation
and separators removed, and runs of underscores collapsed. A normalized header
is matched against canonical booking columns first, then a small alias table.
Unmapped headers are ignored and reported in `unmapped_columns`. A second header
resolving to an already-used canonical column is also reported as unmapped
rather than silently overwriting the first one.

Canonical columns (the database columns other than the generated primary key
`id`) and accepted aliases:

| Canonical column | Accepted aliases (after normalization) |
|---|---|
| `hotel` | `hotel`, `hotel_name`, `property`, `property_name` |
| `is_canceled` | `is_canceled`, `is_cancelled`, `cancelled`, `canceled`, `cancellation` |
| `lead_time` | `lead_time`, `lead`, `lead_days`, `leadtime` |
| `arrival_date_year` | `arrival_date_year`, `arrival_year`, `year` |
| `arrival_date_month` | `arrival_date_month`, `arrival_month`, `month` |
| `arrival_date_day_of_month` | `arrival_date_day_of_month`, `arrival_day`, `day_of_month`, `day` |
| `adr` | `adr`, `average_daily_rate`, `daily_rate`, `rate` |
| `stays_in_week_nights` | `stays_in_week_nights`, `week_nights`, `week_nights_stay` |
| `stays_in_weekend_nights` | `stays_in_weekend_nights`, `weekend_nights`, `weekend_nights_stay` |
| `country` | `country`, `country_code`, `nation` |
| `revenue` | `revenue`, `total_revenue`, `gross_revenue`, `amount` |

`hotel` and `is_canceled` are required. If either is missing, the preview lists
it in `missing_required_columns` and a commit is refused with `400`. All other
columns are optional; absent values become SQL `NULL`.

The preview's `mapped_columns` is an object of canonical column name → source
header, so a client can see exactly how its headers were interpreted.

## Validation semantics

Parsing, cleaning and revenue derivation are delegated to
`seed.prepare_rows`, which is the same helper used by the seed command. This
import module does not duplicate any metric formula. In particular:

- Non-numeric text in numeric columns is coerced to missing (`NULL`), and
  fractional values in integer columns are treated as missing.
- Text fields are trimmed; blank strings become missing.
- `revenue` is derived as `adr × (week nights + weekend nights)` only when the
  stored value is absent or missing; a stored value always wins. Derived values
  are rounded to cents, matching the seed importer.
- A row is rejected when `hotel` is blank/missing, when `is_canceled` is not
  `0` or `1`, or when `adr`, `lead_time`, `stays_in_week_nights` or
  `stays_in_weekend_nights` is negative. These mirror the model's NOT NULL and
  CHECK constraints.

Row-level errors are returned as `RowError` objects:

- `row`: zero-based index into CSV **data** rows (the header is not counted).
- `column`: the canonical column that failed, or `""` for a row-level problem.
- `message`: a fixed explanation; exception text is never included.

Error reporting is capped at 200 entries. When the cap is reached a final
row-level entry (`row: -1`) states that additional errors were omitted; the
counts remain complete.

## Duplicate detection

Only valid rows participate in duplicate detection. Each cleaned row is
fingerprinted with SHA-256 over its canonical values in a fixed order (nulls
normalize consistently). The first occurrence is kept; later identical rows are
counted as duplicates, excluded from insertion, and reported as row-level
errors such as `Duplicate of row 0`. Because fingerprints are computed after
cleaning and revenue derivation, two rows that differ only in an unmapped
column or in whether revenue was explicit are still recognized as duplicates.

## Dry run

`POST /imports/preview` is the dry run. It parses CSV text through an in-memory
buffer and calls `validate_rows`, which performs no database work, no file
writes, and no history or index changes. It returns:

- `mapped_columns`, `unmapped_columns`, `missing_required_columns`
- `rows_read`, `rows_valid` (valid before de-duplication), `rows_invalid`,
  `rows_duplicate`, `rows_to_insert` (what a commit would insert)
- `row_errors` and `dry_run: true`

The committed `POST /imports` response has the shape
`{ import_id, inserted, skipped, duplicates, errors }`, where `errors` uses the
same `RowError` list. `skipped` is the count of invalid rows; `duplicates` is
reported separately.

## History and rollback

Every committed import appends an `ImportHistoryEntry` containing the import
id, UTC timestamp, normalized `X-User-ID` (or `anonymous`), basename of the
uploaded file, counts, and rollback status. The history is thread-safe and
bounded to 200 entries; older entries are evicted first.

Rollback deletes **only** the primary keys generated for that import. Keys are
captured from the insert's `RETURNING` clause and deleted with parameterized
`DELETE ... WHERE id IN (...)` statements in batches of at most 500, all in a
single transaction. Rollback is idempotent: a second call reports
`deleted: 0` and `already_rolled_back: true` without running SQL again. An
unknown id returns `404 Import not found`.

**Limitations**

- History lives only in the backend process. Restarting the process, or running
  more than one worker/replica, loses or partitions the history: a rollback can
  only be issued to the process that performed the import. Durable, shared
  import jobs are a later roadmap item.
- Rollback covers only the `hotel_bookings` rows inserted by the import. It does
  not undo derived analytics caches, FAISS indexes or downstream artifacts;
  those must be rebuilt through their normal update path.
- File uploads are capped at 5 MiB (in addition to the application-level request
  body limit). Inserts are batched at 1000 rows; deletes at 500 keys.

## Errors

Client-facing messages are fixed sentences; internal exception text, stack
traces, file paths and connection details are logged server-side and never
returned. Status codes follow the application's unified error schema:

| Status | Meaning |
|---|---|
| `400` | Invalid file, empty file, non-UTF-8 content, no recognized columns, or missing required columns. |
| `404` | Unknown import id. |
| `413` | Upload exceeds the size limit. |
| `500` | Import or rollback failed; logged with full details server-side. |
