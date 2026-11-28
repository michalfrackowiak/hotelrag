"""Hermetic usability checks: i18n behaviour and STATIC accessibility guards.

These frontend checks are source/AST inspections, explicitly named
``test_static_*``: they are guardrails, not proof of runtime accessibility.
Real rendered-UI interaction checks live in ``tests/test_frontend_ui.py`` and
drive the Streamlit AppTest runtime. Only the standard library and pytest's
built-in fixtures are used here; no custom markers are defined.
"""

import ast
import importlib.util
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_I18N_PATH = _REPO_ROOT / "frontend" / "i18n.py"
_MAIN_PATH = _REPO_ROOT / "frontend" / "main.py"

# Widgets whose Streamlit signature accepts ``help``. ``st.chat_input`` is
# intentionally absent: it has no help parameter, so the UI explains its
# keyboard workflow in a visible caption instead.
_WIDGETS_WITH_HELP = frozenset(
    {
        "button",
        "checkbox",
        "download_button",
        "multiselect",
        "number_input",
        "radio",
        "selectbox",
        "slider",
        "text_area",
        "text_input",
    }
)


@pytest.fixture(scope="module")
def i18n():
    """Load the stdlib-only i18n module by path, without Streamlit."""
    spec = importlib.util.spec_from_file_location("ui_i18n_usability", _I18N_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def main_tree() -> ast.Module:
    """Parse the frontend source without importing or running it."""
    return ast.parse(_MAIN_PATH.read_text(encoding="utf-8"))


def _streamlit_calls(tree: ast.Module) -> list[ast.Call]:
    """Return every ``st.<name>(...)`` call found in the parsed tree."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "st"
    ]


# ---------------------------------------------------------------------------
# i18n module
# ---------------------------------------------------------------------------


def test_i18n_uses_only_the_standard_library() -> None:
    tree = ast.parse(_I18N_PATH.read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])

    assert imports <= {"os"}, imports
    assert "streamlit" not in imports


def test_english_is_the_default_language(monkeypatch, i18n) -> None:
    monkeypatch.delenv("UI_LANGUAGE", raising=False)

    assert i18n.get_language() == i18n.DEFAULT_LANGUAGE == "en"
    assert i18n.is_supported() is True
    assert i18n.language_note() == ""
    assert i18n.t("app.title") == "LLM-Powered Booking Analytics & QA System 🛎️🛋️"


def test_unsupported_language_falls_back_with_a_clear_note(monkeypatch, i18n) -> None:
    monkeypatch.setenv("UI_LANGUAGE", "fr")

    assert i18n.get_language() == "fr"
    assert i18n.is_supported() is False
    note = i18n.language_note()
    assert "fr" in note and "not supported" in note and "English" in note
    assert i18n.t("app.title") == "LLM-Powered Booking Analytics & QA System 🛎️🛋️"


def test_language_selection_is_normalized(monkeypatch, i18n) -> None:
    monkeypatch.setenv("UI_LANGUAGE", " EN ")
    assert i18n.get_language() == "en"
    assert i18n.language_note() == ""

    monkeypatch.setenv("UI_LANGUAGE", "   ")
    assert i18n.get_language() == "en"


def test_missing_key_falls_back_to_the_key(monkeypatch, i18n) -> None:
    monkeypatch.delenv("UI_LANGUAGE", raising=False)

    assert i18n.t("does.not.exist") == "does.not.exist"
    assert i18n.t("does.not.exist", name="Ada") == "does.not.exist"
    assert i18n.t(None) == "None"


def test_formatting_and_safe_placeholder_fallback(i18n) -> None:
    assert i18n.t("app.last_updated", timestamp="2026-01-01") == ("Last updated: 2026-01-01")
    assert i18n.t("sources.heading", count=3) == "📚 Sources (3)"
    # Missing or unexpected placeholders return the template, never an exception.
    assert i18n.t("app.last_updated") == "Last updated: {timestamp}"
    assert i18n.t("app.last_updated", wrong="value") == "Last updated: {timestamp}"


# ---------------------------------------------------------------------------
# Static frontend checks
# ---------------------------------------------------------------------------


def test_static_every_translated_frontend_key_is_catalogued(i18n, main_tree) -> None:
    used = {
        node.args[0].value
        for node in ast.walk(main_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "t"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }

    assert used
    assert not used - set(i18n._EN), f"uncatalogued keys: {sorted(used - set(i18n._EN))}"


def test_static_title_uses_the_translated_heading(main_tree) -> None:
    titles = [node for node in _streamlit_calls(main_tree) if node.func.attr == "title"]

    assert titles
    for call in titles:
        assert call.args, "st.title must have a label"
        label = call.args[0]
        assert isinstance(label, ast.Call), "title must resolve through t()"
        assert isinstance(label.func, ast.Name) and label.func.id == "t"
        assert label.args[0].value == "app.title"


def test_static_every_interactive_widget_has_help_text(main_tree) -> None:
    missing = [
        (node.func.attr, node.lineno)
        for node in _streamlit_calls(main_tree)
        if node.func.attr in _WIDGETS_WITH_HELP
        and not any(keyword.arg == "help" for keyword in node.keywords)
    ]

    assert not missing, f"widgets without help text: {missing}"


def test_static_widget_keys_are_unique(main_tree) -> None:
    literal_keys = [
        keyword.value.value
        for node in _streamlit_calls(main_tree)
        for keyword in node.keywords
        if keyword.arg == "key"
        and isinstance(keyword.value, ast.Constant)
        and isinstance(keyword.value.value, str)
    ]

    assert literal_keys
    assert len(literal_keys) == len(set(literal_keys))

    filter_keys = [
        node.value
        for node in main_tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "_FILTER_WIDGET_KEYS"
            for target in node.targets
        )
    ]
    assert filter_keys, "missing _FILTER_WIDGET_KEYS mapping"
    values = list(ast.literal_eval(filter_keys[0]).values())
    assert len(values) == len(set(values))


def test_static_heading_caption_expander_and_keyboard_structure(main_tree, i18n) -> None:
    names = {node.func.attr for node in _streamlit_calls(main_tree)}

    assert {"subheader", "caption", "expander", "chat_input"} <= names
    hint = i18n.t("app.keyboard_hint")
    assert "Tab" in hint and "Enter" in hint
    assert "app.keyboard_hint" in _MAIN_PATH.read_text(encoding="utf-8")


def test_static_empty_and_loading_states_are_catalogued(i18n, main_tree) -> None:
    names = {node.func.attr for node in _streamlit_calls(main_tree)}
    assert {"info", "warning", "error", "success", "spinner"} <= names

    empty_state_keys = (
        "dashboard.no_analytics",
        "chart.no_data",
        "saved.empty",
        "conversations.empty",
        "chat.empty",
        "chat.no_citations",
        "error.timeout",
        "error.unavailable",
        "error.request_failed",
    )
    for key in empty_state_keys:
        assert key in i18n._EN and i18n.t(key), f"missing state message: {key}"


def test_static_status_is_not_conveyed_by_colour_alone(main_tree, i18n) -> None:
    icons = [
        node.value
        for node in main_tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "_STATUS_ICONS" for target in node.targets
        )
    ]

    assert icons
    mapping = ast.literal_eval(icons[0])
    assert set(mapping) == {"refused", "clarification"}
    assert all(mapping.values())
    assert "Status:" in _MAIN_PATH.read_text(encoding="utf-8")
    assert i18n.t("status.refused") and i18n.t("status.clarification")


def test_static_ui_source_never_raises_raw_exceptions(main_tree) -> None:
    assert not [node for node in ast.walk(main_tree) if isinstance(node, ast.Raise)]
    assert not [
        node
        for node in ast.walk(main_tree)
        if isinstance(node, ast.ExceptHandler) and node.type is None
    ]
