# Presentation controls

The dashboard's presentation controls are **frontend-only**: they operate on the
Plotly figure JSON already returned by `POST /analytics`. No metric is
recalculated, no backend response key changes, and no extra request is issued
when a control changes. The helper functions in `frontend/main.py` use only the
Python standard library (`json`, `csv`, `io`), so they can be unit-tested
without Streamlit or Plotly.

## Controls

Controls appear at the top of every chart and are remembered **per chart title**
in `st.session_state["chart_presentation"]`. A choice made on one chart is not
applied to another, and it survives switching between a single chart and
"All Charts".

| Control | Options | Effect |
|---|---|---|
| Chart type | `Original`, `Line`, `Bar` | Rewrites each trace's `type` in the figure data. `Line` sets `scatter` + `lines+markers`; `Bar` sets `bar`. `Original` leaves the backend figure untouched. Trace-only properties that belong to the other kind (for example `mode` on a bar) are removed so Plotly rehydrates the figure without invalid-property errors. |
| Sort data | `None`, `X ascending`, `X descending`, `Y ascending`, `Y descending` | Reorders the plotted `x`/`y` values (and any aligned `text`/`customdata`/`hovertext` arrays). `None` keeps the backend order. `None` (missing) axis values always sort last, including for descending order. |

Only x/y traces of type `scatter` or `bar` are convertible. The ADR distribution
is a `box` trace of raw booking values; its type control is effectively a no-op
so the distribution is never misrepresented as a bar or line chart. Sorting
still applies to it because its x/y arrays remain usable.

The active global filters are shown once above the dashboard and again in each
chart's text caption, so the filtered scope stays visible alongside the chart.

## Accessible summary table

Every chart is followed by a textual table that carries the same plotted values
as the graphic:

- Single-series charts use the axis titles from the figure layout as column
  labels (for example `Date` and `Total Revenue (€)`).
- Multi-series figures that share an x axis get one column per trace, labelled
  from the trace name (for example the two stay-duration components).
- Traces with different x values (the ADR box plot, one trace per hotel type)
  are flattened into `x` / `Series` / `y` columns, so the hotel category carried
  only by colour in the chart is available as text.
- A `st.caption` above the table names the chart, metric, dimensions, period and
  active filters (or explicitly states that no filters are applied). This is a
  keyboard- and screen-reader-friendly alternative to interpreting colour or
  shape, and it uses the same provenance that the backend attaches to
  `layout.meta`.

States are explicit: before analytics are generated the dashboard says so and
points to the sidebar button; unreadable chart JSON produces a warning; a chart
with no data points shows an informational message instead of an empty grid.
Loading continues to use the existing `st.spinner` on generation.

## Chart data download

Each chart has a `⬇️ Download chart data (CSV)` `st.download_button`. It serves
the **currently displayed** view: the chosen chart type does not change the
values, but the selected sort and the 50-row table cap do. The filename is a
lower-case, input-independent slug of the chart title plus `.csv`, and the MIME
type is `text/csv`.

The file is UTF-8 and has three parts:

1. Metadata rows whose first cell is `#` (the same convention as
   `docs/EXPORT.md`). Consumers should skip them before reading the header.
   Each is `#,<key>: <value>`. Keys: `chart`, `metrics`, `dimensions`, `period`,
   `filters`, `dataset_version`, `source`, `generated_at`, `app_version`, and
   optionally a `note` when the table was truncated or empty.
2. A header row with the same meaningful column labels as the accessible table.
3. The plotted x/y values, one row per point, in display order.

`filters` is a JSON object: the active global filters if any are set, otherwise
the `layout.meta.filters` object embedded in the chart by the backend. Metrics,
dimensions, period, dataset version, source, generation time and app version come
from that same `layout.meta` provenance block, so a downloaded chart can be
traced to the analytical view it came from. No guest-identifying fields are
included.

## Known limitations

- Type conversion and sorting mutate the browser-side figure only; they are not
  persisted to saved views and do not change `/analytics` or `/export` output.
- Sorting a multi-series figure uses the first trace's axis values as the sort
  reference; all traces are reordered by the same permutation so series stay
  aligned.
- Tables and CSV downloads are capped at 50 points per chart. Use the full
  filtered report from the sidebar `Export` panel for row-level data.
- Per-point marker aesthetics other than `text`, `customdata` and `hovertext`
  are not reordered with the values.
- "Original" is the only meaningful choice for non-x/y trace kinds; the ADR box
  plot's type control has no effect by design.
- Rehydrating a heavily customised figure with an unusual trace type after
  conversion may fail; in that case the UI warns and still shows the table and
  download link.
- Accessibility here is a text alternative and clearer empty/loading states. It
  does not replace a full WCAG audit or the separate usability roadmap item.
