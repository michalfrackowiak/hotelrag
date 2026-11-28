"""Streamlit AppTest smoke and real-interaction checks.

The app is rendered through the real Streamlit runtime (no AST/string parsing):
tests change a widget value, rerun and assert the rendered state. The
saved-views section may make one API call on first render; timeouts are shortened
so a missing backend stays well inside AppTest's own run timeout.
"""

from pathlib import Path

import pytest

pytest.importorskip("streamlit")

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # pragma: no cover - older Streamlit builds
    pytest.skip("streamlit.testing.v1.AppTest is unavailable", allow_module_level=True)


def test_frontend_renders_without_exceptions(monkeypatch) -> None:
    app_path = Path(__file__).resolve().parents[1] / "frontend" / "main.py"

    # No backend runs in this test; keep failed API calls well inside AppTest's
    # own run timeout instead of waiting for the production 5s/30s defaults.
    monkeypatch.setenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setenv("FRONTEND_READ_TIMEOUT_SECONDS", "0.1")

    at = AppTest.from_file(str(app_path)).run(timeout=30)

    assert not at.exception, [exc.value for exc in at.exception]
    assert at.title[0].value == "LLM-Powered Booking Analytics & QA System 🛎️🛋️"


def test_apptest_filter_interaction_updates_rendered_state(monkeypatch) -> None:
    """Drive a real widget: change a filter, rerun, assert the new UI state."""
    app_path = Path(__file__).resolve().parents[1] / "frontend" / "main.py"
    monkeypatch.setenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setenv("FRONTEND_READ_TIMEOUT_SECONDS", "0.1")

    at = AppTest.from_file(str(app_path)).run(timeout=30)
    assert not at.exception, [exc.value for exc in at.exception]

    hotel = next(widget for widget in at.text_input if widget.key == "filter_hotel")
    at = hotel.set_value("City Hotel").run(timeout=30)

    assert not at.exception, [exc.value for exc in at.exception]
    assert at.session_state["filter_hotel"] == "City Hotel"
    assert next(widget for widget in at.text_input if widget.key == "filter_hotel").value == (
        "City Hotel"
    )


def test_apptest_keyboard_hint_is_rendered_to_the_user(monkeypatch) -> None:
    """A rendered caption (not source text) explains the keyboard workflow."""
    app_path = Path(__file__).resolve().parents[1] / "frontend" / "main.py"
    monkeypatch.setenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setenv("FRONTEND_READ_TIMEOUT_SECONDS", "0.1")

    at = AppTest.from_file(str(app_path)).run(timeout=30)

    assert not at.exception, [exc.value for exc in at.exception]
    hints = [caption.value for caption in at.caption if "Tab" in caption.value]
    assert hints, "no rendered keyboard hint caption"
    assert any("Enter" in hint and "Shift+Tab" in hint for hint in hints)
