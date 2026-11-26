# Usability: layout, accessibility, states and localization

This document describes the Phase 3 "Usability" work in `frontend/main.py`.
It complements [PRESENTATION.md](PRESENTATION.md), which covers chart type,
sorting, accessible tables and CSV downloads. No new runtime dependency was
introduced: localization uses only the Python standard library.

## Responsive layout

The app keeps `layout="wide"` but no widget uses a fixed pixel width. Instead:

- **Sidebar panels.** Related controls are grouped in `st.expander` sections.
  Global filters (plus the "Generate Analytics Report" button) stay open by
  default; Compare, Export, Data Generation, Saved views and Conversations are
  collapsed until needed. Each saved view and conversation is its own nested
  expander. This keeps the first screen short on narrow viewports.
- **Short column groups.** Pairs/triples of closely related controls (month
  from/to, comparison year pairs, comparison month pairs, saved-view and
  conversation actions) use `st.columns(2)`, `st.columns(3)` or
  `st.columns(4)`. Nothing is forced into a single very wide row.
- **KPI strip.** Metrics are emitted in rows of at most four (`st.columns`),
  so 6–8 KPIs wrap into two rows rather than shrinking into unreadable tiles.
- **Charts and chat.** Charts already use `use_container_width=True` plus a
  two-column options row and a responsive text table. Chat uses
  `st.chat_message`/`st.chat_input` and a `st.container()` that reflow with the
  page.

## Accessibility choices

- Every interactive widget has a visible label and `help` text (which Streamlit
  exposes as an accessible description). Widget keys are unique; filter widget
  keys come from the single `_FILTER_WIDGET_KEYS` mapping, and chart/citation
  keys are derived from stable slugs and indices.
- `st.subheader` headings structure the page (dashboard, chat, and each
  sidebar panel); `st.caption` supplies descriptions, chart provenance and the
  keyboard hint. `st.chat_input` has no `help` argument, so its purpose is
  described in a visible caption directly above it.
- Status is never colour-only. `st.success`/`st.error`/`st.info` always contain
  text; refusal and clarification states add an icon (`⛔`, `❓`) plus a text
  status label, and a saved view marked "shared" says so in text.
- Action buttons in each group read left to right in the order they are
  performed (for conversations: Use → Rename → Delete).
- The core flows stay on the same page: select a chart, set filters, generate,
  read the textual table under each chart, then ask a cited question below.

## Keyboard workflow

Streamlit's widgets are keyboard operable; the UI is arranged so a mouse is
not required:

1. **Tab / Shift+Tab** move between the chart selector, filter fields,
   buttons and the chat input. **Enter** activates buttons and confirms
   selections; arrow keys change selectboxes and number inputs.
2. In the sidebar, expand a panel with **Enter/Space** on its header, set
   filters, then activate **Generate Analytics Report**.
3. Move to the dashboard; each chart's options, text table and CSV download
   are reachable in order. The textual table is the screen-reader alternative
   to the graphic (see `PRESENTATION.md`).
4. Move to "Ask a question"; type into the chat input and press **Enter**.
   Citations and the "Inspect rows" controls follow the answer; status, metric,
   period and filters are stated as text.
5. Saved views and conversations can be loaded, renamed, shared and deleted
   from their own expanders using the same Tab/Enter pattern.

The hint is shown both under the page title and above the chat input. A full
WCAG audit is out of scope here; these are the in-app keyboard/text affordances.

## Empty, loading and error states

All states are explicit and use Streamlit primitives rather than raw
exceptions or blank panels:

| Situation | State shown |
|---|---|
| No analytics generated yet | `st.info` pointing to the sidebar generate button |
| No chart data / unreadable figure | `st.info` or `st.warning` naming the affected chart |
| Empty chart table | `st.info`; truncated tables add a `st.caption` |
| No saved views / no conversations / empty chat | `st.info` with the next action |
| Answer without citations | `st.caption` stating that no citations were returned |
| Refusal or clarification | Icon + `Status:` text caption |
| Long request (analytics, compare, export, data generation, answering) | `st.spinner` with a translated label |
| API failure, timeout, connection error, unreadable response or unexpected request error | Safe `st.error`/chat text; no stack traces or secrets |

Request helpers catch `Timeout`, `ConnectionError`, generic `RequestException`
and `ValueError` (bad JSON) and return a safe fallback. Missing chart fields
from an older backend are omitted instead of raising a `KeyError`.

## Localization scope and limits

- `frontend/i18n.py` is standard-library only. It holds an English dictionary
  and `t(key, **kwargs)`.
- `UI_LANGUAGE` is read with `os.getenv` and defaults to `en`. Only `en` is
  bundled: any other value falls back to English **and** shows a visible
  warning (`UI_LANGUAGE='fr' is not supported; showing English instead.`).
  Values are trimmed and lower-cased, so `EN` behaves as `en`.
- A missing key falls back to the key itself; a missing or extra `str.format`
  placeholder returns the template unchanged. `t()` never raises.
- Wired strings cover the main heading/captions, chart, filter, compare,
  export, saved-view, conversation and chat labels, help text, status labels,
  and error/spinner messages. Detailed data-derived strings (metric labels,
  axis titles, provenance captions from the backend, and the pure CSV helpers
  in `main.py`) remain English because they are data, not UI chrome.
- Limits: only English is translated, there is no pluralization/date/number
  locale machinery, and the fallback constants are intentionally simple.
  Translated output still relies on the browser/Streamlit for right-to-left
  layout; no bidirectional locales are bundled.

## Running the UI smoke tests

```bash
# Install runtime + dev dependencies once (see README.md):
pip install -r requirements.lock.txt
pip install -e ".[dev]"

# All usability + helper checks (no Streamlit import in these two files):
py -3 -m pytest tests/test_usability.py tests/test_frontend_helpers.py tests/test_presentation_controls.py

# Full smoke suite (the Streamlit AppTest renders the page; it skips cleanly
# when Streamlit is unavailable):
py -3 -m pytest tests/test_frontend_ui.py

# Or run everything from the repo root:
py -3 -m pytest
```

`tests/test_usability.py` loads `i18n.py` by path and inspects `main.py` with
`ast`; it never imports Streamlit and uses no custom pytest markers. The
AppTest smoke test in `tests/test_frontend_ui.py` asserts the page renders
without exceptions and that the (translated) English title is unchanged.
