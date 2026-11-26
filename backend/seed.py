"""Seed/import hotel bookings from a cleaned CSV into the database.

Usage:
    python backend/seed.py [--csv PATH] [--truncate] [--dry-run]

The database connection comes from the shared engine in ``backend/data_gen.py``
(which is built from environment-based settings). That engine is imported lazily
on the write path, so ``--dry-run`` needs no app config. Only row counts and the
CSV file name are logged; the connection URL and password are never logged.
"""

import argparse
import logging
import sys
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import insert, text

# Support both `python backend/seed.py` and `python -m backend.seed`.
_BACKEND_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BACKEND_DIR.parent
for _candidate in (str(_BACKEND_DIR), str(_REPO_ROOT)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from models import Base  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_CSV = _REPO_ROOT / "Datasets" / "hotel_bookings_cleaned.csv"
BATCH_SIZE = 1000

_BOOKINGS = Base.metadata.tables["hotel_bookings"]
# `id` is the database-generated primary key; every other model column can be
# populated from the CSV when the corresponding CSV column exists.
_INSERT_COLUMNS = {column.name for column in _BOOKINGS.columns if column.name != "id"}

_INT_COLUMNS = (
    "is_canceled",
    "lead_time",
    "arrival_date_year",
    "arrival_date_day_of_month",
    "stays_in_week_nights",
    "stays_in_weekend_nights",
)
_TEXT_COLUMNS = ("hotel", "arrival_date_month", "country")
_NUMERIC_COLUMNS = ("adr", "revenue")


def _as_bool(values: "pd.Series[Any]") -> "pd.Series[bool]":
    """Coerce a possibly-nullable boolean series to a plain bool series."""
    return values.fillna(False).astype(bool)


def _nonnegative_or_missing(values: "pd.Series[Any]") -> "pd.Series[bool]":
    """Keep missing values (SQL NULL) valid but reject genuine negatives.

    Nullable dtypes produce ``pd.NA`` on comparisons; ``isna()`` must be OR-ed
    in so an NA cannot be turned into ``False`` by ``_as_bool``.
    """
    return _as_bool((values >= 0) | values.isna())


def prepare_rows(csv_path: Path) -> tuple[list[dict[str, Any]], int, int]:
    """Read, map, validate, and clean CSV rows.

    Returns ``(records, rows_read, rows_skipped)``. Missing/NaN values become
    ``None`` (stored as SQL NULL), and ``revenue`` is derived from
    ``adr * (week + weekend stays)`` when it is absent from the CSV.
    """
    frame = pd.read_csv(csv_path)
    rows_read = len(frame)

    # Ignore unknown CSV columns and the database-generated primary key.
    usable_columns = [name for name in frame.columns if name in _INSERT_COLUMNS]
    frame = frame[usable_columns].copy()

    # Invalid numeric text becomes NaN, then a nullable integer/float dtype.
    for name in _INT_COLUMNS:
        if name in frame.columns:
            numeric = pd.to_numeric(frame[name], errors="coerce")
            # Fractional values cannot be stored as integers; treat them as
            # missing instead of failing the cast.
            numeric = numeric.where(numeric.isna() | (numeric % 1 == 0))
            frame[name] = numeric.astype("Int64")
    for name in _NUMERIC_COLUMNS:
        if name in frame.columns:
            frame[name] = pd.to_numeric(frame[name], errors="coerce").astype("float64")

    # Trim text fields and treat blank strings as missing.
    for name in _TEXT_COLUMNS:
        if name in frame.columns:
            frame[name] = frame[name].astype("string").str.strip()

    # Compute revenue when the column is missing or a value is NaN. Missing
    # stay counts contribute zero nights to the derived revenue.
    if "revenue" not in frame.columns:
        frame["revenue"] = float("nan")
    week = (
        frame["stays_in_week_nights"]
        if "stays_in_week_nights" in frame.columns
        else pd.Series(0, index=frame.index, dtype="Int64")
    )
    weekend = (
        frame["stays_in_weekend_nights"]
        if "stays_in_weekend_nights" in frame.columns
        else pd.Series(0, index=frame.index, dtype="Int64")
    )
    total_stays = week.fillna(0).astype("float64") + weekend.fillna(0).astype("float64")
    adr = (
        frame["adr"]
        if "adr" in frame.columns
        else pd.Series(float("nan"), index=frame.index, dtype="float64")
    )
    derived_revenue = adr.astype("float64") * total_stays
    existing_revenue = frame["revenue"].astype("float64")
    frame["revenue"] = existing_revenue.where(existing_revenue.notna(), derived_revenue).round(2)
    if "adr" in frame.columns:
        frame["adr"] = frame["adr"].round(2)

    # Reject rows that would violate the model's NOT NULL / CHECK constraints.
    # Nullable numeric columns may be blank (stored as SQL NULL), so only real
    # negatives are rejected there; NOT NULL columns still require a value.
    valid = pd.Series(True, index=frame.index, dtype=bool)
    if "hotel" in frame.columns:
        valid &= _as_bool(frame["hotel"].fillna("").ne(""))
    else:
        valid &= False
    if "is_canceled" in frame.columns:
        valid &= _as_bool(frame["is_canceled"].isin([0, 1]))
    else:
        valid &= False
    if "adr" in frame.columns:
        valid &= _nonnegative_or_missing(frame["adr"])
    for name in ("lead_time", "stays_in_week_nights", "stays_in_weekend_nights"):
        if name in frame.columns:
            valid &= _nonnegative_or_missing(frame[name])

    rows_skipped = int((~valid).sum())
    frame = frame[valid]

    # Convert pandas/pandas-NA missing values to Python None for SQLAlchemy.
    frame = frame.astype(object)
    frame = frame.where(pd.notna(frame), None)
    return frame.to_dict("records"), rows_read, rows_skipped


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Seed the hotel_bookings table from a cleaned CSV dataset."
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=DEFAULT_CSV,
        help=f"CSV file to import (default: {DEFAULT_CSV})",
    )
    parser.add_argument(
        "--truncate",
        action="store_true",
        help="Delete all existing hotel_bookings rows before importing (opt-in).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the CSV and report row counts without writing to the database.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)

    if not args.csv.is_file():
        logger.error("CSV file not found: %s", args.csv.name)
        return 2

    records, rows_read, rows_skipped = prepare_rows(args.csv)
    rows_to_insert = len(records)
    mode = "dry-run" if args.dry_run else ("truncate" if args.truncate else "append")

    # Deterministic summary: counts and file name only, never connection details.
    logger.info(
        "Seed summary [mode=%s, csv=%s, rows_read=%d, rows_skipped=%d, rows_to_insert=%d]",
        mode,
        args.csv.name,
        rows_read,
        rows_skipped,
        rows_to_insert,
    )

    if args.dry_run:
        logger.info("Dry run complete: no database changes were made.")
        return 0

    if args.truncate:
        logger.warning(
            "TRUNCATE requested: all existing rows in hotel_bookings will be deleted "
            "before import."
        )

    if rows_to_insert == 0:
        logger.info("No rows to insert; database unchanged.")
        return 0

    # Import the engine only on the write path: data_gen builds it from the app
    # settings at import time, which --dry-run must not require.
    from data_gen import engine

    # Delete (when requested) and all batched inserts share one transaction, so
    # a failed import never leaves the table partially populated or empty.
    try:
        with engine.begin() as connection:
            if args.truncate:
                connection.execute(text("DELETE FROM hotel_bookings"))
            for start in range(0, rows_to_insert, BATCH_SIZE):
                connection.execute(insert(_BOOKINGS), records[start : start + BATCH_SIZE])
    finally:
        engine.dispose()

    logger.info("Seed complete [mode=%s, rows_inserted=%d].", mode, rows_to_insert)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
