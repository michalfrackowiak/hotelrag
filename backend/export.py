"""CSV and HTML exports of filtered booking tables and KPI reports.

This feature is self-contained: it defines its own request/error models and its
own ``APIRouter``, so the application only has to register one router. Rows are
read exclusively through ``repository.fetch_filtered_bookings`` (projected
columns, bound filter parameters, deterministic ordering); the pure
``filters.apply_filters`` contract is re-applied so exported numbers match the
dashboard exactly. Nothing is written to disk and no network service is used.

Both formats embed the same provenance block: generation time (UTC ISO-8601),
dataset version and source, application version, active filters and a metric
definition summary. HTML also renders the shared ``metrics.kpi_summary`` and,
optionally, static chart data tables; it contains no JavaScript and no external
assets, and every data value is HTML-escaped.

PDF is deliberately not generated: it would require a new dependency and a
packaging decision. A PDF request returns a stable 400 ``unsupported_format``
error instead of a silent fallback or a generic validation failure.
"""

import csv
import html
import io
import json
import logging
from datetime import UTC, datetime
from typing import Literal, SupportsFloat, cast

import data_protection
import pandas as pd
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, field_validator

import metrics
import repository
from filters import apply_filters
from metric_definitions import METRIC_DEFINITIONS
from provenance import build_provenance, period_label
from schemas import AnalyticsFilters

router = APIRouter()
logger = logging.getLogger(__name__)

SUPPORTED_FORMATS: tuple[str, ...] = ("csv", "html")
# ``pdf`` is recognized by the model only so the route can answer with the
# explicit unsupported_format error; it is never accepted as a real format.
ExportFormat = Literal["csv", "html", "pdf"]

DEFAULT_MAX_ROWS = 500
MAX_EXPORT_ROWS = 1000  # bounded OUTPUT cap; the repository still materializes the filtered frame
MAX_EXPORT_BYTES = 2 * 1024 * 1024
MAX_CELL_LENGTH = 300

# Row-level exports use only columns approved by the data-protection policy.
# The allowlist is resolved on every call so a policy change takes effect at
# once; sensitive raw fields (adr, revenue) stay available for aggregate KPIs
# computed from the unprojected rows, but are never written to the row table.

_KPI_LABELS: dict[str, str] = {
    "total_revenue": "Total revenue (EUR)",
    "adr": "ADR (EUR per night)",
    "revpar": "RevPAR (EUR per available room)",
    "occupancy": "Occupancy (%)",
    "bookings": "Bookings",
    "cancellation_rate": "Cancellation rate (%)",
    "avg_lead_time": "Average lead time (days)",
    "avg_stay": "Average stay (nights)",
}

MSG_UNSUPPORTED_FORMAT = "PDF export is not available; choose csv or html"
MSG_EXPORT_FAILED = "Export failed"
MSG_PAYLOAD_TOO_LARGE = "Export exceeds the maximum allowed size"


# --- Local Pydantic contracts ------------------------------------------------


class ExportRequest(BaseModel):
    """Body for ``POST /export``.

    ``filters`` reuses the shared analytics contract so an export reproduces
    the same slice as ``/analytics``. ``max_rows`` is a hard row cap (not a
    pagination request), and ``include_charts`` adds static, accessible chart
    data tables to HTML exports only; CSV always contains the row-level table.
    """

    format: ExportFormat
    filters: AnalyticsFilters | None = None
    include_charts: bool = False
    max_rows: int = Field(default=DEFAULT_MAX_ROWS, ge=1, le=MAX_EXPORT_ROWS)

    @field_validator("format", mode="before")
    @classmethod
    def normalize_format(cls, value: object) -> object:
        """Accept case-insensitive format names before Literal validation."""
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("max_rows", mode="before")
    @classmethod
    def reject_boolean_rows(cls, value: object) -> object:
        """Reject ``True``/``False`` instead of coercing them to 1/0."""
        if isinstance(value, bool):
            raise ValueError("max_rows must be an integer")
        return value


class ExportError(BaseModel):
    """Safe client-facing error payload with a stable machine-readable code."""

    detail: str
    code: str
    request_id: str | None = None


# --- Helpers -----------------------------------------------------------------


def _error_response(detail: str, code: str, status_code: int) -> JSONResponse:
    """Return a unified error body without echoing exception text."""
    return JSONResponse(
        status_code=status_code,
        content=ExportError(detail=detail, code=code).model_dump(),
    )


def _one_line(value: object) -> str:
    """Flatten newlines so a metadata value stays on one CSV/HTML line."""
    return str(value).replace("\r", " ").replace("\n", " ")


def _cell(value: object) -> str:
    """Render one data value as bounded text, with missing values blank."""
    if value is None:
        return ""
    try:
        if value != value:  # NaN and other self-unequal missing sentinels
            return ""
    except (TypeError, ValueError):
        pass
    return _one_line(value)[:MAX_CELL_LENGTH]


def _filters_text(filters: dict) -> str:
    """Serialize active filters deterministically with escaped special chars."""
    return json.dumps(filters, sort_keys=True, ensure_ascii=True)


def _metric_definitions_summary() -> str:
    """One concise sentence per documented metric, from the shared dictionary."""
    return "; ".join(
        f"{name} [{definition.unit}]: {definition.formula.split('.')[0]}"
        for name, definition in METRIC_DEFINITIONS.items()
    )


def allowed_export_columns() -> tuple[str, ...]:
    """Approved row-level columns, in ``repository.ANALYTICAL_COLUMNS`` order."""
    return data_protection.export_columns(repository.ANALYTICAL_COLUMNS)


def _metadata_pairs(request: ExportRequest, provenance: dict) -> list[tuple[str, str]]:
    """Ordered metadata shared verbatim by the CSV header and HTML report."""
    return [
        ("generated_at", str(provenance["generated_at"])),
        ("dataset_version", str(provenance["dataset_version"])),
        ("source", str(provenance["source"])),
        ("app_version", str(provenance["app_version"])),
        ("period", str(provenance["period"] or "")),
        ("filters", _filters_text(provenance["filters"])),
        ("metric_definitions", _metric_definitions_summary()),
        ("row_level_columns", ", ".join(allowed_export_columns())),
        ("row_limit", str(request.max_rows)),
    ]


def _load_filtered_rows(request: ExportRequest):
    """Return at most ``max_rows`` filtered rows, or None on a read failure.

    Sensitive raw columns are still read here: aggregate KPIs and chart tables
    are derived from them. They are removed only when a row-level table is
    rendered (see ``_projected``).
    """
    try:
        rows = repository.fetch_filtered_bookings(
            request.filters, columns=repository.ANALYTICAL_COLUMNS
        )
        rows = apply_filters(rows, request.filters)
        return rows.head(request.max_rows)
    except Exception:
        # Full details stay in the server log; the client only gets a fixed
        # message through _error_response.
        logger.exception("Export data read failed")
        return None


def _projected(rows: pd.DataFrame) -> pd.DataFrame:
    """Project approved columns and apply policy redaction to every row.

    ``redact_record`` keeps the approved values unchanged and rounds any
    sensitive-but-exportable value the policy may approve in the future, so a
    policy change cannot silently expose raw figures.
    """
    columns = list(allowed_export_columns())
    selected = rows.loc[:, columns]
    records = [data_protection.redact_record(row) for row in selected.to_dict(orient="records")]
    return pd.DataFrame.from_records(records, columns=columns)


def _render_csv(rows, metadata_pairs: list[tuple[str, str]]) -> str:
    """Render metadata comment rows, a header row and at most ``max_rows`` rows.

    Every metadata line has ``#`` as its first CSV cell, so consumers can skip
    rows whose first cell is ``#`` before reading the real table header.
    """
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    for key, value in metadata_pairs:
        writer.writerow(["#", f"{key}: {_one_line(value)}"])
    selected = _projected(rows)
    writer.writerow(list(selected.columns))
    for row in selected.itertuples(index=False, name=None):
        writer.writerow([_cell(value) for value in row])
    return buffer.getvalue()


def _format_kpi(value: object) -> str:
    """Format one KPI for display, never inventing a missing figure."""
    if value is None:
        return "not available"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    try:
        number = float(cast(SupportsFloat | str, value))
    except (TypeError, ValueError):
        return "not available"
    if number != number:
        return "not available"
    return f"{number:.2f}"


def _data_table(columns, row_values) -> list[str]:
    """Build a small escaped HTML table from column names and row tuples."""
    parts = ["<table><thead><tr>"]
    parts.extend(f"<th>{html.escape(str(column), quote=True)}</th>" for column in columns)
    parts.append("</tr></thead><tbody>")
    for row in row_values:
        parts.append("<tr>")
        parts.extend(f"<td>{html.escape(_cell(value), quote=True)}</td>" for value in row)
        parts.append("</tr>")
    parts.append("</tbody></table>")
    return parts


def _render_html(rows, metadata_pairs: list[tuple[str, str]], *, include_charts: bool) -> str:
    """Render a standalone, JS-free report with all values HTML-escaped."""
    kpis = metrics.kpi_summary(rows)
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Booking analytics export</title>",
        "<style>body{font-family:system-ui,sans-serif;margin:2rem;color:#222}"
        "table{border-collapse:collapse;margin-bottom:1.5rem}"
        "th,td{border:1px solid #ccc;padding:.35rem .6rem;text-align:left}"
        "th{background:#f2f2f2}</style>",
        "</head>",
        "<body>",
        "<h1>Booking analytics report</h1>",
        "<h2>Provenance</h2>",
        "<dl>",
    ]
    for key, value in metadata_pairs:
        parts.append(
            f"<dt>{html.escape(key, quote=True)}</dt><dd>{html.escape(value, quote=True)}</dd>"
        )
    parts.append("</dl>")

    parts.append("<h2>KPI summary</h2>")
    parts.extend(
        _data_table(
            ("Metric", "Value"),
            ((label, _format_kpi(kpis.get(key))) for key, label in _KPI_LABELS.items()),
        )
    )

    selected = _projected(rows)
    parts.append(f"<h2>Filtered bookings ({len(selected)} rows)</h2>")
    if selected.empty:
        parts.append("<p>No rows matched the active filters.</p>")
    else:
        parts.extend(_data_table(selected.columns, selected.itertuples(index=False, name=None)))

    parts.append("<h2>Metric definitions</h2>")
    parts.extend(
        _data_table(
            ("Metric", "Unit", "Formula", "Null handling", "Cancelled bookings"),
            (
                (
                    definition.name,
                    definition.unit,
                    definition.formula,
                    definition.null_handling,
                    definition.canceled_booking_handling,
                )
                for definition in METRIC_DEFINITIONS.values()
            ),
        )
    )

    if include_charts:
        parts.append("<h2>Chart data tables</h2>")
        for title, frame in (
            ("Revenue by period", metrics.revenue_by_period(rows)),
            ("Bookings by month", metrics.monthly_bookings(rows)),
        ):
            parts.append(f"<h3>{html.escape(title, quote=True)}</h3>")
            parts.extend(_data_table(frame.columns, frame.itertuples(index=False, name=None)))

    parts.extend(("</body>", "</html>", ""))
    return "\n".join(parts)


def _filename(fmt: str, generated_at: datetime) -> str:
    """Build a safe, deterministic attachment name with no user input."""
    stamp = generated_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"hotel-export-{stamp}.{fmt}"


# --- Route -------------------------------------------------------------------


@router.post(
    "/export",
    responses={
        400: {"model": ExportError},
        413: {"model": ExportError},
        422: {"model": ExportError},
        500: {"model": ExportError},
    },
)
async def export_report(request: ExportRequest) -> Response:
    """Export filtered rows as CSV or a self-contained HTML KPI report.

    Filters, metric definitions, dataset provenance and generation time are
    embedded in both formats. Row count and rendered byte size are capped; any
    internal failure returns a fixed message with a stable error code.
    """
    if request.format not in SUPPORTED_FORMATS:
        return _error_response(MSG_UNSUPPORTED_FORMAT, "unsupported_format", 400)

    provenance = build_provenance(
        filters=request.filters,
        metric_names=tuple(METRIC_DEFINITIONS),
        dimensions=("date", "hotel", "country"),
        period=period_label(request.filters),
    ).model_dump(mode="json")
    generated_at = datetime.fromisoformat(str(provenance["generated_at"]))
    metadata_pairs = _metadata_pairs(request, provenance)

    rows = _load_filtered_rows(request)
    if rows is None:
        return _error_response(MSG_EXPORT_FAILED, "internal_error", 500)

    try:
        if request.format == "csv":
            content = _render_csv(rows, metadata_pairs)
            media_type = "text/csv; charset=utf-8"
        else:
            content = _render_html(rows, metadata_pairs, include_charts=request.include_charts)
            media_type = "text/html; charset=utf-8"
    except Exception:
        logger.exception("Export rendering failed")
        return _error_response(MSG_EXPORT_FAILED, "internal_error", 500)

    payload = content.encode("utf-8")
    if len(payload) > MAX_EXPORT_BYTES:
        return _error_response(MSG_PAYLOAD_TOO_LARGE, "payload_too_large", 413)

    return Response(
        content=payload,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{_filename(request.format, generated_at)}"'
            )
        },
    )
