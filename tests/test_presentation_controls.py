"""Hermetic tests for the frontend presentation helpers.

The helpers live in ``frontend/main.py`` but are standard-library-only and never
call Streamlit or Plotly. They are loaded from source with ``ast`` so this module
needs neither runtime dependency, no network, no database and no running API.
No custom markers are used.
"""

import ast
import csv
import io
import json
from pathlib import Path

import pytest

_MAIN_PATH = Path(__file__).resolve().parents[1] / "frontend" / "main.py"

_PURE_FUNCTIONS = {
    "_figure_from_json",
    "_figure_traces",
    "_figure_meta",
    "_string_list",
    "_convert_trace_type",
    "_convert_traces",
    "_axis_sort_key",
    "_sorted_traces",
    "_prepare_figure",
    "_axis_labels",
    "_series_name",
    "_table_data",
    "_safe_json",
    "_chart_csv",
    "_chart_filename",
    "_chart_caption",
    "_chart_widget_slug",
}
_PURE_CONSTANTS = {
    "_CHART_TYPE_OPTIONS",
    "_SORT_OPTIONS",
    "_CONVERTIBLE_TRACE_TYPES",
    "_SCATTER_ONLY_KEYS",
    "_BAR_ONLY_KEYS",
    "_POINT_ARRAY_FIELDS",
}


@pytest.fixture(scope="module")
def helpers() -> dict:
    """Execute only the pure helpers, without importing Streamlit or Plotly."""
    tree = ast.parse(_MAIN_PATH.read_text(encoding="utf-8"))
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _PURE_FUNCTIONS:
            nodes.append(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in _PURE_CONSTANTS
            for target in node.targets
        ):
            nodes.append(node)
    assert {node.name for node in nodes if isinstance(node, ast.FunctionDef)} == (
        _PURE_FUNCTIONS
    )
    namespace: dict = {}
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, "<presentation-helpers>", "exec"), namespace)  # noqa: S102
    namespace["csv"] = csv
    namespace["io"] = io
    namespace["json"] = json
    assert "st" not in namespace and "pio" not in namespace
    return namespace


def _meta() -> dict:
    """Provenance shaped like ``layout.meta`` from ``backend/analytics.py``."""
    return {
        "dataset_version": "v-test",
        "source": "golden_bookings",
        "filters": {"hotel": "City Hotel"},
        "metric_names": ["total_revenue"],
        "dimensions": ["date"],
        "period": "2015 months 1-3",
        "generated_at": "2026-01-01T00:00:00+00:00",
        "app_version": "0.1.0",
    }


def _line_figure() -> dict:
    return {
        "data": [
            {
                "type": "scatter",
                "mode": "lines+markers",
                "x": ["2015-01", "2015-02", "2015-03"],
                "y": [100.0, 200.0, 150.0],
                "name": "Revenue Trends",
                "fill": "toself",
            }
        ],
        "layout": {
            "xaxis": {"title": {"text": "Date"}},
            "yaxis": {"title": {"text": "Total Revenue (€)"}},
            "meta": _meta(),
        },
    }


def _bar_figure() -> dict:
    return {
        "data": [
            {
                "type": "bar",
                "orientation": "h",
                "width": 0.5,
                "x": [10, 20, 30],
                "y": ["PT", "GB", "FR"],
                "name": "Bookings",
            }
        ],
        "layout": {
            "xaxis": {"title": {"text": "Number of Bookings"}},
            "yaxis": {"title": {"text": "Country Code"}},
        },
    }


def _figure_json(figure: dict) -> str:
    return json.dumps(figure, ensure_ascii=False)


# ---------------------------------------------------------------------------
# JSON parsing and chart-type conversion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [None, 42, {"data": []}, "not json", "[1, 2]"])
def test_figure_from_json_rejects_unusable_payloads(helpers, payload) -> None:
    assert helpers["_figure_from_json"](payload) is None


def test_figure_from_json_accepts_figure_object(helpers) -> None:
    assert helpers["_figure_from_json"](_figure_json(_line_figure())) == _line_figure()


def test_convert_line_trace_to_bar_removes_scatter_only_properties(helpers) -> None:
    trace = _line_figure()["data"][0]
    converted = helpers["_convert_trace_type"](trace, "Bar")

    assert converted["type"] == "bar"
    assert "mode" not in converted
    assert "fill" not in converted
    assert converted["x"] == trace["x"]
    assert converted["y"] == trace["y"]
    assert trace["type"] == "scatter"  # original untouched


def test_convert_bar_trace_to_line_removes_bar_only_properties(helpers) -> None:
    trace = _bar_figure()["data"][0]
    converted = helpers["_convert_trace_type"](trace, "Line")

    assert converted["type"] == "scatter"
    assert converted["mode"] == "lines+markers"
    assert "orientation" not in converted
    assert "width" not in converted
    assert converted["x"] == trace["x"]


def test_convert_unconvertible_box_trace_is_unchanged(helpers) -> None:
    box = {"type": "box", "x": ["A", "A"], "y": [1, 2], "name": "City Hotel"}
    assert helpers["_convert_trace_type"](box, "Bar") == box
    assert helpers["_convert_trace_type"](box, "Line") == box


def test_convert_unknown_type_is_a_no_op(helpers) -> None:
    trace = _line_figure()["data"][0]
    assert helpers["_convert_trace_type"](trace, "Pie") == trace


def test_prepare_figure_converts_type_and_preserves_provenance(helpers) -> None:
    prepared = helpers["_prepare_figure"](
        _figure_json(_line_figure()), "Bar", "None"
    )
    figure = json.loads(prepared)

    assert figure["data"][0]["type"] == "bar"
    assert figure["layout"]["meta"] == _meta()
    assert figure["data"][0]["y"] == [100.0, 200.0, 150.0]


def test_prepare_figure_returns_none_for_bad_json(helpers) -> None:
    assert helpers["_prepare_figure"]("not json", "Line", "None") is None


# ---------------------------------------------------------------------------
# Sorting
# ---------------------------------------------------------------------------


def test_sort_x_ascending_reorders_aligned_arrays(helpers) -> None:
    traces = [
        {
            "type": "scatter",
            "x": ["2015-03", "2015-01", "2015-02"],
            "y": [3, 1, 2],
            "text": ["c", "a", "b"],
        }
    ]
    ordered = helpers["_sorted_traces"](traces, "X ascending")

    assert ordered[0]["x"] == ["2015-01", "2015-02", "2015-03"]
    assert ordered[0]["y"] == [1, 2, 3]
    assert ordered[0]["text"] == ["a", "b", "c"]
    assert traces[0]["x"] == ["2015-03", "2015-01", "2015-02"]  # input untouched


@pytest.mark.parametrize(
    ("option", "expected_x"),
    [
        ("X ascending", [1, 2, 3, None]),
        ("X descending", [3, 2, 1, None]),
    ],
)
def test_sort_keeps_missing_values_last(helpers, option, expected_x) -> None:
    traces = [{"x": [None, 3, 1, 2], "y": [0, 3, 1, 2]}]
    ordered = helpers["_sorted_traces"](traces, option)

    assert ordered[0]["x"] == expected_x
    assert ordered[0]["y"] == [traces[0]["y"][traces[0]["x"].index(value)] if value is not None else 0 for value in expected_x]


def test_sort_y_descending_uses_y_axis(helpers) -> None:
    traces = [{"x": ["a", "b", "c"], "y": [5, 1, 3]}]
    ordered = helpers["_sorted_traces"](traces, "Y descending")

    assert ordered[0]["y"] == [5, 3, 1]
    assert ordered[0]["x"] == ["a", "c", "b"]


def test_sort_mixed_numeric_and_text_values(helpers) -> None:
    traces = [{"x": ["b", 2, 1, "a"], "y": [1, 2, 3, 4]}]
    ordered = helpers["_sorted_traces"](traces, "X ascending")

    assert ordered[0]["x"] == [1, 2, "a", "b"]


def test_sort_multi_series_keeps_traces_aligned(helpers) -> None:
    traces = [
        {"x": ["B", "A"], "y": [2, 1], "text": ["b2", "a1"]},
        {"x": ["B", "A"], "y": [20, 10], "text": ["b20", "a10"]},
    ]
    ordered = helpers["_sorted_traces"](traces, "X ascending")

    assert [trace["x"] for trace in ordered] == [["A", "B"], ["A", "B"]]
    assert [trace["y"] for trace in ordered] == [[1, 2], [10, 20]]
    assert [trace["text"] for trace in ordered] == [["a1", "b2"], ["a10", "b20"]]


@pytest.mark.parametrize("option", ["None", "unknown", None])
def test_sort_unknown_option_is_a_no_op(helpers, option) -> None:
    traces = [{"x": [2, 1], "y": [2, 1]}]
    assert helpers["_sorted_traces"](traces, option) == traces


def test_sort_handles_empty_input(helpers) -> None:
    assert helpers["_sorted_traces"]([], "X ascending") == []
    assert helpers["_sorted_traces"](None, "X ascending") == []


def test_prepare_figure_applies_sort_to_figure_json(helpers) -> None:
    prepared = helpers["_prepare_figure"](
        _figure_json(_line_figure()), "Original", "Y descending"
    )
    trace = json.loads(prepared)["data"][0]

    assert trace["type"] == "scatter"
    assert trace["y"] == [200.0, 150.0, 100.0]
    assert trace["x"] == ["2015-02", "2015-03", "2015-01"]


# ---------------------------------------------------------------------------
# Accessible table data
# ---------------------------------------------------------------------------


def test_table_data_single_series_uses_axis_labels(helpers) -> None:
    columns, rows, truncated = helpers["_table_data"](
        _figure_json(_line_figure())
    )

    assert columns == ["Date", "Total Revenue (€)"]
    assert rows == [
        ["2015-01", 100.0],
        ["2015-02", 200.0],
        ["2015-03", 150.0],
    ]
    assert truncated is False


def test_table_data_shared_x_becomes_one_column_per_series(helpers) -> None:
    figure = {
        "data": [
            {"type": "bar", "x": ["A", "B"], "y": [1, 2], "name": "Week nights"},
            {
                "type": "bar",
                "x": ["A", "B"],
                "y": [3, 4],
                "name": "Weekend nights",
            },
        ],
        "layout": {"xaxis": {"title": {"text": "Hotel Type"}}},
    }
    columns, rows, truncated = helpers["_table_data"](_figure_json(figure))

    assert columns == ["Hotel Type", "Week nights", "Weekend nights"]
    assert rows == [["A", 1, 3], ["B", 2, 4]]
    assert truncated is False


def test_table_data_different_x_becomes_long_table(helpers) -> None:
    figure = {
        "data": [
            {"type": "box", "x": ["City Hotel"] * 2, "y": [10, 20], "name": "City Hotel"},
            {
                "type": "box",
                "x": ["Resort Hotel"] * 2,
                "y": [30, 40],
                "name": "Resort Hotel",
            },
        ],
        "layout": {
            "xaxis": {"title": {"text": "Hotel Type"}},
            "yaxis": {"title": {"text": "Average Daily Rate (€)"}},
        },
    }
    columns, rows, truncated = helpers["_table_data"](_figure_json(figure))

    assert columns == ["Hotel Type", "Series", "Average Daily Rate (€)"]
    assert rows == [
        ["City Hotel", "City Hotel", 10],
        ["City Hotel", "City Hotel", 20],
        ["Resort Hotel", "Resort Hotel", 30],
        ["Resort Hotel", "Resort Hotel", 40],
    ]
    assert truncated is False


def test_table_data_falls_back_to_generated_x_and_series_names(helpers) -> None:
    figure = {
        "data": [{"type": "bar", "y": [5, 6]}, {"type": "bar", "y": [7, 8]}],
        "layout": {},
    }
    columns, rows, _ = helpers["_table_data"](_figure_json(figure))

    assert columns == ["X value", "Series 1", "Series 2"]
    assert rows == [[1, 5, 7], [2, 6, 8]]


def test_table_data_caps_rows_and_reports_truncation(helpers) -> None:
    figure = {"data": [{"type": "scatter", "x": list(range(60)), "y": list(range(60))}]}
    columns, rows, truncated = helpers["_table_data"](_figure_json(figure))

    assert columns == ["X value", "Y value"]
    assert len(rows) == 50
    assert rows[0] == [0, 0]
    assert truncated is True


def test_table_data_handles_empty_or_invalid_figures(helpers) -> None:
    for payload in ("not json", _figure_json({"data": []})):
        assert helpers["_table_data"](payload) == ([], [], False)


def test_table_data_uses_sorted_prepared_figure(helpers) -> None:
    prepared = helpers["_prepare_figure"](
        _figure_json(_line_figure()), "Original", "Y ascending"
    )
    _, rows, _ = helpers["_table_data"](prepared)

    assert [row[0] for row in rows] == ["2015-01", "2015-03", "2015-02"]


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------


def test_chart_csv_contains_metadata_header_and_data(helpers) -> None:
    payload = helpers["_chart_csv"](
        _figure_json(_line_figure()), {"hotel": "City Hotel"}, "Revenue Trends"
    )
    text = payload.decode("utf-8")
    parsed = list(csv.reader(io.StringIO(text)))

    assert parsed[0] == ["#", "chart: Revenue Trends"]
    metadata = {row[1].split(":", 1)[0]: row[1].split(":", 1)[1].strip() for row in parsed[1:9]}
    assert metadata["metrics"] == "total_revenue"
    assert metadata["dimensions"] == "date"
    assert metadata["period"] == "2015 months 1-3"
    assert metadata["dataset_version"] == "v-test"
    assert metadata["source"] == "golden_bookings"
    assert metadata["generated_at"] == "2026-01-01T00:00:00+00:00"
    assert metadata["app_version"] == "0.1.0"
    assert json.loads(metadata["filters"]) == {"hotel": "City Hotel"}
    assert parsed[9] == ["Date", "Total Revenue (€)"]
    assert parsed[10] == ["2015-01", "100.0"]
    assert len(parsed) == 13


def test_chart_csv_falls_back_to_chart_provenance_filters(helpers) -> None:
    payload = helpers["_chart_csv"](_figure_json(_line_figure()), {}, "Revenue Trends")
    parsed = list(csv.reader(io.StringIO(payload.decode("utf-8"))))
    filter_row = next(row for row in parsed if row[1].startswith("filters:"))

    assert json.loads(filter_row[1].split(":", 1)[1].strip()) == {"hotel": "City Hotel"}


def test_chart_csv_notes_truncation(helpers) -> None:
    figure = {"data": [{"type": "scatter", "x": list(range(60)), "y": list(range(60))}]}
    payload = helpers["_chart_csv"](_figure_json(figure), None, "Long chart")
    text = payload.decode("utf-8")

    assert "#,note: showing the first 50 data points only" in text
    # 1 chart row + 8 provenance rows + note + header + 50 data rows.
    assert len(list(csv.reader(io.StringIO(text)))) == 1 + 8 + 1 + 1 + 50


def test_chart_csv_has_clear_empty_state(helpers) -> None:
    payload = helpers["_chart_csv"](_figure_json({"data": []}), None, "Empty chart")
    parsed = list(csv.reader(io.StringIO(payload.decode("utf-8"))))

    assert parsed[-2:] == [["x", "y"], ["#", "note: no chart data points were available"]]
    assert payload.decode("utf-8").startswith("#,chart: Empty chart\n")


def test_chart_csv_escapes_values_containing_commas(helpers) -> None:
    figure = {
        "data": [{"type": "bar", "x": ["City, Hotel"], "y": [1]}],
        "layout": {},
    }
    payload = helpers["_chart_csv"](_figure_json(figure), None, "Geo")
    parsed = list(csv.reader(io.StringIO(payload.decode("utf-8"))))

    assert parsed[-1] == ["City, Hotel", "1"]


# ---------------------------------------------------------------------------
# Captions and filenames
# ---------------------------------------------------------------------------


def test_chart_caption_describes_metric_dimensions_period_and_filters(helpers) -> None:
    caption = helpers["_chart_caption"](
        "Revenue Trends", _line_figure(), {"hotel": "City Hotel"}
    )

    assert "Revenue Trends" in caption
    assert "Metric: total_revenue" in caption
    assert "By: date" in caption
    assert "Period: 2015 months 1-3" in caption
    assert "Filters: hotel=City Hotel" in caption


def test_chart_caption_states_when_no_filters_apply(helpers) -> None:
    caption = helpers["_chart_caption"]("Revenue Trends", {"data": []}, {})

    assert caption == "Revenue Trends · Filters: none (all bookings)"


@pytest.mark.parametrize(
    ("title", "filename"),
    [
        ("Monthly Booking Trends", "monthly_booking_trends.csv"),
        ("A/B Test: Stage 1", "a_b_test_stage_1.csv"),
        ("", "chart.csv"),
    ],
)
def test_chart_filename_is_safe_and_bounded(helpers, title, filename) -> None:
    assert helpers["_chart_filename"](title) == filename
    assert helpers["_chart_widget_slug"](title) == filename[:-4] or filename == "chart.csv"


def test_chart_widget_slug_is_stable(helpers) -> None:
    assert helpers["_chart_widget_slug"]("ADR Distribution") == (
        helpers["_chart_widget_slug"]("ADR Distribution")
    )
    assert helpers["_chart_widget_slug"]("ADR Distribution") != (
        helpers["_chart_widget_slug"]("Revenue Trends")
    )
