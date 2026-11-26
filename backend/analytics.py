import json
import logging
from datetime import UTC, datetime

import cache
import pandas as pd
import plotly.express as px
from fastapi import APIRouter, Header, HTTPException

import metrics
import repository
from config import settings
from filters import apply_filters
from provenance import build_provenance, period_label
from schemas import (
    AnalyticsFilters,
    AnalyticsRequest,
    AnalyticsResponse,
    ErrorResponse,
)

router = APIRouter()
logger = logging.getLogger(__name__)

# The cache is configured once from validated settings at import time. Cache
# keys include the API prefix and dataset version, so a config change needs a
# process restart (the cache itself is process-local anyway).
cache.configure(
    ttl_seconds=settings.analytics_cache_ttl_seconds,
    max_entries=settings.analytics_cache_max_entries,
)


def _utcnow() -> datetime:
    """Return aware UTC time; kept separate so provenance tests control clocks."""
    return datetime.now(UTC)


def _refresh_generated_at(response: dict[str, object]) -> dict[str, object]:
    """Return a copy of a cached response with a fresh provenance timestamp.

    Cached chart JSON is otherwise served unchanged (data traces, filters and
    metric names stay identical). Re-stamping ``layout.meta.generated_at`` on
    each hit keeps the "generated for this response" contract of provenance
    without rebuilding charts from the database. Unparseable or unstamped
    payloads are passed through untouched.
    """
    stamp = _utcnow().isoformat()
    refreshed: dict[str, object] = {}
    for name, payload in response.items():
        if name == "kpi_summary" or not isinstance(payload, str):
            refreshed[name] = payload
            continue
        try:
            chart = json.loads(payload)
        except (TypeError, ValueError):
            refreshed[name] = payload
            continue
        layout = chart.get("layout") if isinstance(chart, dict) else None
        meta = layout.get("meta") if isinstance(layout, dict) else None
        if isinstance(meta, dict) and "generated_at" in meta:
            meta["generated_at"] = stamp
            refreshed[name] = json.dumps(chart, separators=(",", ":"))
        else:
            refreshed[name] = payload
    return refreshed


def _attach_provenance(
    fig: object,
    filters: AnalyticsFilters | None,
    period: str | None,
    metric_names: list[str],
    dimensions: list[str],
) -> object:
    """Add provenance to a figure's layout without changing its data traces.

    Every chart returned by :func:`build_charts` calls this helper, so each view
    exposes the same active filter set in ``layout.meta.filters``. ``kpi_summary``
    is built from the same filtered rows and is labelled with the active filters
    by the frontend; no chart data keys are changed here.
    """
    meta = build_provenance(
        filters=filters,
        metric_names=metric_names,
        dimensions=dimensions,
        period=period,
    ).model_dump(mode="json")
    fig.update_layout(meta=meta)  # type: ignore[attr-defined]
    return fig


def _decode_plotly_arrays(value):
    """Recursively replace Plotly 6 binary array objects with Python lists."""
    if isinstance(value, dict):
        if "bdata" in value and "dtype" in value:
            try:
                import base64
                import struct

                raw = base64.b64decode(value["bdata"])
                code = str(value["dtype"]).lower()
                width = code[1:] if len(code) > 1 else "8"
                formats = {
                    "f4": "f",
                    "f8": "d",
                    "i1": "b",
                    "i2": "h",
                    "i4": "i",
                    "i8": "q",
                    "u1": "B",
                    "u2": "H",
                    "u4": "I",
                    "u8": "Q",
                }
                fmt = formats.get(("f" if code.startswith("f") else code[0]) + width)
                if fmt:
                    size = struct.calcsize(fmt)
                    return [
                        item[0] for item in struct.iter_unpack(fmt, raw[: len(raw) // size * size])
                    ]
            except (TypeError, ValueError):  # pragma: no cover - defensive
                pass
            return value
        return {key: _decode_plotly_arrays(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_plotly_arrays(item) for item in value]
    return value


def _fig_json(fig: object) -> str:
    """Serialize a figure with plain JSON arrays instead of Plotly binary blobs."""
    payload = _decode_plotly_arrays(json.loads(fig.to_json()))  # type: ignore[attr-defined]
    return json.dumps(payload, separators=(",", ":"))


def build_charts(df: pd.DataFrame, filters: AnalyticsFilters | None = None) -> dict[str, str]:
    """Build the seven chart JSON strings from already-filtered bookings.

    All seven figures carry the active filters through ``_attach_provenance``;
    the payload keys and traces remain unchanged for existing clients.
    """
    bookings = metrics.prepare_bookings(df)
    period = period_label(filters)

    # Revenue Trends Chart
    revenue_df = metrics.revenue_by_period(bookings)
    fig1 = px.line(
        revenue_df,
        x="date",
        y="total_revenue",
        markers=True,
        title="Revenue Trends Over Time",
        labels={"date": "Date", "total_revenue": "Total Revenue (€)"},
    )
    _attach_provenance(fig1, filters, period, ["total_revenue"], ["date"])

    # Cancellation Rate Chart
    cancel_df = metrics.cancellation_rate_by_period(bookings)
    fig2 = px.line(
        cancel_df,
        x="date",
        y="cancellation_rate",
        markers=True,
        title="Cancellation Rate Over Time",
        labels={"date": "Date", "cancellation_rate": "Cancellation Rate (%)"},
    )
    _attach_provenance(fig2, filters, period, ["cancellation_rate"], ["date"])

    # Geographical Distribution Chart
    geo_df = metrics.bookings_by_country(bookings)
    fig3 = px.bar(
        geo_df,
        x="bookings",
        y="country",
        orientation="h",
        title="Top 10 Countries by Booking Count",
        labels={"bookings": "Number of Bookings", "country": "Country Code"},
    )
    _attach_provenance(fig3, filters, period, ["bookings"], ["country"])

    # Lead Time Chart
    lead_df = metrics.lead_time_by_period(bookings)
    fig4 = px.line(
        lead_df,
        x="date",
        y="avg_lead_time",
        markers=True,
        title="Average Booking Lead Time Over Time",
        labels={"date": "Date", "avg_lead_time": "Average Lead Time (Days)"},
    )
    _attach_provenance(fig4, filters, period, ["avg_lead_time"], ["date"])

    # ADR Distribution Chart
    fig5 = px.box(
        bookings,
        x="hotel",
        y="adr",
        title="ADR Distribution by Hotel Type",
        labels={"hotel": "Hotel Type", "adr": "Average Daily Rate (€)"},
        color="hotel",
    )
    _attach_provenance(fig5, filters, period, ["adr"], ["hotel"])

    # Stay Duration Chart
    stay_df = metrics.stay_by_hotel(bookings)
    fig6 = px.bar(
        stay_df,
        x="hotel",
        y=["stays_in_week_nights", "stays_in_weekend_nights"],
        title="Average Stay Duration by Hotel Type",
        labels={"value": "Average Nights", "hotel": "Hotel Type"},
        barmode="stack",
    )
    _attach_provenance(
        fig6,
        filters,
        period,
        ["stays_in_week_nights", "stays_in_weekend_nights"],
        ["hotel"],
    )

    # Monthly Booking Trends Chart
    monthly_bookings = metrics.monthly_bookings(bookings)
    fig7 = px.bar(
        monthly_bookings,
        x="month",
        y="bookings",
        title="Monthly Booking Trends",
        labels={"month": "Month", "bookings": "Number of Bookings"},
    )
    _attach_provenance(fig7, filters, period, ["bookings"], ["month"])

    return {
        "revenue_trend": _fig_json(fig1),
        "cancellation_rate": _fig_json(fig2),
        "geographical_dist": _fig_json(fig3),
        "lead_time_dist": _fig_json(fig4),
        "adr_distribution": _fig_json(fig5),
        "stay_duration": _fig_json(fig6),
        "monthly_trends": _fig_json(fig7),
    }


@router.post(
    "/analytics",
    response_model=AnalyticsResponse,
    responses={404: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
)
async def generate_analytics(
    request: AnalyticsRequest | None = None,
    user_id: str | None = Header(default=None, alias="X-User-ID", max_length=128),
) -> dict[str, object]:
    """Generate the seven charts and a KPI summary, optionally filtered.

    A body-less POST keeps working: ``request`` is ``None`` and no filters apply.
    The seven chart keys and their Plotly payloads are unchanged; ``kpi_summary``
    is an additional top-level field built from the same filtered rows.

    The final response (not the rows behind it) is cached under a key made from
    the API prefix, dataset version, every filter field and the provisional
    ``X-User-ID`` scope. A hit skips the repository read; 404s and errors are
    never stored. See docs/CACHING.md for invalidation and isolation caveats.
    """
    active_filters = request.filters if request else None
    enabled = settings.analytics_cache_enabled
    key, scope = cache.build_key(
        active_filters,
        api_version=settings.api_prefix,
        dataset_version=settings.dataset_version,
        scope=user_id,
    )
    if enabled:
        cached = cache.get(key)
        if cached is not cache.MISS:
            logger.debug("analytics cache hit", extra={"scope": scope})
            return _refresh_generated_at(cached)

    def _discard_stale() -> None:
        """A failed or empty fresh read makes any previous entry stale."""
        if enabled:
            cache.delete(key)

    try:
        df = repository.fetch_filtered_bookings(active_filters)
        # The repository already applies the same predicates in SQL; re-applying
        # the pure filter contract in memory guarantees identical numbers even if
        # a storage layer returns extra rows (for example, a patched read in tests).
        df = apply_filters(df, active_filters)
    except Exception:
        _discard_stale()
        raise
    if df.empty:
        _discard_stale()
        raise HTTPException(status_code=404, detail="No data found")
    try:
        result: dict[str, object] = {
            name: payload for name, payload in build_charts(df, active_filters).items()
        }
        result["kpi_summary"] = metrics.kpi_summary(df)
    except Exception:
        _discard_stale()
        raise
    if enabled:
        cache.set(key, result, scope)
    return result
