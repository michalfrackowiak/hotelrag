"""Basic Streamlit smoke test: the frontend renders without exceptions.

Streamlit is a pinned runtime dependency, but it is skipped here when absent so
minimal test environments still work. The app is only rendered and no buttons
are clicked; the saved-views section may make one API call on the first render,
which is handled safely when no backend is running.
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

    at = AppTest.from_file(str(app_path)).run(timeout=15)

    assert not at.exception, [exc.value for exc in at.exception]
    assert at.title[0].value == "LLM-Powered Booking Analytics & QA System 🛎️🛋️"
