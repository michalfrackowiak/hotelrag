"""CSV import previews, validated inserts, history and rollback.

This module is deliberately self-contained: it owns its Pydantic models, its
``APIRouter`` and its in-memory history store, so it can be registered by the
application without changing any other feature module.

Design rules:

* ``validate_rows`` is the dry-run engine. It never touches the database and
  never writes a file: CSV text is parsed from an in-memory buffer and the
  authoritative cleaning/revenue derivation is delegated to
  ``seed.prepare_rows`` (no metric formula is duplicated here).
* A preview reports column aliases, unmapped headers, missing required columns,
  row-level errors and duplicate counts.
* Inserts record the generated primary keys so rollback deletes exactly those
  rows with bounded, parameterized statements. Idempotency is enforced by the
  history entry's ``rolled_back`` flag.
* History is in-memory and therefore process-local. See ``docs/CSV_IMPORT.md``.
"""

import hashlib
import io
import json
import logging
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import abuse
import pandas as pd
import seed
from fastapi import APIRouter, File, Header, HTTPException, UploadFile
from models import Base
from pydantic import BaseModel, Field
from sqlalchemy import delete, insert

from schemas import ErrorResponse

router = APIRouter()
logger = logging.getLogger(__name__)


def _invalidate_analytics_cache() -> None:
    """Drop cached analytics after data mutations (best effort, no exception text)."""
    try:
        import cache

        cache.invalidate_on_data_change()
    except Exception:  # pragma: no cover - cache is optional at this boundary
        logger.debug("Analytics cache invalidation unavailable", exc_info=True)


# --- Limits ------------------------------------------------------------------
# A single upload is capped before parsing. The application-level body limit
# (settings.max_request_body_bytes) also applies when registered under main.
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_BATCH_SIZE = 1000
MAX_ROLLBACK_BATCH = 500
MAX_HISTORY_ENTRIES = 200
MAX_ROW_ERRORS = 200

# --- Fixed, safe client messages ---------------------------------------------
# These strings never include exception text, file paths or connection details.
MSG_INVALID_FILE = "Invalid CSV file"
MSG_EMPTY_FILE = "CSV file is empty"
MSG_NO_COLUMNS = "CSV file has no recognized columns"
MSG_UNREADABLE = "CSV file could not be read"
MSG_NOT_CSV = "Only CSV files are supported"
MSG_TOO_LARGE = "CSV file exceeds the maximum allowed size"
MSG_NOT_UTF8 = "CSV file must be UTF-8 encoded"
MSG_NOT_FOUND = "Import not found"
MSG_IMPORT_FAILED = "Import failed"
MSG_ROLLBACK_FAILED = "Rollback failed"
ANONYMOUS_USER = "anonymous"
ROW_LEVEL_COLUMN = ""  # empty column marks a row-level error, e.g. a duplicate

# The generated ``id`` is excluded: it is owned by the database, never by a CSV.
_TABLE = Base.metadata.tables["hotel_bookings"]
CANONICAL_COLUMNS: tuple[str, ...] = tuple(
    column.name for column in _TABLE.columns if column.name != "id"
)
REQUIRED_COLUMNS: tuple[str, ...] = ("hotel", "is_canceled")

# Alias table: normalized source header -> canonical booking column. Aliases are
# intentionally conservative so a misspelled header is reported, not silently
# dropped into the wrong metric.
_ALIASES: dict[str, tuple[str, ...]] = {
    "hotel": ("hotel", "hotel_name", "property", "property_name"),
    "is_canceled": (
        "is_canceled",
        "is_cancelled",
        "cancelled",
        "canceled",
        "cancellation",
    ),
    "lead_time": ("lead_time", "lead", "lead_days", "leadtime"),
    "arrival_date_year": ("arrival_date_year", "arrival_year", "year"),
    "arrival_date_month": ("arrival_date_month", "arrival_month", "month"),
    "arrival_date_day_of_month": (
        "arrival_date_day_of_month",
        "arrival_day",
        "day_of_month",
        "day",
    ),
    "adr": ("adr", "average_daily_rate", "daily_rate", "rate"),
    "stays_in_week_nights": ("stays_in_week_nights", "week_nights", "week_nights_stay"),
    "stays_in_weekend_nights": (
        "stays_in_weekend_nights",
        "weekend_nights",
        "weekend_nights_stay",
    ),
    "country": ("country", "country_code", "nation"),
    "revenue": ("revenue", "total_revenue", "gross_revenue", "amount"),
}


def _normalize_header(value: object) -> str:
    """Lowercase, strip punctuation and collapse separators in a CSV header."""
    text = str(value).strip().lower()
    text = re.sub(r"[\s\-]+", "_", text)
    text = re.sub(r"[^a-z0-9_]", "", text)
    return re.sub(r"_+", "_", text).strip("_")


_ALIAS_LOOKUP: dict[str, str] = {}
for _canonical, _names in _ALIASES.items():
    for _name in _names:
        _ALIAS_LOOKUP.setdefault(_normalize_header(_name), _canonical)


# --- Pydantic contracts (local to this feature) ------------------------------


class RowError(BaseModel):
    """One problem found in one CSV row.

    ``row`` is a zero-based index into the CSV data rows (the header is not
    counted). ``column`` is a canonical booking column name; an empty string
    means a row-level problem such as a duplicate. ``message`` is a fixed,
    safe explanation and never contains exception text.
    """

    row: int
    column: str
    message: str


class ImportPreview(BaseModel):
    """Result of a dry run: no database or file changes are made."""

    mapped_columns: dict[str, str] = Field(default_factory=dict)
    unmapped_columns: list[str] = Field(default_factory=list)
    missing_required_columns: list[str] = Field(default_factory=list)
    rows_read: int
    rows_valid: int
    rows_invalid: int
    rows_duplicate: int
    rows_to_insert: int
    row_errors: list[RowError] = Field(default_factory=list)
    dry_run: bool = True


class ImportResult(BaseModel):
    """Outcome of a committed import."""

    import_id: str
    inserted: int
    skipped: int
    duplicates: int
    errors: list[RowError] = Field(default_factory=list)


class ImportHistoryEntry(BaseModel):
    """Audit-style metadata for one import. There is no real authentication."""

    import_id: str
    created_at: datetime
    user_id: str
    filename: str | None = None
    rows_read: int
    inserted: int
    skipped: int
    duplicates: int
    rolled_back: bool = False
    rolled_back_at: datetime | None = None
    rolled_back_by: str | None = None


class RollbackResult(BaseModel):
    """Outcome of a rollback. A second call is a safe no-op."""

    import_id: str
    deleted: int
    already_rolled_back: bool


# --- Errors ------------------------------------------------------------------


class ImportError(Exception):
    """Base class for expected, client-safe import failures."""


class InvalidCSVError(ImportError):
    """The upload could not be parsed as a usable CSV."""


class MissingRequiredColumnsError(ImportError):
    """A required canonical column is absent from the header."""

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)
        super().__init__("Missing required columns")


class UnknownImportError(ImportError):
    """No history entry exists for the requested import id."""


# --- Column mapping ----------------------------------------------------------


@dataclass(frozen=True)
class ColumnMapping:
    """Resolved header mapping plus the headers/columns that could not be used."""

    mapped: dict[str, str] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)
    missing_required: list[str] = field(default_factory=list)


def map_columns(header: Sequence[object]) -> ColumnMapping:
    """Map CSV headers onto canonical booking columns.

    Header matching normalizes case, whitespace, hyphens and punctuation, then
    checks canonical names and the alias table. The first header winning a
    canonical column is used; a second header for the same target is reported as
    unmapped instead of silently overwriting data.
    """
    mapped: dict[str, str] = {}
    unmapped: list[str] = []
    used: set[str] = set()
    for original in header:
        target = _ALIAS_LOOKUP.get(_normalize_header(original))
        if target is None or target in used:
            unmapped.append(str(original))
            continue
        mapped[target] = str(original)
        used.add(target)
    missing = [name for name in REQUIRED_COLUMNS if name not in mapped]
    return ColumnMapping(mapped=mapped, unmapped=unmapped, missing_required=missing)


# --- Validation --------------------------------------------------------------


@dataclass(frozen=True)
class RowValidation:
    """Everything a preview or an insert needs after a single CSV parse."""

    mapping: ColumnMapping
    records: list[dict[str, Any]]
    insert_records: list[dict[str, Any]]
    fingerprints: list[str]
    rows_read: int
    rows_invalid: int
    rows_duplicate: int
    row_errors: list[RowError]

    @property
    def rows_valid(self) -> int:
        """Rows that passed validation, before duplicate removal."""
        return len(self.records)

    @property
    def rows_to_insert(self) -> int:
        """Rows that would actually be inserted (valid and not duplicate)."""
        return len(self.insert_records)

    def to_preview(self) -> ImportPreview:
        """Render this validation as a safe, dry-run response."""
        return ImportPreview(
            mapped_columns=dict(self.mapping.mapped),
            unmapped_columns=list(self.mapping.unmapped),
            missing_required_columns=list(self.mapping.missing_required),
            rows_read=self.rows_read,
            rows_valid=self.rows_valid,
            rows_invalid=self.rows_invalid,
            rows_duplicate=self.rows_duplicate,
            rows_to_insert=self.rows_to_insert,
            row_errors=list(self.row_errors),
            dry_run=True,
        )


def _parse_csv(source: str | Path) -> pd.DataFrame:
    """Parse CSV text (``str``) or a UTF-8 file (``Path``) in memory only."""
    if isinstance(source, Path):
        try:
            text = source.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            raise InvalidCSVError(MSG_UNREADABLE) from None
    else:
        text = source
    if not text.strip():
        raise InvalidCSVError(MSG_EMPTY_FILE)
    try:
        return pd.read_csv(io.StringIO(text))
    except pd.errors.EmptyDataError:
        raise InvalidCSVError(MSG_EMPTY_FILE) from None
    except (pd.errors.ParserError, ValueError, UnicodeError):
        raise InvalidCSVError(MSG_INVALID_FILE) from None


def _row_errors(frame: pd.DataFrame) -> dict[int, list[RowError]]:
    """Return per-row errors using the same predicates as ``seed.prepare_rows``.

    This only produces messages. The authoritative cleaned records, numeric
    coercion, null handling and revenue derivation all come from
    ``seed.prepare_rows``; the shared helpers below keep the two in sync.
    """
    work = frame.copy()
    for name in seed._INT_COLUMNS:
        if name in work.columns:
            numeric = pd.to_numeric(work[name], errors="coerce")
            numeric = numeric.where(numeric.isna() | (numeric % 1 == 0))
            work[name] = numeric.astype("Int64")
    for name in seed._NUMERIC_COLUMNS:
        if name in work.columns:
            work[name] = pd.to_numeric(work[name], errors="coerce").astype("float64")
    for name in seed._TEXT_COLUMNS:
        if name in work.columns:
            work[name] = work[name].astype("string").str.strip()

    grouped: dict[int, list[RowError]] = {}

    def flag(index: Any, column: str, message: str) -> None:
        grouped.setdefault(int(index), []).append(
            RowError(row=int(index), column=column, message=message)
        )

    if "hotel" in work.columns:
        bad = ~seed._as_bool(work["hotel"].fillna("").ne(""))
    else:
        bad = pd.Series(True, index=work.index, dtype=bool)
    for index in work.index[bad]:
        flag(index, "hotel", "Hotel is required")

    if "is_canceled" in work.columns:
        bad = ~seed._as_bool(work["is_canceled"].isin([0, 1]))
    else:
        bad = pd.Series(True, index=work.index, dtype=bool)
    for index in work.index[bad]:
        flag(index, "is_canceled", "is_canceled must be 0 or 1")

    for name in ("adr", "lead_time", "stays_in_week_nights", "stays_in_weekend_nights"):
        if name not in work.columns:
            continue
        bad = ~seed._nonnegative_or_missing(work[name])
        for index in work.index[bad]:
            flag(index, name, f"{name} must be non-negative or blank")
    return grouped


def _json_value(value: Any) -> Any:
    """Normalize pandas/numpy scalars so fingerprints are stable across runs."""
    if value is None:
        return None
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:  # pragma: no cover - defensive for exotic scalars
            pass
    if isinstance(value, float):
        return round(value, 6)
    return value


def _fingerprint(record: dict[str, Any]) -> str:
    """Stable SHA-256 fingerprint of a cleaned row's canonical values."""
    payload = [_json_value(record.get(name)) for name in CANONICAL_COLUMNS]
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def validate_rows(csv_text_or_path: str | Path) -> RowValidation:
    """Parse, map, validate and de-duplicate a CSV without any DB or file writes.

    ``str`` input is CSV text; ``Path`` input is a UTF-8 file. Passing a path as
    a plain string will be treated as CSV text, so wrap paths in ``Path``.
    """
    frame = _parse_csv(csv_text_or_path)
    mapping = map_columns(frame.columns)
    selected = [name for name in CANONICAL_COLUMNS if name in mapping.mapped]
    if not selected:
        raise InvalidCSVError(MSG_NO_COLUMNS)

    mapped = frame[[mapping.mapped[name] for name in selected]].copy()
    mapped.columns = selected
    mapped = mapped.reset_index(drop=True)

    errors_by_row = _row_errors(mapped)
    invalid_indexes = set(errors_by_row)
    candidate_indexes = [i for i in range(len(mapped)) if i not in invalid_indexes]

    # Delegate cleaning, revenue derivation and the authoritative skipped count
    # to the seed importer. An in-memory buffer keeps dry runs file-free.
    buffer = io.StringIO()
    mapped.to_csv(buffer, index=False)
    buffer.seek(0)
    records, rows_read, rows_skipped = seed.prepare_rows(buffer)  # type: ignore[arg-type]

    if len(candidate_indexes) != len(records):
        # Defensive fallback: seed's records are authoritative; the predicates
        # above normally agree exactly, so this should not be reached.
        candidate_indexes = list(range(len(records)))

    row_errors = [error for index in sorted(errors_by_row) for error in errors_by_row[index]]
    insert_records: list[dict[str, Any]] = []
    fingerprints: list[str] = []
    seen: dict[str, int] = {}
    duplicates = 0
    for position, record in enumerate(records):
        fingerprint = _fingerprint(record)
        source_row = candidate_indexes[position]
        if fingerprint in seen:
            duplicates += 1
            row_errors.append(
                RowError(
                    row=source_row,
                    column=ROW_LEVEL_COLUMN,
                    message=f"Duplicate of row {seen[fingerprint]}",
                )
            )
            continue
        seen[fingerprint] = source_row
        insert_records.append(record)
        fingerprints.append(fingerprint)

    row_errors.sort(key=lambda error: error.row)
    if len(row_errors) > MAX_ROW_ERRORS:
        row_errors = row_errors[:MAX_ROW_ERRORS]
        row_errors.append(
            RowError(row=-1, column=ROW_LEVEL_COLUMN, message="Additional row errors omitted")
        )

    return RowValidation(
        mapping=mapping,
        records=list(records),
        insert_records=insert_records,
        fingerprints=fingerprints,
        rows_read=rows_read,
        rows_invalid=rows_skipped,
        rows_duplicate=duplicates,
        row_errors=row_errors,
    )


# --- Database helpers (write path only) --------------------------------------


def _resolve_engine(engine: Any = None) -> Any:
    """Use an injected engine in tests, otherwise the shared app engine."""
    if engine is not None:
        return engine
    from data_gen import engine as shared_engine

    return shared_engine


def _insert_records(engine: Any, records: Sequence[dict[str, Any]]) -> list[int]:
    """Insert records in bounded batches and return generated primary keys."""
    if not records:
        return []

    table = Base.metadata.tables["hotel_bookings"]
    inserted_ids: list[int] = []
    with engine.begin() as connection:
        for start in range(0, len(records), MAX_BATCH_SIZE):
            batch = list(records[start : start + MAX_BATCH_SIZE])
            result = connection.execute(
                insert(table).returning(table.c.id),
                batch,
            )
            inserted_ids.extend(int(row[0]) for row in result)
    return inserted_ids


def _delete_ids(engine: Any, ids: Sequence[int]) -> int:
    """Delete recorded primary keys in bounded, parameterized batches."""
    if not ids:
        return 0

    table = Base.metadata.tables["hotel_bookings"]
    deleted = 0
    with engine.begin() as connection:
        for start in range(0, len(ids), MAX_ROLLBACK_BATCH):
            batch = list(ids[start : start + MAX_ROLLBACK_BATCH])
            result = connection.execute(delete(table).where(table.c.id.in_(batch)))
            # Only rows that were actually present count as deleted. Counting
            # ``len(batch)`` over-reported rollbacks when a row had already been
            # removed (F11).
            deleted += max(int(result.rowcount), 0)
    return deleted


# --- In-memory history -------------------------------------------------------


@dataclass
class _StoredImport:
    """Internal history record: public metadata plus private primary keys."""

    entry: ImportHistoryEntry
    inserted_ids: list[int] = field(default_factory=list)


def _utcnow() -> datetime:
    """Return the current UTC time; isolated for testability."""
    return datetime.now(UTC)


class ImportHistory:
    """Thread-safe, bounded, process-local audit trail of imports."""

    def __init__(self, max_entries: int = MAX_HISTORY_ENTRIES) -> None:
        self.max_entries = max_entries
        self._records: dict[str, _StoredImport] = {}
        self._lock = threading.RLock()

    def record(self, entry: ImportHistoryEntry, inserted_ids: Sequence[int] = ()) -> None:
        """Store an import and the primary keys its rollback may delete."""
        with self._lock:
            self._records[entry.import_id] = _StoredImport(
                entry=entry, inserted_ids=list(inserted_ids)
            )
            while len(self._records) > self.max_entries:
                oldest = next(iter(self._records))
                del self._records[oldest]

    def list(self) -> list[ImportHistoryEntry]:
        """Return copies of all entries, newest first."""
        with self._lock:
            return [
                stored.entry.model_copy(deep=True)
                for stored in reversed(list(self._records.values()))
            ]

    def get(self, import_id: str) -> ImportHistoryEntry | None:
        """Return a copy of one entry, or None when the id is unknown."""
        with self._lock:
            stored = self._records.get(import_id)
            return None if stored is None else stored.entry.model_copy(deep=True)

    def rollback(
        self,
        import_id: str,
        user_id: str = ANONYMOUS_USER,
        engine: Any = None,
    ) -> RollbackResult:
        """Delete only the rows inserted by ``import_id``; safe to call twice.

        The history lock guards only in-memory state: database I/O and cache
        invalidation run while it is released, then the entry is re-checked
        before it is marked rolled back (F11). A concurrent rollback that wins
        the race therefore reports ``already_rolled_back`` instead of double
        counting deletions.
        """
        with self._lock:
            stored = self._records.get(import_id)
            if stored is None:
                raise UnknownImportError(MSG_NOT_FOUND)
            if stored.entry.rolled_back:
                return RollbackResult(import_id=import_id, deleted=0, already_rolled_back=True)
            ids = list(stored.inserted_ids)

        # No lock held across I/O: a slow delete cannot block history readers.
        resolved = _resolve_engine(engine)
        deleted = _delete_ids(resolved, ids)

        with self._lock:
            current = self._records.get(import_id)
            if current is None:
                raise UnknownImportError(MSG_NOT_FOUND)
            if current.entry.rolled_back:
                return RollbackResult(import_id=import_id, deleted=0, already_rolled_back=True)
            current.entry.rolled_back = True
            current.entry.rolled_back_at = _utcnow()
            current.entry.rolled_back_by = user_id

        _invalidate_analytics_cache()
        return RollbackResult(import_id=import_id, deleted=deleted, already_rolled_back=False)

    def clear(self) -> None:
        """Drop all history (used when resetting in-process state)."""
        with self._lock:
            self._records.clear()


import_history = ImportHistory()


# --- Import execution --------------------------------------------------------


def execute_import(
    csv_text_or_path: str | Path,
    filename: str | None = None,
    user_id: str = ANONYMOUS_USER,
    engine: Any = None,
) -> ImportResult:
    """Validate a CSV, insert the valid non-duplicate rows and record history."""
    validation = validate_rows(csv_text_or_path)
    if validation.mapping.missing_required:
        raise MissingRequiredColumnsError(validation.mapping.missing_required)

    resolved = _resolve_engine(engine)
    inserted_ids = _insert_records(resolved, validation.insert_records)
    entry = ImportHistoryEntry(
        import_id=uuid4().hex,
        created_at=_utcnow(),
        user_id=user_id,
        filename=_safe_filename(filename),
        rows_read=validation.rows_read,
        inserted=validation.rows_to_insert,
        skipped=validation.rows_invalid,
        duplicates=validation.rows_duplicate,
    )
    import_history.record(entry, inserted_ids)
    _invalidate_analytics_cache()
    return ImportResult(
        import_id=entry.import_id,
        inserted=entry.inserted,
        skipped=entry.skipped,
        duplicates=entry.duplicates,
        errors=list(validation.row_errors),
    )


# --- HTTP layer --------------------------------------------------------------


def _user_id(header_value: str | None) -> str:
    """Normalize the optional audit identity; never treat it as authentication."""
    normalized = (header_value or "").strip()
    return normalized[:128] if normalized else ANONYMOUS_USER


def _safe_filename(filename: str | None) -> str | None:
    """Keep only the basename so local directory paths never enter the audit log."""
    if not filename:
        return None
    return Path(filename.replace("\\", "/")).name or None


def _upload_limit() -> int:
    """Return the effective upload cap.

    ``config`` is imported lazily so pure unit tests that exercise validation
    without application settings keep the module constant as a safe fallback.
    The configured ceiling is the primary cap, bounded by this endpoint's own
    hard limit; the 413 detail stays fixed.
    """
    try:
        from config import settings

        configured = settings.max_upload_bytes
    except (ImportError, ValueError, AttributeError):
        return MAX_UPLOAD_BYTES
    return min(configured, MAX_UPLOAD_BYTES)


async def _read_upload(file: UploadFile) -> str:
    """Read a bounded UTF-8 CSV upload with fixed, safe error messages."""
    if not (file.filename or "").lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail=MSG_NOT_CSV)
    limit = _upload_limit()
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=MSG_TOO_LARGE)
    if not data.strip():
        raise HTTPException(status_code=400, detail=MSG_EMPTY_FILE)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail=MSG_NOT_UTF8) from None


@router.post(
    "/imports/preview",
    response_model=ImportPreview,
    responses={
        400: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
    },
)
async def preview_import(file: UploadFile = File(...)) -> ImportPreview:
    """Dry run: map, validate and count rows without touching the database."""
    text = await _read_upload(file)
    try:
        return validate_rows(text).to_preview()
    except InvalidCSVError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post(
    "/imports",
    response_model=ImportResult,
    responses={
        400: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        500: {"model": ErrorResponse},
    },
)
async def import_csv(
    file: UploadFile = File(...),
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
) -> ImportResult:
    """Validate and commit an import, recording it in process-local history."""
    text = await _read_upload(file)
    try:
        result = execute_import(
            text,
            filename=_safe_filename(file.filename),
            user_id=_user_id(x_user_id),
        )
    except InvalidCSVError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except MissingRequiredColumnsError as exc:
        detail = "CSV is missing required columns: " + ", ".join(exc.names)
        raise HTTPException(status_code=400, detail=detail) from None
    except Exception:
        # Log the full failure server-side; clients only see a fixed sentence.
        logger.exception("CSV import failed")
        raise HTTPException(status_code=500, detail=MSG_IMPORT_FAILED) from None
    # Only identifiers and the provisional caller reach the audit helper; the
    # CSV body, filename and exception text are never logged there.
    abuse.audit_action("import", target_id=result.import_id, caller=_user_id(x_user_id))
    return result


@router.get("/imports", response_model=list[ImportHistoryEntry])
async def list_imports() -> list[ImportHistoryEntry]:
    """List import history entries, newest first."""
    return import_history.list()


@router.get(
    "/imports/{import_id}",
    response_model=ImportHistoryEntry,
    responses={404: {"model": ErrorResponse}},
)
async def get_import(import_id: str) -> ImportHistoryEntry:
    """Return one import's audit entry or a safe 404."""
    entry = import_history.get(import_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=MSG_NOT_FOUND)
    return entry


@router.post(
    "/imports/{import_id}/rollback",
    response_model=RollbackResult,
    responses={404: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
)
async def rollback_import(
    import_id: str,
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
) -> RollbackResult:
    """Delete exactly the rows inserted by one import; repeat calls are safe."""
    try:
        result = import_history.rollback(import_id, user_id=_user_id(x_user_id))
    except UnknownImportError:
        raise HTTPException(status_code=404, detail=MSG_NOT_FOUND) from None
    except Exception:
        logger.exception("Import rollback failed")
        raise HTTPException(status_code=500, detail=MSG_ROLLBACK_FAILED) from None
    abuse.audit_action("rollback", target_id=result.import_id, caller=_user_id(x_user_id))
    return result
