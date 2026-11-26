"""Pydantic models defining the public API contract."""

import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

# Shared title bound so API validation and the session store agree.
SESSION_TITLE_MAX_LENGTH = 80


def normalize_iso_date(value: object, field: str) -> str | None:
    """Return a canonical ``YYYY-MM-DD`` string for an optional ISO date.

    Blank values mean "no filter". A year-month value (``YYYY-MM``) is anchored
    to the first of that month because bookings carry arrival year and month
    only; the day is never used for filtering. Invalid values raise a
    field-specific ``ValueError`` so API validation returns a clear message.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO date string (YYYY-MM-DD)")
    text = value.strip()
    if not text:
        return None
    if not _ISO_DATE_RE.fullmatch(text):
        raise ValueError(f"{field} must be an ISO date string (YYYY-MM-DD)")
    candidate = text if len(text) == 10 else f"{text}-01"
    try:
        return date.fromisoformat(candidate).isoformat()
    except ValueError:
        raise ValueError(f"{field} must be a valid ISO date (YYYY-MM-DD)") from None


def normalize_dataset_version(value: object) -> str | None:
    """Return a trimmed version identifier, or None when the filter is blank."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("dataset_version must be a version string")
    text = value.strip()
    if not text:
        return None
    if len(text) > 64 or not _VERSION_RE.fullmatch(text):
        raise ValueError(
            "dataset_version must be a non-empty identifier of at most 64 "
            "characters (letters, digits, '.', '_', ':' or '-')"
        )
    return text


def arrival_month_key(value: str) -> int:
    """Map a canonical ISO date to a monotonic year/month comparison key.

    Day and timezone are deliberately ignored: the booking table stores arrival
    year and month, so a date range is evaluated on ``year * 12 + month - 1``.
    The key is shared by the in-memory and SQL filter paths.
    """
    parsed = date.fromisoformat(value)
    return parsed.year * 12 + parsed.month - 1


class AskRequest(BaseModel):
    """A natural-language question submitted to the RAG endpoint."""

    question: str = Field(min_length=1, max_length=1000)
    session_id: str | None = Field(default=None, max_length=128)

    @field_validator("question", mode="before")
    @classmethod
    def strip_question(cls, value: object) -> object:
        """Trim surrounding whitespace before length validation is applied."""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("session_id", mode="before")
    @classmethod
    def strip_session_id(cls, value: object) -> object:
        """Trim the session id and reject blank strings; omit means generate one."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("session_id must not be empty")
            return stripped
        return value


class Citation(BaseModel):
    """One retrieved insight that grounds a numeric answer.

    Every value comes from the metadata of an indexed insight document; no
    citation is synthesized when retrieval returns nothing.
    """

    metric: str
    source: str
    dataset_version: str
    period: str | None = None
    filters: dict = Field(default_factory=dict)
    supporting_values: list[dict] = Field(default_factory=list)
    text: str
    score: float | None = None


AskStatus = Literal["answered", "refused", "clarification"]


class AskResponse(BaseModel):
    """Answer, the session it belongs to, and the evidence behind the answer.

    ``status`` tells the client whether the answer was generated from retrieved
    evidence (``answered``), replaced by a safe refusal (``refused``), or
    replaced by a request for a metric and/or period (``clarification``).
    """

    answer: str
    session_id: str
    citations: list[Citation] = Field(default_factory=list)
    status: AskStatus = "answered"


class DeleteSessionResponse(BaseModel):
    """Outcome of explicitly deleting one chat session."""

    deleted: bool


class CleanupSessionsResponse(BaseModel):
    """Number of expired chat sessions removed by an explicit cleanup."""

    removed: int


class SessionMetaResponse(BaseModel):
    """One conversation's display metadata; messages are returned by ``/ask`` only."""

    id: str
    title: str
    owner: str
    created_at: datetime
    updated_at: datetime
    message_count: int


class SessionListResponse(BaseModel):
    """Conversations visible to the caller (only their own, newest first)."""

    sessions: list[SessionMetaResponse] = Field(default_factory=list)


class SessionRenameRequest(BaseModel):
    """Body for ``PATCH /conversations/{id}``: a trimmed, bounded title."""

    title: str = Field(min_length=1, max_length=SESSION_TITLE_MAX_LENGTH)

    @field_validator("title", mode="before")
    @classmethod
    def strip_title(cls, value: object) -> object:
        """Trim the title and reject whitespace-only values."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("title must not be empty")
            return stripped
        return value


class SessionActionResponse(BaseModel):
    """Outcome of a conversation mutation: one deletion or a bulk removal."""

    deleted: bool = False
    removed: int = 0


class AnalyticsFilters(BaseModel):
    """Optional row filters shared by the analytics and RAG read paths.

    ``hotel``, ``country``, ``market_segment`` and ``dataset_version`` are
    case-sensitive exact matches; ``arrival_date_year`` and ``is_canceled`` are
    equality checks. ``month_from`` / ``month_to`` form an inclusive 1..12
    calendar-month range, while ``arrival_date_from`` / ``arrival_date_to`` form
    an inclusive ISO date range mapped to the arrival year/month available in
    the data (the day is ignored). Null or blank values in a filtered column are
    excluded whenever that column's filter is active. Every field is optional so
    a body-less ``POST /analytics`` still produces unfiltered charts, and saved
    views keep working with the same contract.
    """

    hotel: str | None = None
    country: str | None = None
    market_segment: str | None = None
    arrival_date_year: int | None = None
    is_canceled: int | None = Field(default=None, ge=0, le=1)
    month_from: int | None = Field(default=None, ge=1, le=12)
    month_to: int | None = Field(default=None, ge=1, le=12)
    arrival_date_from: str | None = None
    arrival_date_to: str | None = None
    dataset_version: str | None = None

    @field_validator("market_segment", mode="before")
    @classmethod
    def strip_market_segment(cls, value: object) -> object:
        """Treat a blank segment as no filter, like an omitted field."""
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("arrival_date_from", mode="before")
    @classmethod
    def validate_arrival_date_from(cls, value: object) -> object:
        """Normalize the start of the arrival-date range."""
        return normalize_iso_date(value, "arrival_date_from")

    @field_validator("arrival_date_to", mode="before")
    @classmethod
    def validate_arrival_date_to(cls, value: object) -> object:
        """Normalize the end of the arrival-date range."""
        return normalize_iso_date(value, "arrival_date_to")

    @field_validator("dataset_version", mode="before")
    @classmethod
    def validate_dataset_version(cls, value: object) -> object:
        """Validate the dataset-version filter value."""
        return normalize_dataset_version(value)

    @model_validator(mode="after")
    def validate_ranges(self) -> "AnalyticsFilters":
        """Reject inverted ranges with a clear, field-specific error."""
        if (
            self.month_from is not None
            and self.month_to is not None
            and self.month_from > self.month_to
        ):
            raise ValueError("month_from must not be greater than month_to")
        if (
            self.arrival_date_from is not None
            and self.arrival_date_to is not None
            and arrival_month_key(self.arrival_date_from)
            > arrival_month_key(self.arrival_date_to)
        ):
            raise ValueError("arrival_date_from must not be after arrival_date_to")
        return self


class AnalyticsRequest(BaseModel):
    """Optional analytics request body.

    ``filters`` defaults to ``None`` so a body-less ``POST /analytics`` keeps
    working and produces unfiltered charts.
    """

    filters: AnalyticsFilters | None = None


class SavedViewCreate(BaseModel):
    """Body for ``POST /views``: a name plus the saved dashboard configuration.

    ``filters`` reuses the shared analytics contract, so a view reproduces the
    same slice as an ``/analytics`` request. An omitted chart means "All Charts".
    """

    name: str = Field(min_length=1, max_length=100)
    filters: AnalyticsFilters = Field(default_factory=AnalyticsFilters)
    selected_chart: str | None = Field(default=None, max_length=64)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        """Trim the name and reject whitespace-only values."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("name must not be empty")
            return stripped
        return value

    @field_validator("selected_chart", mode="before")
    @classmethod
    def strip_selected_chart(cls, value: object) -> object:
        """Treat a blank chart selection as no selection."""
        if isinstance(value, str):
            return value.strip() or None
        return value


class SavedViewUpdate(BaseModel):
    """Partial body for ``PUT /views/{view_id}``; at least one field is required.

    An explicit ``selected_chart: null`` clears the chart selection and an
    explicit ``filters: null`` clears all filters; omitted fields are left
    untouched. ``name`` cannot be cleared because every view needs a display
    name, so an explicit null name is rejected as a validation error.
    """

    name: str | None = Field(default=None, min_length=1, max_length=100)
    filters: AnalyticsFilters | None = None
    selected_chart: str | None = Field(default=None, max_length=64)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        """Trim the name and reject whitespace-only values."""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("name must not be empty")
            return stripped
        return value

    @field_validator("selected_chart", mode="before")
    @classmethod
    def strip_selected_chart(cls, value: object) -> object:
        """Allow an explicit null/blank value to clear the chart selection."""
        if isinstance(value, str):
            return value.strip() or None
        return value

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> "SavedViewUpdate":
        """Reject an empty update instead of silently bumping the timestamp."""
        if not self.model_fields_set:
            raise ValueError("provide at least one field to update")
        return self

    @model_validator(mode="after")
    def reject_null_name(self) -> "SavedViewUpdate":
        """Keep names non-null: a saved view always needs a display name."""
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null; provide a non-empty name")
        return self


class SavedViewResponse(BaseModel):
    """One saved view with ownership, provenance of its creation and sharing."""

    id: str
    name: str
    owner: str
    filters: AnalyticsFilters
    selected_chart: str | None = None
    shared: bool = False
    created_at: datetime
    updated_at: datetime


class SavedViewListResponse(BaseModel):
    """Views visible to the caller: their own plus every shared view."""

    views: list[SavedViewResponse] = Field(default_factory=list)


class ShareResponse(BaseModel):
    """Result of changing a view's sharing flag."""

    id: str
    shared: bool


class DeleteViewResponse(BaseModel):
    """Confirmation returned after deleting one owned saved view."""

    deleted: bool


class KpiSummary(BaseModel):
    """Headline booking KPIs shown above the analytics charts.

    ``revpar`` and ``occupancy`` are null when the dataset has no available-room
    data; missing averages are null too, so no figure is ever invented.
    """

    total_revenue: float
    adr: float | None = None
    revpar: float | None = None
    occupancy: float | None = None
    bookings: int
    cancellation_rate: float
    avg_lead_time: float | None = None
    avg_stay: float | None = None


class AnalyticsResponse(BaseModel):
    """Plotly JSON strings for the seven analytics charts plus a KPI summary."""

    revenue_trend: str
    cancellation_rate: str
    geographical_dist: str
    lead_time_dist: str
    adr_distribution: str
    stay_duration: str
    monthly_trends: str
    kpi_summary: KpiSummary


ComparisonKind = Literal[
    "period_over_period", "year_over_year", "hotel", "country", "segment"
]


class ComparisonRequest(BaseModel):
    """Request body for ``POST /compare``.

    The five comparison kinds share one body: period/year fields are only
    required for the two time-based kinds, and absent values are never filled
    in with invented data. ``filters`` reuses the shared analytics contract.
    """

    metric: str
    kind: ComparisonKind
    year: int | None = Field(default=None, ge=0)
    month: int | None = Field(default=None, ge=1, le=12)
    baseline_year: int | None = Field(default=None, ge=0)
    baseline_month: int | None = Field(default=None, ge=1, le=12)
    filters: AnalyticsFilters | None = None

    @field_validator("metric", mode="before")
    @classmethod
    def validate_metric(cls, value: object) -> object:
        """Accept only metrics implemented by the shared comparison layer."""
        from comparisons import SUPPORTED_METRICS

        normalized = value.strip() if isinstance(value, str) else value
        if normalized not in SUPPORTED_METRICS:
            raise ValueError(
                f"metric must be one of: {', '.join(SUPPORTED_METRICS)}"
            )
        return normalized

    @model_validator(mode="after")
    def require_period_fields(self) -> "ComparisonRequest":
        """Make the time-based kinds fail validation when a year/month is missing."""
        if self.kind == "year_over_year" and (
            self.year is None or self.baseline_year is None
        ):
            raise ValueError("year and baseline_year are required for year_over_year")
        if self.kind == "period_over_period" and any(
            value is None
            for value in (self.year, self.month, self.baseline_year, self.baseline_month)
        ):
            raise ValueError(
                "year, month, baseline_year and baseline_month are required "
                "for period_over_period"
            )
        return self


class ComparisonResult(BaseModel):
    """One comparison with explicit changes and an availability flag.

    ``percent_change`` is null whenever the baseline is zero or missing.
    Dimension comparisons put one entry per group in ``rows``; when a dimension
    is unavailable, ``available`` is false and ``rows`` is empty instead of
    showing invented figures.
    """

    metric: str
    kind: str
    label: str
    current_value: float | None = None
    baseline_value: float | None = None
    absolute_change: float | None = None
    percent_change: float | None = None
    available: bool = True
    message: str | None = None
    overall_value: float | None = None
    rows: list[dict] = Field(default_factory=list)


class ComparisonResponse(BaseModel):
    """Envelope around a single comparison result."""

    result: ComparisonResult


class Provenance(BaseModel):
    """Reproducibility metadata attached to charts and RAG documents.

    ``generated_at`` is timezone-aware UTC; ``model_dump(mode="json")`` renders
    it as an ISO-8601 string so the model stays JSON-serializable.
    """

    dataset_version: str
    source: str
    filters: dict = Field(default_factory=dict)
    metric_names: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    period: str | None = None
    generated_at: datetime
    app_version: str


class GenerateDataResponse(BaseModel):
    """Confirmation returned after inserting a generated booking record."""

    message: str


class LivenessResponse(BaseModel):
    """Minimal response proving the process is running."""

    status: str


class HealthResponse(BaseModel):
    """Overall status and the observed state of key dependencies."""

    status: str
    dependencies: dict[str, str]


class ErrorResponse(BaseModel):
    """Safe client-facing error payload.

    Internal exception messages, stack traces, and connection details are never
    exposed to clients through this model.
    """

    detail: str
    code: str
    request_id: str | None = None
