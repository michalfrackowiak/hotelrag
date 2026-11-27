"""Self-contained router for inspecting the filtered rows behind a citation.

This module never edits ``main.py``. To activate it, the parent application
registers one router (see ``docs/CHAT_SOURCES.md``)::

    from chat_sources import router as chat_sources_router
    app.include_router(chat_sources_router, prefix=settings.api_prefix)

The endpoint accepts the provenance carried by an ``/ask`` citation and returns
one *bounded* page of the rows that match those filters, the total matching row
count, and the shared metric names. Only row-level columns approved by the
data-protection policy (intersected with ``repository.ANALYTICAL_COLUMNS``) are
projected, so sensitive fields such as ``adr``/``revenue``, internal columns
(surrogate ids, day-of-month) and any guest identifiers are never exposed.
Filters are validated by ``AnalyticsFilters`` and applied through bound SQL
parameters; no raw SQL is accepted from a client.
Client-facing errors are fixed strings, never exception text.
"""

import logging
import math
from collections.abc import Callable, Sequence
from decimal import Decimal

import data_protection
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

import metric_definitions
import repository
from schemas import AnalyticsFilters, ErrorResponse

logger = logging.getLogger(__name__)

router = APIRouter()

# The frontend asks for a deliberately small page; the upper bound mirrors the
# repository's own pagination cap so a client can never widen a read beyond it.
_DEFAULT_PAGE_SIZE = 25
_MAX_PAGE_SIZE = repository._MAX_SAMPLE_LIMIT
_MAX_OFFSET = repository._MAX_SAMPLE_OFFSET
_METRIC_NAMES: tuple[str, ...] = tuple(sorted(metric_definitions.METRIC_DEFINITIONS))


def allowed_source_columns() -> tuple[str, ...]:
    """Approved row-level columns, in ``repository.ANALYTICAL_COLUMNS`` order."""
    return data_protection.export_columns(repository.ANALYTICAL_COLUMNS)


class SourceInspectRequest(BaseModel):
    """Provenance from one citation plus a bounded page request.

    ``filters`` reuses the shared ``AnalyticsFilters`` contract, so a citation's
    filter object is validated exactly like a dashboard request. ``period`` and
    ``dimension`` are provenance labels only: they are echoed in the response
    and are never parsed into SQL predicates (the filters already encode the
    period). ``metric`` is the cited metric name, also echoed for context.
    """

    filters: AnalyticsFilters | None = None
    period: str | None = Field(default=None, max_length=120)
    dimension: str | None = Field(default=None, max_length=64)
    metric: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=_DEFAULT_PAGE_SIZE, ge=1, le=_MAX_PAGE_SIZE)
    offset: int = Field(default=0, ge=0, le=_MAX_OFFSET)

    @field_validator("period", "dimension", "metric", mode="before")
    @classmethod
    def _blank_labels_to_none(cls, value: object) -> object:
        """Treat blank provenance labels as absent instead of empty strings."""
        if isinstance(value, str):
            return value.strip() or None
        return value


class SourceInspectResponse(BaseModel):
    """Bounded row sample with the count and metadata needed to display it."""

    filters: dict = Field(default_factory=dict)
    period: str | None = None
    dimension: str | None = None
    metric: str | None = None
    metric_names: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    count: int = 0
    limit: int = 0
    offset: int = 0
    rows: list[dict] = Field(default_factory=list)


def _json_value(value: object) -> object:
    """Convert one table cell to a JSON-safe scalar, missing values to None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value
    if isinstance(value, Decimal):
        number = float(value)
        return number if math.isfinite(number) else None
    text = str(value)
    if text in {"NaT", "NaN", "nan", "<NA>", "None"}:
        return None
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _json_value(item())
        except (TypeError, ValueError, OverflowError):
            pass
    return text


def _safe_rows(frame) -> list[dict]:
    """Convert a DataFrame page to JSON-safe record dicts with string keys."""
    records = frame.to_dict(orient="records")
    return [
        {str(key): _json_value(value) for key, value in row.items()}
        for row in records
        if isinstance(row, dict)
    ]


def _safe_export_rows(rows: list[dict], columns: Sequence[str]) -> list[dict]:
    """Keep only approved keys and apply policy redaction to every value."""
    allowed = set(columns)
    return [
        {key: value for key, value in data_protection.redact_record(row).items() if key in allowed}
        for row in rows
    ]


def build_source_payload(
    request: SourceInspectRequest,
    sample_fn: Callable[..., object] | None = None,
    count_fn: Callable[..., int] | None = None,
    columns: Sequence[str] | None = None,
) -> dict:
    """Run the two bounded reads and compose the inspection payload.

    The repository helpers are injectable so tests can exercise filter
    propagation, bounds and count consistency without a database. The default
    column allowlist is derived from the data-protection policy on every call;
    any extra columns an injected sample returns are dropped and redacted
    before they reach the response. Exception handling belongs to the route,
    which returns fixed client-facing messages.
    """
    sample = repository.fetch_sample_rows if sample_fn is None else sample_fn
    count = repository.count_filtered_rows if count_fn is None else count_fn
    if columns is None:
        exposed = list(allowed_source_columns())
    else:
        # Caller-supplied/injected columns can never widen the policy allowlist.
        allowed = set(allowed_source_columns())
        exposed = [column for column in columns if column in allowed]

    frame = sample(
        request.filters,
        limit=request.limit,
        offset=request.offset,
        columns=exposed,
    )
    total = int(count(request.filters))
    return {
        "filters": (request.filters.model_dump(exclude_none=True) if request.filters else {}),
        "period": request.period,
        "dimension": request.dimension,
        "metric": request.metric,
        "metric_names": list(_METRIC_NAMES),
        "columns": exposed,
        "count": max(total, 0),
        "limit": request.limit,
        "offset": request.offset,
        "rows": _safe_export_rows(_safe_rows(frame), exposed),
    }


@router.post(
    "/chat-sources",
    response_model=SourceInspectResponse,
    responses={
        400: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
        500: {"model": ErrorResponse},
    },
)
async def inspect_citation_source(request: SourceInspectRequest) -> dict:
    """Return one bounded page of the filtered table behind a citation."""
    try:
        return build_source_payload(request)
    except ValueError:
        # Pydantic already bounds page arguments; this can only be a rejected
        # pagination value. Keep the message fixed so no internals are echoed.
        raise HTTPException(
            status_code=400, detail="Invalid source inspection parameters"
        ) from None
    except Exception:
        # Log the full failure server-side only; the client sees a safe message.
        logger.exception("Source inspection failed")
        raise HTTPException(status_code=503, detail="Source inspection unavailable") from None
