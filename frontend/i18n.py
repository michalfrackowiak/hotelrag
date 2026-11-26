"""Standard-library-only localization helpers for the Streamlit frontend.

Only English is bundled in this release. ``UI_LANGUAGE`` selects the requested
language; any unsupported value falls back to English and produces a visible
note (see :func:`language_note`) instead of failing silently. Missing message
keys fall back to the key itself, which makes untranslated strings obvious
without ever breaking the UI at runtime.

No third-party packages, Streamlit runtime, or network access are used here, so
the module can be imported and tested in isolation.
"""

import os

DEFAULT_LANGUAGE = "en"
SUPPORTED_LANGUAGES = ("en",)

# English is the source catalogue: every key resolved through ``t`` lives here
# so translators have one reviewable list and a missing key is easy to spot.
_EN = {
    # App shell and navigation
    "app.title": "LLM-Powered Booking Analytics & QA System 🛎️🛋️",
    "app.last_updated": "Last updated: {timestamp}",
    "app.keyboard_hint": (
        "Keyboard: Tab / Shift+Tab move between controls; Enter activates "
        "buttons and confirms selections."
    ),
    "nav.dashboard": "📊 Analytics Dashboard",
    # Chart selection and global filters
    "chart.choose": "Choose Your Chart",
    "chart.choose.help": "Pick one view or 'All Charts' to display every dashboard chart.",
    "filter.heading": "🎛️ Global filters",
    "filter.caption": "Applied to analytics, comparisons, exports and saved views.",
    "filter.hotel": "Hotel",
    "filter.hotel.help": "Exact, case-sensitive hotel name. Blank means any hotel.",
    "filter.country": "Country",
    "filter.country.help": "Exact, case-sensitive country code. Blank means any country.",
    "filter.segment": "Market segment",
    "filter.segment.help": "Exact, case-sensitive segment (e.g. Direct, Corporate).",
    "filter.cancellation": "Cancellation",
    "filter.cancellation.help": "Any, not cancelled (0), or cancelled (1).",
    "filter.year": "Arrival year",
    "filter.year.help": "Four-digit year, e.g. 2015. Blank means any year.",
    "filter.date_from": "Arrival date from (YYYY-MM-DD)",
    "filter.date_from.help": (
        "Inclusive start; day is ignored because data is monthly. YYYY-MM is accepted."
    ),
    "filter.date_to": "Arrival date to (YYYY-MM-DD)",
    "filter.date_to.help": (
        "Inclusive end; day is ignored because data is monthly. YYYY-MM is accepted."
    ),
    "filter.month_from": "Month from",
    "filter.month_from.help": "Earliest arrival month, or Any for no lower bound.",
    "filter.month_to": "Month to",
    "filter.month_to.help": "Latest arrival month, or Any for no upper bound.",
    "filter.dataset_version": "Dataset version",
    "filter.dataset_version.help": "Exact row version, e.g. dev or v2. Blank means any version.",
    "action.generate": "✨ Generate Analytics Report",
    "action.generate.help": "Request fresh analytics for the active filters.",
    # Comparison controls
    "compare.heading": "🔍 Compare",
    "compare.metric": "Metric",
    "compare.metric.help": "The metric whose change is being compared.",
    "compare.kind": "Comparison",
    "compare.kind.help": "Year-over-year, period-over-period, or a group comparison.",
    "compare.year": "Year",
    "compare.year.help": "Comparison year.",
    "compare.baseline_year": "Baseline year",
    "compare.baseline_year.help": "Year to compare against.",
    "compare.month": "Month",
    "compare.month.help": "Comparison month (1-12).",
    "compare.baseline_month": "Baseline month",
    "compare.baseline_month.help": "Month to compare against (1-12).",
    "action.compare": "Run comparison",
    "action.compare.help": "Calculate the selected comparison using the active filters.",
    "comparison.heading": "Comparison",
    "comparison.unavailable": "Comparison unavailable: {message}",
    # Export controls
    "export.heading": "📤 Export",
    "export.format": "Format",
    "export.format.help": "CSV table or an HTML report.",
    "export.include_charts": "Include chart tables (HTML only)",
    "export.include_charts.help": "Add the accessible chart tables to an HTML report.",
    "action.export_prepare": "⬇️ Prepare export",
    "action.export_prepare.help": "Build a downloadable report using the active filters.",
    "export.download": "Download filtered report",
    "export.download.help": "Save the prepared export to your device.",
    # Development data generation
    "data.heading": "🛠️ Data Generation",
    "action.generate_data": "🔥 Create New Booking Record",
    "action.generate_data.help": "Development only: add one synthetic booking row.",
    # Saved views
    "saved.heading": "💾 Saved views",
    "saved.caption": "Provisional identity via X-User-ID; not yet authenticated.",
    "saved.user_id": "User ID",
    "saved.user_id.help": "Prototype ownership key only; real sign-in will replace it.",
    "saved.refresh": "🔄 Refresh views",
    "saved.refresh.help": "Reload the list of saved views from the server.",
    "saved.name": "View name",
    "saved.name.help": "Name for the current filter and chart selection.",
    "saved.save": "💾 Save current view",
    "saved.save.help": "Store the active filters and chart as a named view.",
    "saved.empty": "No saved views yet. Save the current filters to create one.",
    "saved.load": "Load",
    "saved.load.help": "Apply this saved view's chart and filters.",
    "saved.duplicate": "Duplicate",
    "saved.duplicate.help": "Create a separate copy of this view.",
    "saved.share": "Share",
    "saved.unshare": "Unshare",
    "saved.share.help": "Toggle whether other users can see this view.",
    "saved.delete": "Delete",
    "saved.delete.help": "Permanently remove this saved view.",
    # Conversations
    "conversations.heading": "💬 Conversations",
    "conversations.caption": "Provisional identity via X-User-ID; not yet authenticated.",
    "conversations.user_id": "User ID (conversations)",
    "conversations.user_id.help": "Prototype ownership key only; real sign-in will replace it.",
    "conversations.new": "🆕 New conversation",
    "conversations.new.help": "Start a fresh, isolated chat session.",
    "conversations.refresh": "🔄 Refresh conversations",
    "conversations.refresh.help": "Reload your conversation list from the server.",
    "conversations.clear": "🗑️ Delete all conversations",
    "conversations.clear.help": "Permanently delete every conversation you own.",
    "conversations.empty": "No conversations yet. Start a new one above.",
    "conversations.use": "Use",
    "conversations.use.help": "Switch the chat to this conversation.",
    "conversations.rename": "Rename",
    "conversations.rename.help": "Save the new title for this conversation.",
    "conversations.title": "Title",
    "conversations.title.help": "New display title for this conversation.",
    "conversations.delete": "Delete",
    "conversations.delete.help": "Permanently remove this conversation.",
    # Dashboard and charts
    "dashboard.heading": "📈 Analytics overview",
    "dashboard.active_filters": "#### 🔎 Active filters",
    "dashboard.no_filters": "None — all bookings are shown.",
    "dashboard.no_analytics": (
        "No analytics loaded yet. Choose filters in the sidebar and select "
        "“✨ Generate Analytics Report” to populate the dashboard."
    ),
    "chart.type": "Chart type",
    "chart.type.help": "Converts the existing trace in the browser; no new analytics request.",
    "chart.sort": "Sort data",
    "chart.sort.help": "Reorders plotted x/y values; missing values stay last.",
    "chart.display_caption": "Display options apply to this chart only.",
    "chart.download": "⬇️ Download chart data (CSV)",
    "chart.download.help": "Download the displayed table with its provenance metadata.",
    "chart.no_data": "No data points are available for this chart.",
    "chart.truncated": "Table and CSV show the first 50 data points only.",
    "chart.unreadable": "**{title}**: chart data could not be read.",
    "chart.undisplayable": (
        "**{title}**: this chart cannot be displayed with the selected settings."
    ),
    "chart.unavailable": "No chart data is available for “{title}”.",
    # Chat workflow
    "chat.heading": "💬 Ask a question",
    "chat.new": "🆕 New chat",
    "chat.new.help": "Start a fresh chat session and clear the current history.",
    "chat.placeholder": "Ask about bookings...",
    "chat.empty": "No messages yet. Type a question below to start.",
    "chat.no_citations": "No citations were returned for this answer.",
    "sources.heading": "📚 Sources ({count})",
    "sources.inspect": "🔍 Inspect rows",
    "sources.inspect.help": "Show a small sample of the rows behind this citation.",
    "sources.hide": "Hide rows",
    "sources.hide.help": "Close the row inspector for this citation.",
    # Spinners, successes and safe errors
    "spinner.analytics": "Generating analytics...",
    "spinner.compare": "Comparing...",
    "spinner.export": "Preparing export...",
    "spinner.data": "Generating new record...",
    "spinner.ask": "Finding an evidence-backed answer...",
    "success.analytics": "Analytics generated successfully!",
    "success.compare": "Comparison ready.",
    "success.export": "Report ready. Use the download button below.",
    "error.api": "Error: {detail}",
    "error.timeout": "Backend request timed out. Please try again.",
    "error.unavailable": "Backend service unavailable. Please check server status.",
    "error.request_failed": "Request failed. Please try again.",
    "error.compare_failed": "Comparison request failed. Please try again.",
    "error.export_failed": "Export request failed. Please try again.",
    "error.response_unreadable": "The backend response could not be read. Please try again.",
    "status.refused": "no supporting analytics were found for this question",
    "status.clarification": (
        "please specify a metric and/or period to get an evidence-backed answer"
    ),
    # Language selection
    "app.language_note": (
        "UI_LANGUAGE='{language}' is not supported; showing English instead."
    ),
}

_MESSAGES = {"en": _EN}


def get_language():
    """Return the normalized ``UI_LANGUAGE`` value, defaulting to ``en``."""
    raw = os.getenv("UI_LANGUAGE", DEFAULT_LANGUAGE)
    if not isinstance(raw, str):
        return DEFAULT_LANGUAGE
    return raw.strip().lower() or DEFAULT_LANGUAGE


def is_supported(language=None):
    """Return whether the requested language has a bundled catalogue."""
    requested = get_language() if language is None else str(language).strip().lower()
    return requested in SUPPORTED_LANGUAGES


def language_note(language=None):
    """Return a visible note for an unsupported language, or ``""`` when supported."""
    requested = get_language() if language is None else str(language).strip().lower()
    if requested in SUPPORTED_LANGUAGES:
        return ""
    return t("app.language_note", language=requested)


def t(key, **kwargs):
    """Translate ``key`` for the selected language with non-throwing fallbacks.

    Resolution order: the selected language catalogue, then English, then the
    key itself. ``str.format`` errors also return the raw template, so a missing
    or extra placeholder can never raise inside the UI.
    """
    if not isinstance(key, str):
        return str(key)
    catalogue = _MESSAGES.get(get_language(), _EN)
    template = catalogue.get(key, _EN.get(key, key))
    if not isinstance(template, str) or not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError, ValueError, TypeError):
        return template
