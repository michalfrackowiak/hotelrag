import csv
import io
import json
import math
import os

import streamlit as st
import requests
import plotly.io as pio
from datetime import datetime
from uuid import uuid4

from api_client import api_error_message, get_api_endpoint, get_request_timeout
from i18n import language_note, t

# Configure page
st.set_page_config(page_title="Hotel Booking Assistant", page_icon="🏨", layout="wide")

# Initialize session state variables if not already set
if "chat_history" not in st.session_state:
    st.session_state["chat_history"] = []
if "session_id" not in st.session_state:
    st.session_state["session_id"] = uuid4().hex
if "charts" not in st.session_state:
    st.session_state["charts"] = {}
if "kpi_summary" not in st.session_state:
    st.session_state["kpi_summary"] = None
if "selected_chart" not in st.session_state:
    st.session_state["selected_chart"] = "All Charts"
# Presentation settings (chart type and sort) are stored per chart title so each
# view keeps its own choice when switching between single and "All Charts".
if "chart_presentation" not in st.session_state:
    st.session_state["chart_presentation"] = {}
if "compare_result" not in st.session_state:
    st.session_state["compare_result"] = None
if "saved_view_filters" not in st.session_state:
    st.session_state["saved_view_filters"] = {}
# A loaded view is applied before the chart widget is created on the next run:
# Streamlit forbids changing a widget's session_state key after instantiation.
if "pending_view_load" not in st.session_state:
    st.session_state["pending_view_load"] = None
# None means "not fetched yet"; the saved-views list is fetched once and then
# only on an explicit refresh (or after a saved-view mutation).
if "saved_views_list" not in st.session_state:
    st.session_state["saved_views_list"] = None
# The conversation list is fetched once and refreshed explicitly or after a
# mutation. The user id is the provisional X-User-ID ownership key; defaults to
# "anonymous", which is also the owner of sessions created by /ask.
if "conversations_list" not in st.session_state:
    st.session_state["conversations_list"] = None
if "conversations_user_id" not in st.session_state:
    st.session_state["conversations_user_id"] = os.getenv("FRONTEND_USER_ID", "anonymous")
# Prepared export bytes survive the rerun triggered by the download button.
if "export_result" not in st.session_state:
    st.session_state["export_result"] = None

API_ENDPOINT = get_api_endpoint()

# Requests timeout as a (connect, read) pair, matching backend config defaults.
REQUEST_TIMEOUT = get_request_timeout()


_CHART_OPTIONS = (
    "All Charts", "Revenue Trends", "Cancellation Rate",
    "Geographical Distribution", "Monthly Booking Trends",
    "Lead Time Trends", "ADR Distribution", "Stay Duration"
)
_COMPARE_METRICS = (
    "revenue", "cancellation_rate", "adr", "lead_time",
    "bookings", "avg_stay", "revpar", "occupancy",
)
_COMPARE_KINDS = ("year_over_year", "period_over_period", "hotel", "country", "segment")

# Global filter field names are the shared ``AnalyticsFilters`` contract; the
# widget keys are kept separate so saved views can restore them safely.
_FILTER_WIDGET_KEYS = {
    "hotel": "filter_hotel",
    "country": "filter_country",
    "market_segment": "filter_market_segment",
    "is_canceled": "filter_is_canceled",
    "arrival_date_year": "filter_arrival_year",
    "month_from": "filter_month_from",
    "month_to": "filter_month_to",
    "arrival_date_from": "filter_arrival_date_from",
    "arrival_date_to": "filter_arrival_date_to",
    "dataset_version": "filter_dataset_version",
}
_TEXT_FILTER_FIELDS = (
    "hotel", "country", "market_segment", "dataset_version",
    "arrival_date_from", "arrival_date_to",
)
_MONTH_OPTIONS = (None, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)
_CANCELED_OPTIONS = (None, 0, 1)

# ---- PRESENTATION CONTROLS ----
# The helpers in this section are pure (standard library only): they parse the
# Plotly figure JSON returned by /analytics, convert trace types, reorder x/y
# arrays, extract an accessible table and build a CSV download. They deliberately
# avoid `st` and `pio` so they can be unit-tested without a Streamlit runtime.
_CHART_TYPE_OPTIONS = ("Original", "Line", "Bar")
_SORT_OPTIONS = ("None", "X ascending", "X descending", "Y ascending", "Y descending")
_CONVERTIBLE_TRACE_TYPES = ("scatter", "bar")
# Properties that only belong to one of the two convertible trace kinds; they
# must be removed or plotly raises an "Invalid property" error on rehydration.
_SCATTER_ONLY_KEYS = ("mode", "connectgaps", "fill", "fillcolor")
_BAR_ONLY_KEYS = ("orientation", "width", "offset")
# Per-point arrays that stay aligned with x/y when values are reordered.
_POINT_ARRAY_FIELDS = ("x", "y", "text", "customdata", "hovertext")


def _figure_from_json(chart_json: object) -> dict | None:
    """Parse Plotly figure JSON into a dict; return None when unusable."""
    if not isinstance(chart_json, str) or not chart_json.strip():
        return None
    try:
        figure = json.loads(chart_json)
    except (TypeError, ValueError):
        return None
    return figure if isinstance(figure, dict) else None


def _figure_traces(figure: object) -> list:
    """Return the figure's data traces that are dicts, preserving trace order."""
    if not isinstance(figure, dict):
        return []
    data = figure.get("data")
    if not isinstance(data, list):
        return []
    return [trace for trace in data if isinstance(trace, dict)]


def _figure_meta(figure: object) -> dict:
    """Return a figure's ``layout.meta`` as a dict (or an empty dict)."""
    if not isinstance(figure, dict):
        return {}
    layout = figure.get("layout")
    if not isinstance(layout, dict):
        return {}
    meta = layout.get("meta")
    return meta if isinstance(meta, dict) else {}


def _string_list(value: object) -> list[str]:
    """Normalize provenance list fields into a list of display strings."""
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None]
    if isinstance(value, str) and value:
        return [value]
    return []


def _convert_trace_type(trace: object, chart_type: object) -> dict:
    """Return a copy of one trace converted to the requested chart type.

    Only x/y scatter and bar traces are convertible. Other trace kinds (for
    example the box traces of raw ADR values) are returned unchanged so their
    meaning is never distorted; an unknown ``chart_type`` is also a no-op.
    """
    if not isinstance(trace, dict):
        return {}
    converted = dict(trace)
    if trace.get("type") not in _CONVERTIBLE_TRACE_TYPES:
        return converted
    if chart_type == "Line":
        for key in _BAR_ONLY_KEYS:
            converted.pop(key, None)
        converted["type"] = "scatter"
        converted["mode"] = "lines+markers"
    elif chart_type == "Bar":
        for key in _SCATTER_ONLY_KEYS:
            converted.pop(key, None)
        converted["type"] = "bar"
    return converted


def _convert_traces(traces: object, chart_type: object) -> list[dict]:
    """Apply :func:`_convert_trace_type` to every trace of a figure."""
    if not isinstance(traces, list):
        return []
    return [_convert_trace_type(trace, chart_type) for trace in traces]


def _axis_sort_key(value: object) -> tuple:
    """Total-order key for axis values, keeping numbers before text."""
    if isinstance(value, bool):
        return (0, float(value), "")
    if isinstance(value, (int, float)):
        return (0, float(value), "")
    return (1, 0.0, str(value).casefold())


def _sorted_traces(traces: object, sort_option: object) -> list[dict]:
    """Reorder every trace's per-point arrays by the chosen x/y axis.

    Missing (``None``) values always stay last. Multi-trace figures use the
    first trace's axis values for the ordering and apply the same permutation
    to all traces so stacked series stay aligned.
    """
    if not isinstance(traces, list):
        return []
    copies = [dict(trace) for trace in traces if isinstance(trace, dict)]
    if sort_option not in ("X ascending", "X descending", "Y ascending", "Y descending"):
        return copies
    if not copies:
        return []
    axis = "x" if sort_option.startswith("X") else "y"
    reverse = sort_option.endswith("descending")
    reference = copies[0].get(axis)
    if not isinstance(reference, list) or not reference:
        return copies
    present = [index for index, value in enumerate(reference) if value is not None]
    missing = [index for index, value in enumerate(reference) if value is None]
    order = sorted(
        present, key=lambda index: _axis_sort_key(reference[index]), reverse=reverse
    ) + missing
    for trace in copies:
        for field in _POINT_ARRAY_FIELDS:
            values = trace.get(field)
            if isinstance(values, list) and len(values) == len(order):
                trace[field] = [values[index] for index in order]
    return copies


def _prepare_figure(
    chart_json: object, chart_type: object = "Original", sort_option: object = "None"
) -> str | None:
    """Return Plotly figure JSON after client-side type/sort conversion."""
    figure = _figure_from_json(chart_json)
    if figure is None:
        return None
    traces = _convert_traces(_figure_traces(figure), chart_type)
    prepared = dict(figure)
    prepared["data"] = _sorted_traces(traces, sort_option)
    return json.dumps(prepared, separators=(",", ":"))


def _axis_labels(figure: object) -> tuple[str, str]:
    """Read meaningful x/y column labels from a figure's axis titles."""
    layout = figure.get("layout") if isinstance(figure, dict) else None
    layout = layout if isinstance(layout, dict) else {}

    def _label(axis: str, fallback: str) -> str:
        spec = layout.get(axis)
        if not isinstance(spec, dict):
            return fallback
        title = spec.get("title")
        if isinstance(title, dict) and isinstance(title.get("text"), str):
            return title["text"] or fallback
        if isinstance(title, str) and title:
            return title
        return fallback

    return _label("xaxis", "X value"), _label("yaxis", "Y value")


def _series_name(trace: dict, index: int) -> str:
    """Use a trace's name as its table/CSV column label when available."""
    name = trace.get("name") if isinstance(trace, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return f"Series {index + 1}"


def _table_data(chart_json: object, max_rows: int = 50) -> tuple[list, list, bool]:
    """Extract (columns, rows, truncated) from a figure for an accessible table.

    A single series becomes an ``x/y`` table. Multiple series sharing the same x
    become one column per series; traces with different x (for example a box
    plot by hotel) become a long ``x/Series/y`` table. Rows beyond ``max_rows``
    are dropped (the CSV contains the same capped, sorted view).
    """
    figure = _figure_from_json(chart_json)
    if figure is None:
        return [], [], False
    traces = [
        trace for trace in _figure_traces(figure) if isinstance(trace.get("y"), list)
    ]
    if not traces:
        return [], [], False
    x_label, y_label = _axis_labels(figure)

    def _x_values(trace: dict) -> list:
        values = trace.get("x")
        if isinstance(values, list) and len(values) == len(trace["y"]):
            return list(values)
        return list(range(1, len(trace["y"]) + 1))

    if len(traces) == 1:
        columns = [x_label, y_label]
        rows = [
            [x, y] for x, y in zip(_x_values(traces[0]), traces[0]["y"])
        ]
    else:
        x_values = [_x_values(trace) for trace in traces]
        if all(values == x_values[0] for values in x_values):
            columns = [x_label] + [
                _series_name(trace, index) for index, trace in enumerate(traces)
            ]
            rows = [
                [x] + [
                    trace["y"][index] if index < len(trace["y"]) else None
                    for trace in traces
                ]
                for index, x in enumerate(x_values[0])
            ]
        else:
            columns = [x_label, "Series", y_label]
            rows = [
                [x, _series_name(trace, index), y]
                for index, trace in enumerate(traces)
                for x, y in zip(x_values[index], trace["y"])
            ]
    truncated = len(rows) > max_rows
    return columns, rows[:max_rows], truncated


def _safe_json(value: object) -> str:
    """Serialize provenance metadata without ever raising on odd values."""
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _chart_csv(
    chart_json: object, filters: object = None, chart_title: str = "Chart"
) -> bytes:
    """Build a UTF-8 CSV of a chart's x/y data with provenance metadata.

    Metadata rows mirror ``docs/EXPORT.md``: each begins with ``#`` in the first
    cell so consumers can skip them before reading the table header. Only the
    standard library (``csv``, ``io``, ``json``) is used.
    """
    meta = _figure_meta(_figure_from_json(chart_json))
    columns, rows, truncated = _table_data(chart_json)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["#", f"chart: {chart_title}"])
    metrics = _string_list(meta.get("metric_names"))
    dimensions = _string_list(meta.get("dimensions"))
    period = meta.get("period")
    active = filters if isinstance(filters, dict) and filters else meta.get("filters")
    metadata = (
        ("metrics", ", ".join(metrics)),
        ("dimensions", ", ".join(dimensions)),
        ("period", period if isinstance(period, str) and period else "all periods"),
        ("filters", _safe_json(active if isinstance(active, dict) else {})),
        ("dataset_version", meta.get("dataset_version") or "unknown"),
        ("source", meta.get("source") or "unknown"),
        ("generated_at", meta.get("generated_at") or "unknown"),
        ("app_version", meta.get("app_version") or "unknown"),
    )
    for key, value in metadata:
        writer.writerow(["#", f"{key}: {value}"])
    if truncated:
        writer.writerow(
            ["#", f"note: showing the first {len(rows)} data points only"]
        )
    writer.writerow(columns or ["x", "y"])
    for row in rows:
        writer.writerow(row)
    if not rows:
        writer.writerow(["#", "note: no chart data points were available"])
    return output.getvalue().encode("utf-8")


def _chart_filename(chart_title: object) -> str:
    """Build a safe, input-independent CSV filename from a chart title."""
    slug = "".join(
        char.lower() if char.isalnum() else "_" for char in str(chart_title)
    )
    parts = [part for part in slug.split("_") if part]
    return f"{(('_'.join(parts)) or 'chart')[:60]}.csv"


def _chart_caption(chart_title: object, figure: object, filters: object = None) -> str:
    """Describe a chart's metric, dimensions, period and filters as text."""
    meta = _figure_meta(figure)
    parts = [str(chart_title) if chart_title else "Chart"]
    metrics = _string_list(meta.get("metric_names"))
    if metrics:
        parts.append("Metric: " + ", ".join(metrics))
    dimensions = _string_list(meta.get("dimensions"))
    if dimensions:
        parts.append("By: " + ", ".join(dimensions))
    period = meta.get("period")
    if isinstance(period, str) and period:
        parts.append("Period: " + period)
    active = filters if isinstance(filters, dict) and filters else meta.get("filters")
    if isinstance(active, dict) and active:
        parts.append(
            "Filters: " + ", ".join(f"{key}={value}" for key, value in active.items())
        )
    else:
        parts.append("Filters: none (all bookings)")
    return " · ".join(parts)


def _chart_widget_slug(chart_title: object) -> str:
    """Stable, unique widget-key fragment for a chart title."""
    slug = "".join(
        char.lower() if char.isalnum() else "_" for char in str(chart_title)
    )
    return "_".join(part for part in slug.split("_") if part) or "chart"


def _render_chart(chart_title: str, chart_json: object, active_filters: dict) -> None:
    """Render one chart with per-chart type/sort controls, a table and a CSV link."""
    slug = _chart_widget_slug(chart_title)
    saved = st.session_state["chart_presentation"].get(chart_title)
    saved = saved if isinstance(saved, dict) else {}
    default_type = saved.get("type")
    default_sort = saved.get("sort")
    if default_type not in _CHART_TYPE_OPTIONS:
        default_type = "Original"
    if default_sort not in _SORT_OPTIONS:
        default_sort = "None"
    st.caption(t("chart.display_caption"))
    type_col, sort_col = st.columns(2)
    with type_col:
        chart_type = st.selectbox(
            t("chart.type"),
            options=_CHART_TYPE_OPTIONS,
            index=_CHART_TYPE_OPTIONS.index(default_type),
            key=f"chart_type_{slug}",
            help=t("chart.type.help"),
        )
    with sort_col:
        sort_option = st.selectbox(
            t("chart.sort"),
            options=_SORT_OPTIONS,
            index=_SORT_OPTIONS.index(default_sort),
            key=f"chart_sort_{slug}",
            help=t("chart.sort.help"),
        )
    st.session_state["chart_presentation"][chart_title] = {
        "type": chart_type,
        "sort": sort_option,
    }

    prepared_json = _prepare_figure(chart_json, chart_type, sort_option)
    if prepared_json is None:
        st.warning(t("chart.unreadable", title=chart_title))
        return
    try:
        figure = pio.from_json(prepared_json)
    except (ValueError, TypeError):
        st.warning(t("chart.undisplayable", title=chart_title))
        figure = None
    if figure is not None:
        st.plotly_chart(figure, use_container_width=True)

    columns, rows, truncated = _table_data(prepared_json)
    st.caption(_chart_caption(chart_title, _figure_from_json(prepared_json), active_filters))
    if rows:
        st.dataframe(
            [dict(zip(columns, row)) for row in rows],
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info(t("chart.no_data"))
    if truncated:
        st.caption(t("chart.truncated"))
    st.download_button(
        t("chart.download"),
        data=_chart_csv(prepared_json, active_filters, chart_title=chart_title),
        file_name=_chart_filename(chart_title),
        mime="text/csv",
        key=f"chart_csv_{slug}",
        help=t("chart.download.help"),
    )


def _month_option_label(value: object) -> str:
    """Label the optional month selectbox without losing its None sentinel."""
    return "Any" if value is None else str(value)


def _canceled_option_label(value: object) -> str:
    """Label the cancellation selectbox with explicit flag meanings."""
    if value is None:
        return "Any"
    return "Not cancelled (0)" if value == 0 else "Cancelled (1)"


def _filter_text(field: str) -> str:
    """Read one text filter widget, normalizing unset values to blank."""
    return str(st.session_state.get(_FILTER_WIDGET_KEYS[field]) or "").strip()


def _current_filters() -> dict:
    """Collect non-empty global filters using the backend field names.

    Blank text, "Any" selections and non-numeric years are omitted, so every
    request can send the dict verbatim without sending empty filter values.
    """
    filters: dict = {}
    for field in _TEXT_FILTER_FIELDS:
        value = _filter_text(field)
        if value:
            filters[field] = value
    year = _filter_text("arrival_date_year")
    if year.isdigit():
        filters["arrival_date_year"] = int(year)
    for field in ("month_from", "month_to"):
        value = st.session_state.get(_FILTER_WIDGET_KEYS[field])
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 12:
            filters[field] = value
    canceled = st.session_state.get(_FILTER_WIDGET_KEYS["is_canceled"])
    if isinstance(canceled, int) and not isinstance(canceled, bool) and canceled in (0, 1):
        filters["is_canceled"] = canceled
    return filters


def _apply_view_filters_to_widgets(filters: dict) -> None:
    """Prime widget state from a saved view before the widgets are created.

    Streamlit forbids changing a widget key after instantiation, so a load must
    write these values in the same rerun that schedules the pending view.
    """
    for field, key in _FILTER_WIDGET_KEYS.items():
        value = filters.get(field)
        if field == "is_canceled":
            st.session_state[key] = value if value in (0, 1) else None
        elif field in ("month_from", "month_to"):
            st.session_state[key] = (
                value
                if isinstance(value, int) and not isinstance(value, bool)
                and 1 <= value <= 12
                else None
            )
        else:
            st.session_state[key] = str(value) if value is not None else ""


def _format_compare_number(value: object, suffix: str = "") -> str:
    """Format a comparison figure, using '-' for missing or invalid values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    if not math.isfinite(value):
        return "-"
    return f"{value:,.2f}{suffix}"


def _render_comparison(result: object) -> None:
    """Render a compact comparison table; ignore unavailable or stale results."""
    if not isinstance(result, dict):
        return
    if not result.get("available", False):
        message = result.get("message") or "No comparison data is available."
        st.info(t("comparison.unavailable", message=message))
        return

    st.subheader(result.get("label") or t("comparison.heading"))
    baseline = _format_compare_number(result.get("baseline_value"))
    rows = result.get("rows")
    if isinstance(rows, list) and rows:
        table = [
            {
                "Group": row.get("group", "") if isinstance(row, dict) else "",
                "Value": _format_compare_number(
                    row.get("value") if isinstance(row, dict) else None
                ),
                "Baseline": baseline,
                "Absolute change": _format_compare_number(
                    row.get("absolute_change") if isinstance(row, dict) else None
                ),
                "% change": _format_compare_number(
                    row.get("percent_change") if isinstance(row, dict) else None, "%"
                ),
            }
            for row in rows
        ]
    else:
        table = [
            {
                "Group": "Current vs baseline",
                "Value": _format_compare_number(result.get("current_value")),
                "Baseline": baseline,
                "Absolute change": _format_compare_number(result.get("absolute_change")),
                "% change": _format_compare_number(result.get("percent_change"), "%"),
            }
        ]
    st.dataframe(table, use_container_width=True, hide_index=True)


_KPI_FIELDS = (
    ("total_revenue", "Revenue", "€{:,.2f}"),
    ("adr", "ADR", "€{:,.2f}"),
    ("revpar", "RevPAR", "€{:,.2f}"),
    ("occupancy", "Occupancy", "{:.1f}%"),
    ("bookings", "Bookings", "{:,}"),
    ("cancellation_rate", "Cancellations", "{:.1f}%"),
    ("avg_lead_time", "Avg lead time", "{:.1f} days"),
    ("avg_stay", "Avg stay", "{:.1f} nights"),
)


def _format_kpi(value: object, pattern: str) -> str | None:
    """Format one numeric KPI, returning None for missing/invalid values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return pattern.format(value)


# KPI metrics are laid out in short rows so the strip stays readable on narrow
# screens instead of squeezing up to eight values into a single row.
_KPI_COLUMNS_PER_ROW = 4


def _render_kpi_strip(summary: object) -> None:
    """Render KPI metrics in wrapped rows; ignore absent or old responses safely."""
    if not isinstance(summary, dict):
        return
    items = [
        (label, formatted)
        for key, label, pattern in _KPI_FIELDS
        if (formatted := _format_kpi(summary.get(key), pattern)) is not None
    ]
    if not items:
        return
    for start in range(0, len(items), _KPI_COLUMNS_PER_ROW):
        row_items = items[start : start + _KPI_COLUMNS_PER_ROW]
        columns = st.columns(len(row_items))
        for column, (label, value) in zip(columns, row_items):
            column.metric(label, value)


# One citation's row inspector asks for a deliberately small, bounded page.
_SOURCE_PAGE_SIZE = 25


def _source_request_from_citation(citation: dict) -> dict:
    """Build the bounded source-inspection request for one answer citation.

    Only provenance the citation already contains is forwarded: the validated
    filter object, the period label and the metric name. Pagination is fixed to
    the first small page; the API caps it independently.
    """
    filters = citation.get("filters")
    period = citation.get("period")
    metric = citation.get("metric")
    return {
        "filters": dict(filters) if isinstance(filters, dict) else {},
        "period": period if isinstance(period, str) and period else None,
        "metric": metric if isinstance(metric, str) and metric else None,
        "limit": _SOURCE_PAGE_SIZE,
        "offset": 0,
    }


def _fetch_source_rows(citation: dict) -> dict:
    """Fetch one bounded source page, returning a safe payload or an error."""
    try:
        response = requests.post(
            f"{API_ENDPOINT}/chat-sources",
            json=_source_request_from_citation(citation),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.exceptions.Timeout:
        return {"error": t("error.timeout")}
    except requests.ConnectionError:
        return {"error": t("error.unavailable")}
    except requests.exceptions.RequestException:
        return {"error": t("error.request_failed")}
    if response.status_code >= 400:
        return {"error": api_error_message(response)}
    try:
        payload = response.json()
    except ValueError:
        return {"error": t("error.response_unreadable")}
    return (
        payload if isinstance(payload, dict) else {"error": "Source rows response was invalid."}
    )


def _render_source_rows(detail: object) -> None:
    """Render the compact row sample with its count and active filters."""
    if not isinstance(detail, dict):
        st.warning("Source rows are unavailable.")
        return
    error = detail.get("error")
    if isinstance(error, str) and error:
        st.warning(f"Source rows unavailable: {error}")
        return
    rows = detail.get("rows")
    if not isinstance(rows, list):
        st.warning("Source rows response was invalid.")
        return
    active = detail.get("filters")
    if isinstance(active, dict) and active:
        st.caption("Filters: " + ", ".join(f"{key}={value}" for key, value in active.items()))
    period = detail.get("period")
    if isinstance(period, str) and period:
        st.caption(f"Period: {period}")
    metric_names = detail.get("metric_names")
    if isinstance(metric_names, list) and metric_names:
        st.caption("Metrics: " + ", ".join(str(name) for name in metric_names[:8]))
    count = detail.get("count")
    total = count if isinstance(count, int) and not isinstance(count, bool) else None
    limit = detail.get("limit")
    page_limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else _SOURCE_PAGE_SIZE
    shown = f"{len(rows)} of {total if total is not None else 'unknown'}"
    st.caption(f"Showing {shown} matching rows (page limit {page_limit}).")
    if rows:
        st.dataframe(rows, use_container_width=True, hide_index=True)
    else:
        st.info("No rows matched the citation's filters.")


def _render_citations(citations: object, key_prefix: str = "citation") -> None:
    """Show provenance and a bounded row inspector for each answer citation."""
    if not isinstance(citations, list) or not citations:
        # An explicit empty state is preferable to a silent gap after an answer.
        st.caption(t("chat.no_citations"))
        return
    with st.expander(t("sources.heading", count=len(citations))):
        for number, citation in enumerate(citations, start=1):
            if not isinstance(citation, dict):
                continue
            metric = citation.get("metric") or "metric"
            source = citation.get("source") or "unknown source"
            version = citation.get("dataset_version") or "unknown version"
            period = citation.get("period") or "all periods"
            st.markdown(f"**{number}. {metric}** — {source} ({version}) · {period}")
            filters = citation.get("filters")
            if isinstance(filters, dict) and filters:
                active = ", ".join(f"{key}={value}" for key, value in filters.items())
                st.caption(f"Filters: {active}")
            values = citation.get("supporting_values")
            if isinstance(values, list):
                rows = [
                    ", ".join(f"{key}={value}" for key, value in row.items())
                    for row in values[:5]
                    if isinstance(row, dict)
                ]
                if rows:
                    st.caption(f"Values: {' | '.join(rows)}")
            text = citation.get("text")
            if isinstance(text, str) and text:
                st.caption(text)
            score = citation.get("score")
            if isinstance(score, (int, float)) and not isinstance(score, bool):
                st.caption(f"Retrieval score: {score:.3f}")
            detail_key = f"source_detail_{key_prefix}_{number}"
            if st.button(
                t("sources.inspect"),
                key=f"source_inspect_{key_prefix}_{number}",
                help=t("sources.inspect.help"),
            ):
                st.session_state[detail_key] = _fetch_source_rows(citation)
            if detail_key in st.session_state:
                if st.button(
                    t("sources.hide"),
                    key=f"source_hide_{key_prefix}_{number}",
                    help=t("sources.hide.help"),
                ):
                    st.session_state.pop(detail_key, None)
                _render_source_rows(st.session_state[detail_key])


# Status is never conveyed by colour alone: an icon and a text label always
# accompany the Streamlit message styling.
_STATUS_ICONS = {"refused": "⛔", "clarification": "❓"}


def _render_status_caption(status: object) -> None:
    """Show an icon-and-text label for safe refusals and clarifications only."""
    if isinstance(status, str) and status in _STATUS_ICONS:
        explanation = t("status." + status)
        st.caption(f"{_STATUS_ICONS[status]} Status: {status} — {explanation}")


def _saved_view_headers() -> dict[str, str]:
    """Build the provisional ownership header from the sidebar input or env.

    The backend treats this as a client-supplied key, not a verified identity;
    it will be replaced by real authentication when the ADR is signed off.
    """
    user_id = st.session_state.get("saved_views_user_id") or os.getenv(
        "FRONTEND_USER_ID", "anonymous"
    )
    return {"X-User-ID": (user_id or "anonymous").strip() or "anonymous"}


def _saved_view_request(
    method: str, path: str, **kwargs
) -> requests.Response | None:
    """Call a saved-view endpoint, showing a safe error and returning None on failure."""
    try:
        response = requests.request(
            method,
            f"{API_ENDPOINT}{path}",
            headers=_saved_view_headers(),
            timeout=REQUEST_TIMEOUT,
            **kwargs,
        )
    except requests.exceptions.Timeout:
        st.error(t("error.timeout"))
        return None
    except requests.ConnectionError:
        st.error(t("error.unavailable"))
        return None
    except requests.exceptions.RequestException:
        st.error(t("error.request_failed"))
        return None
    if response.status_code >= 400:
        st.error(t("error.api", detail=api_error_message(response)))
        return None
    return response


def _conversation_headers() -> dict[str, str]:
    """Build the provisional ownership header for conversation requests."""
    user_id = st.session_state.get("conversations_user_id") or os.getenv(
        "FRONTEND_USER_ID", "anonymous"
    )
    return {"X-User-ID": (user_id or "anonymous").strip() or "anonymous"}


def _conversation_request(method: str, path: str, **kwargs) -> requests.Response | None:
    """Call a conversation endpoint with safe errors; return None on failure."""
    try:
        response = requests.request(
            method,
            f"{API_ENDPOINT}{path}",
            headers=_conversation_headers(),
            timeout=REQUEST_TIMEOUT,
            **kwargs,
        )
    except requests.exceptions.Timeout:
        st.error(t("error.timeout"))
        return None
    except requests.ConnectionError:
        st.error(t("error.unavailable"))
        return None
    except requests.exceptions.RequestException:
        st.error(t("error.request_failed"))
        return None
    if response.status_code >= 400:
        st.error(t("error.api", detail=api_error_message(response)))
        return None
    return response


def _refresh_conversations() -> None:
    """Fetch the caller's conversations once, with a safe empty fallback."""
    response = _conversation_request("GET", "/conversations")
    if response is None:
        st.session_state["conversations_list"] = []
        return
    try:
        payload = response.json()
    except ValueError:
        payload = None
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    st.session_state["conversations_list"] = sessions if isinstance(sessions, list) else []


def _new_conversation() -> None:
    """Start a fresh conversation locally and register it with the backend."""
    previous_session_id = st.session_state.get("session_id")
    st.session_state["chat_history"] = []
    st.session_state["session_id"] = uuid4().hex
    if isinstance(previous_session_id, str) and previous_session_id:
        # Best-effort cleanup through the long-standing chat endpoint; the new
        # session is already local even if the server cannot remove the old one.
        try:
            requests.delete(
                f"{API_ENDPOINT}/sessions/{previous_session_id}",
                headers=_conversation_headers(),
                timeout=REQUEST_TIMEOUT,
            )
        except requests.exceptions.RequestException:
            pass
    response = _conversation_request("POST", "/conversations")
    if response is not None:
        try:
            server_session_id = response.json().get("id")
        except ValueError:
            server_session_id = None
        if isinstance(server_session_id, str) and server_session_id:
            st.session_state["session_id"] = server_session_id


def _active_view_filters() -> dict:
    """Return the currently selected global filters, omitting empty values.

    The widgets (and any values restored from a saved view) are the single
    source of truth for analytics, comparisons, exports and saved views.
    """
    return _current_filters()


def _refresh_saved_views() -> None:
    """Fetch visible views once into session state, with a safe empty fallback."""
    response = _saved_view_request("GET", "/views")
    if response is None:
        st.session_state["saved_views_list"] = []
        return
    try:
        payload = response.json()
    except ValueError:
        st.error(t("error.response_unreadable"))
        payload = None
    views = payload.get("views") if isinstance(payload, dict) else None
    st.session_state["saved_views_list"] = views if isinstance(views, list) else []


# ---- HEADER ----
# An unsupported UI_LANGUAGE produces a visible note instead of silently
# ignoring the user's request; the bundled catalogue contains English only.
_language_note = language_note()
if _language_note:
    st.warning(_language_note)
st.title(t("app.title"))
st.caption(t("app.last_updated", timestamp=datetime.now().strftime("%Y-%m-%d %H:%M")))
st.caption(t("app.keyboard_hint"))

# ---- SIDEBAR CONTROLS ----
with st.sidebar:
    st.subheader(t("nav.dashboard"))
    pending_load = st.session_state.get("pending_view_load")
    if isinstance(pending_load, dict):
        chart = pending_load.get("selected_chart") or "All Charts"
        if chart not in _CHART_OPTIONS:
            chart = "All Charts"
        filters = pending_load.get("filters")
        # Set the widget's own key before it is instantiated so the selection
        # survives this and every subsequent rerun.
        st.session_state["selected_chart"] = chart
        loaded_filters = dict(filters) if isinstance(filters, dict) else {}
        _apply_view_filters_to_widgets(loaded_filters)
        st.session_state["saved_view_filters"] = loaded_filters
        st.session_state["pending_view_load"] = None
        st.success(pending_load.get("message") or "View loaded.")
    st.selectbox(
        t("chart.choose"),
        options=list(_CHART_OPTIONS),
        key="selected_chart",
        help=t("chart.choose.help"),
    )
    # Related filter widgets are grouped in one collapsible panel so the
    # sidebar stays short on narrow screens while remaining open by default.
    with st.expander(t("filter.heading"), expanded=True):
        st.caption(t("filter.caption"))
        st.text_input(
            t("filter.hotel"),
            key=_FILTER_WIDGET_KEYS["hotel"],
            help=t("filter.hotel.help"),
        )
        st.text_input(
            t("filter.country"),
            key=_FILTER_WIDGET_KEYS["country"],
            help=t("filter.country.help"),
        )
        st.text_input(
            t("filter.segment"),
            key=_FILTER_WIDGET_KEYS["market_segment"],
            help=t("filter.segment.help"),
        )
        st.selectbox(
            t("filter.cancellation"),
            options=_CANCELED_OPTIONS,
            format_func=_canceled_option_label,
            key=_FILTER_WIDGET_KEYS["is_canceled"],
            help=t("filter.cancellation.help"),
        )
        st.text_input(
            t("filter.year"),
            key=_FILTER_WIDGET_KEYS["arrival_date_year"],
            help=t("filter.year.help"),
        )
        st.text_input(
            t("filter.date_from"),
            key=_FILTER_WIDGET_KEYS["arrival_date_from"],
            help=t("filter.date_from.help"),
        )
        st.text_input(
            t("filter.date_to"),
            key=_FILTER_WIDGET_KEYS["arrival_date_to"],
            help=t("filter.date_to.help"),
        )
        month_from_col, month_to_col = st.columns(2)
        with month_from_col:
            st.selectbox(
                t("filter.month_from"),
                options=_MONTH_OPTIONS,
                format_func=_month_option_label,
                key=_FILTER_WIDGET_KEYS["month_from"],
                help=t("filter.month_from.help"),
            )
        with month_to_col:
            st.selectbox(
                t("filter.month_to"),
                options=_MONTH_OPTIONS,
                format_func=_month_option_label,
                key=_FILTER_WIDGET_KEYS["month_to"],
                help=t("filter.month_to.help"),
            )
        st.text_input(
            t("filter.dataset_version"),
            key=_FILTER_WIDGET_KEYS["dataset_version"],
            help=t("filter.dataset_version.help"),
        )
        # Keep the saved-view snapshot in sync with the widgets on every rerun.
        st.session_state["saved_view_filters"] = _active_view_filters()
        if st.button(
            t("action.generate"),
            key="analytics_generate",
            help=t("action.generate.help"),
        ):
            with st.spinner(t("spinner.analytics")):
                try:
                    # Empty filters keep the body-less request working; otherwise
                    # the shared AnalyticsFilters contract is sent verbatim.
                    request_kwargs = {"timeout": REQUEST_TIMEOUT}
                    active_filters = _active_view_filters()
                    if active_filters:
                        request_kwargs["json"] = {"filters": active_filters}
                    response = requests.post(f"{API_ENDPOINT}/analytics", **request_kwargs)
                    if response.status_code == 200:
                        data = response.json()
                        chart_payloads = {
                            "Revenue Trends": data.get("revenue_trend"),
                            "Cancellation Rate": data.get("cancellation_rate"),
                            "Geographical Distribution": data.get("geographical_dist"),
                            "Monthly Booking Trends": data.get("monthly_trends"),
                            "Lead Time Trends": data.get("lead_time_dist"),
                            "ADR Distribution": data.get("adr_distribution"),
                            "Stay Duration": data.get("stay_duration"),
                        }
                        # Older or partial backends may omit a chart; omit it
                        # rather than raising on a missing response key.
                        st.session_state["charts"] = {
                            title: payload
                            for title, payload in chart_payloads.items()
                            if payload
                        }
                        st.session_state["kpi_summary"] = data.get("kpi_summary")
                        st.success(t("success.analytics"))
                    else:
                        st.error(t("error.api", detail=api_error_message(response)))
                except requests.exceptions.Timeout:
                    st.error(t("error.timeout"))
                except requests.ConnectionError:
                    st.error(t("error.unavailable"))
                except requests.exceptions.RequestException:
                    st.error(t("error.request_failed"))
                except ValueError:
                    st.error(t("error.response_unreadable"))

    with st.expander(t("compare.heading"), expanded=False):
        compare_metric = st.selectbox(
            t("compare.metric"),
            options=_COMPARE_METRICS,
            format_func=lambda item: item.replace("_", " ").title(),
            key="compare_metric",
            help=t("compare.metric.help"),
        )
        compare_kind = st.selectbox(
            t("compare.kind"),
            options=_COMPARE_KINDS,
            format_func=lambda item: item.replace("_", " ").title(),
            key="compare_kind",
            help=t("compare.kind.help"),
        )
        year = baseline_year = month = baseline_month = None
        if compare_kind in ("year_over_year", "period_over_period"):
            year_col, baseline_col = st.columns(2)
            with year_col:
                year = st.number_input(
                    t("compare.year"),
                    min_value=0,
                    value=2016,
                    step=1,
                    key="compare_year",
                    help=t("compare.year.help"),
                )
            with baseline_col:
                baseline_year = st.number_input(
                    t("compare.baseline_year"),
                    min_value=0,
                    value=2015,
                    step=1,
                    key="compare_baseline_year",
                    help=t("compare.baseline_year.help"),
                )
        if compare_kind == "period_over_period":
            month_col, baseline_month_col = st.columns(2)
            with month_col:
                month = st.number_input(
                    t("compare.month"),
                    min_value=1,
                    max_value=12,
                    value=7,
                    step=1,
                    key="compare_month",
                    help=t("compare.month.help"),
                )
            with baseline_month_col:
                baseline_month = st.number_input(
                    t("compare.baseline_month"),
                    min_value=1,
                    max_value=12,
                    value=4,
                    step=1,
                    key="compare_baseline_month",
                    help=t("compare.baseline_month.help"),
                )

        if st.button(
            t("action.compare"), key="compare_run", help=t("action.compare.help")
        ):
            payload = {"metric": compare_metric, "kind": compare_kind}
            if year is not None:
                payload["year"] = int(year)
                payload["baseline_year"] = int(baseline_year)
            if month is not None:
                payload["month"] = int(month)
                payload["baseline_month"] = int(baseline_month)
            active_filters = _active_view_filters()
            if active_filters:
                payload["filters"] = active_filters
            with st.spinner(t("spinner.compare")):
                try:
                    response = requests.post(
                        f"{API_ENDPOINT}/compare", json=payload, timeout=REQUEST_TIMEOUT
                    )
                    if response.status_code == 200:
                        st.session_state["compare_result"] = response.json().get("result")
                        st.success(t("success.compare"))
                    else:
                        st.session_state["compare_result"] = None
                        st.error(t("error.api", detail=api_error_message(response)))
                except requests.exceptions.Timeout:
                    st.session_state["compare_result"] = None
                    st.error(t("error.timeout"))
                except requests.ConnectionError:
                    st.session_state["compare_result"] = None
                    st.error(t("error.unavailable"))
                except requests.exceptions.RequestException:
                    st.session_state["compare_result"] = None
                    st.error(t("error.compare_failed"))
                except ValueError:
                    st.session_state["compare_result"] = None
                    st.error(t("error.response_unreadable"))

    # Secondary tools are collapsed by default so first-time users see the
    # chart selector and filters first on a narrow sidebar.
    with st.expander(t("export.heading"), expanded=False):
        export_format = st.selectbox(
            t("export.format"),
            options=("csv", "html"),
            key="export_format",
            help=t("export.format.help"),
        )
        include_charts = st.checkbox(
            t("export.include_charts"),
            key="export_include_charts",
            help=t("export.include_charts.help"),
        )
        if st.button(
            t("action.export_prepare"), key="export_prepare", help=t("action.export_prepare.help")
        ):
            payload = {"format": export_format, "include_charts": include_charts}
            active_filters = _active_view_filters()
            if active_filters:
                payload["filters"] = active_filters
            with st.spinner(t("spinner.export")):
                try:
                    response = requests.post(
                        f"{API_ENDPOINT}/export", json=payload, timeout=REQUEST_TIMEOUT
                    )
                    if response.status_code == 200:
                        st.session_state["export_result"] = (export_format, response.content)
                        st.success(t("success.export"))
                    else:
                        st.error(t("error.api", detail=api_error_message(response)))
                except requests.exceptions.Timeout:
                    st.error(t("error.timeout"))
                except requests.ConnectionError:
                    st.error(t("error.unavailable"))
                except requests.exceptions.RequestException:
                    st.error(t("error.export_failed"))

        prepared = st.session_state.get("export_result")
        if isinstance(prepared, tuple) and len(prepared) == 2:
            prepared_format, prepared_bytes = prepared
            st.download_button(
                t("export.download"),
                data=prepared_bytes,
                file_name=f"hotel-export.{prepared_format}",
                mime="text/csv" if prepared_format == "csv" else "text/html",
                key="export_download",
                help=t("export.download.help"),
            )

    with st.expander(t("data.heading"), expanded=False):
        if st.button(
            t("action.generate_data"),
            key="data_generate",
            help=t("action.generate_data.help"),
        ):
            with st.spinner(t("spinner.data")):
                try:
                    response = requests.post(
                        f"{API_ENDPOINT}/generate-data", timeout=REQUEST_TIMEOUT
                    )
                    if response.status_code == 200:
                        st.success(response.json().get("message", "New data generated"))
                    else:
                        st.error(t("error.api", detail=api_error_message(response)))
                except requests.exceptions.Timeout:
                    st.error(t("error.timeout"))
                except requests.ConnectionError:
                    st.error(t("error.unavailable"))
                except requests.exceptions.RequestException:
                    st.error(t("error.request_failed"))
                except ValueError:
                    st.error(t("error.response_unreadable"))

    with st.expander(t("saved.heading"), expanded=False):
        st.caption(t("saved.caption"))
        st.text_input(
            t("saved.user_id"),
            value=os.getenv("FRONTEND_USER_ID", "anonymous"),
            key="saved_views_user_id",
            help=t("saved.user_id.help"),
        )
        if st.button(
            t("saved.refresh"), key="saved_views_refresh", help=t("saved.refresh.help")
        ):
            _refresh_saved_views()
        elif st.session_state.get("saved_views_list") is None:
            _refresh_saved_views()

        view_name = st.text_input(
            t("saved.name"), key="saved_view_name", max_chars=100, help=t("saved.name.help")
        )
        if st.button(
            t("saved.save"), key="saved_view_save", help=t("saved.save.help")
        ):
            filters = st.session_state.get("saved_view_filters")
            response = _saved_view_request(
                "POST",
                "/views",
                json={
                    "name": view_name,
                    "filters": dict(filters) if isinstance(filters, dict) else {},
                    "selected_chart": st.session_state.get("selected_chart"),
                },
            )
            if response is not None:
                try:
                    saved = response.json()
                except ValueError:
                    st.error(t("error.response_unreadable"))
                    saved = None
                if isinstance(saved, dict):
                    st.success(f"Saved view '{saved.get('name', view_name)}'.")
                    if st.session_state.get("saved_views_list") is not None:
                        _refresh_saved_views()

        available_views = st.session_state.get("saved_views_list") or []
        if not available_views:
            st.info(t("saved.empty"))

        for saved_view in available_views:
            if not isinstance(saved_view, dict) or not isinstance(
                saved_view.get("id"), str
            ):
                continue
            view_id = saved_view["id"]
            name = saved_view.get("name") or "Untitled view"
            owner = saved_view.get("owner") or "anonymous"
            shared = bool(saved_view.get("shared"))
            # "shared" is also written as text so status is not colour-only.
            with st.expander(f"{name} · {owner}{' · shared' if shared else ''}"):
                st.caption(f"Chart: {saved_view.get('selected_chart') or 'All Charts'}")
                load_col, duplicate_col, share_col, delete_col = st.columns(4)
                if load_col.button(
                    t("saved.load"), key=f"view_load_{view_id}", help=t("saved.load.help")
                ):
                    filters = saved_view.get("filters")
                    # Defer to the next run so the chart widget's key is still
                    # unset when the saved selection is applied.
                    st.session_state["pending_view_load"] = {
                        "selected_chart": saved_view.get("selected_chart") or "All Charts",
                        "filters": dict(filters) if isinstance(filters, dict) else {},
                        "message": f"Loaded '{name}'.",
                    }
                    st.rerun()
                if duplicate_col.button(
                    t("saved.duplicate"),
                    key=f"view_duplicate_{view_id}",
                    help=t("saved.duplicate.help"),
                ):
                    response = _saved_view_request(
                        "POST", f"/views/{view_id}/duplicate", json={}
                    )
                    if response is not None:
                        st.success("View duplicated.")
                        _refresh_saved_views()
                share_label = t("saved.unshare") if shared else t("saved.share")
                if share_col.button(
                    share_label, key=f"view_share_{view_id}", help=t("saved.share.help")
                ):
                    response = _saved_view_request(
                        "PATCH", f"/views/{view_id}/share", json={"shared": not shared}
                    )
                    if response is not None:
                        st.success("Sharing updated.")
                        _refresh_saved_views()
                if delete_col.button(
                    t("saved.delete"),
                    key=f"view_delete_{view_id}",
                    help=t("saved.delete.help"),
                ):
                    response = _saved_view_request("DELETE", f"/views/{view_id}")
                    if response is not None:
                        st.success("View deleted.")
                        _refresh_saved_views()

    with st.expander(t("conversations.heading"), expanded=False):
        st.caption(t("conversations.caption"))
        st.text_input(
            t("conversations.user_id"),
            key="conversations_user_id",
            help=t("conversations.user_id.help"),
        )
        if st.button(
            t("conversations.new"),
            key="conversation_new",
            help=t("conversations.new.help"),
        ):
            _new_conversation()
            _refresh_conversations()
            st.success("Started a new conversation.")
        if st.button(
            t("conversations.refresh"),
            key="conversation_refresh",
            help=t("conversations.refresh.help"),
        ):
            _refresh_conversations()
        elif st.session_state.get("conversations_list") is None:
            _refresh_conversations()
        if st.button(
            t("conversations.clear"),
            key="conversation_clear",
            help=t("conversations.clear.help"),
        ):
            response = _conversation_request("DELETE", "/conversations")
            if response is not None:
                _new_conversation()
                _refresh_conversations()
                st.success("Conversations deleted.")

        conversations = st.session_state.get("conversations_list") or []
        if not conversations:
            st.info(t("conversations.empty"))
        for conversation in conversations:
            if not isinstance(conversation, dict) or not isinstance(
                conversation.get("id"), str
            ):
                continue
            conversation_id = conversation["id"]
            title = conversation.get("title") or "Untitled conversation"
            count = conversation.get("message_count")
            label = title if not isinstance(count, int) else f"{title} · {count} messages"
            with st.expander(label):
                updated = conversation.get("updated_at") or "unknown"
                st.caption(f"Updated: {updated}")
                # Actions follow the same left-to-right order as the columns.
                use_col, rename_col, delete_col = st.columns(3)
                if use_col.button(
                    t("conversations.use"),
                    key=f"conversation_use_{conversation_id}",
                    help=t("conversations.use.help"),
                ):
                    st.session_state["session_id"] = conversation_id
                    st.session_state["chat_history"] = []
                    st.success("Selected conversation; its history still guides answers.")
                rename_value = st.text_input(
                    t("conversations.title"),
                    value=title,
                    key=f"conversation_title_{conversation_id}",
                    max_chars=80,
                    help=t("conversations.title.help"),
                )
                if rename_col.button(
                    t("conversations.rename"),
                    key=f"conversation_rename_{conversation_id}",
                    help=t("conversations.rename.help"),
                ):
                    response = _conversation_request(
                        "PATCH",
                        f"/conversations/{conversation_id}",
                        json={"title": rename_value},
                    )
                    if response is not None:
                        _refresh_conversations()
                        st.success("Conversation renamed.")
                if delete_col.button(
                    t("conversations.delete"),
                    key=f"conversation_delete_{conversation_id}",
                    help=t("conversations.delete.help"),
                ):
                    response = _conversation_request(
                        "DELETE", f"/conversations/{conversation_id}"
                    )
                    if response is not None:
                        if st.session_state.get("session_id") == conversation_id:
                            _new_conversation()
                        _refresh_conversations()
                        st.success("Conversation deleted.")

# ---- DASHBOARD SECTION ----
# Active filters are shown above every view (KPI strip, charts and comparisons)
# and remain visible next to the chat answers below.
st.subheader(t("dashboard.heading"))
_active_filters = _active_view_filters()
st.markdown(t("dashboard.active_filters"))
if _active_filters:
    active_label = " · ".join(
        f"**{key}** = {value}" for key, value in _active_filters.items()
    )
    st.info(active_label)
else:
    st.caption(t("dashboard.no_filters"))
_render_kpi_strip(st.session_state.get("kpi_summary"))
if not st.session_state["charts"]:
    st.info(t("dashboard.no_analytics"))
else:
    selected = st.session_state["selected_chart"]
    if selected == "All Charts":
        for chart_title, chart_json in st.session_state["charts"].items():
            with st.expander(chart_title, expanded=True):
                _render_chart(chart_title, chart_json, _active_filters)
    else:
        chart_json = st.session_state["charts"].get(selected)
        if chart_json:
            with st.expander(selected, expanded=True):
                _render_chart(selected, chart_json, _active_filters)
        else:
            st.info(t("chart.unavailable", title=selected))

_render_comparison(st.session_state.get("compare_result"))

# ---- CHAT SECTION ----
st.subheader(t("chat.heading"))
if st.button(
    t("chat.new"), key="chat_new", help=t("chat.new.help")
):
    _new_conversation()
    _refresh_conversations()

chat_container = st.container()
with chat_container:
    if not st.session_state["chat_history"]:
        st.info(t("chat.empty"))
    for msg_index, msg in enumerate(st.session_state["chat_history"]):
        with st.chat_message(msg["role"]):
            st.write(msg["content"])
            if msg["role"] == "assistant":
                _render_status_caption(msg.get("status"))
                _render_citations(msg.get("citations"), key_prefix=f"history_{msg_index}")

# st.chat_input has no help parameter, so its purpose and keyboard workflow are
# described in visible text immediately above it.
st.caption(t("app.keyboard_hint"))
user_input = st.chat_input(t("chat.placeholder"))
if user_input:
    st.session_state["chat_history"].append({"role": "user", "content": user_input})
    st.chat_message("user").write(user_input)
    with st.spinner(t("spinner.ask")):
        try:
            response = requests.post(
                f"{API_ENDPOINT}/ask",
                json={
                    "question": user_input,
                    "session_id": st.session_state["session_id"],
                },
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                payload = response.json()
                answer = payload.get("answer", "No answer received")
                server_session_id = payload.get("session_id")
                if isinstance(server_session_id, str) and server_session_id:
                    st.session_state["session_id"] = server_session_id
                citations = payload.get("citations")
                status = payload.get("status")
                st.session_state["chat_history"].append(
                    {
                        "role": "assistant",
                        "content": answer,
                        "citations": citations,
                        "status": status,
                    }
                )
                # Use the same key prefix as the history loop so an inspector
                # opened now survives the next rerun when this reply is history.
                reply_index = len(st.session_state["chat_history"]) - 1
                with st.chat_message("assistant"):
                    st.write(answer)
                    _render_status_caption(status)
                    _render_citations(citations, key_prefix=f"history_{reply_index}")
            else:
                error_msg = t("error.api", detail=api_error_message(response))
                st.chat_message("assistant").write(error_msg)
        except requests.exceptions.Timeout:
            st.chat_message("assistant").write(t("error.timeout"))
        except requests.ConnectionError:
            st.chat_message("assistant").write(t("error.unavailable"))
        except requests.exceptions.RequestException:
            st.chat_message("assistant").write(t("error.request_failed"))
        except ValueError:
            st.chat_message("assistant").write(t("error.response_unreadable"))
