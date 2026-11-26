"""Shared pytest fixtures for the analytics golden tests.

Safe environment values are installed *before* importing any backend module so
the settings validator accepts a non-real password and the RAG/Ollama path stays
disabled. All database reads are patched to return fixture DataFrames. The
frontend directory is also exposed so its Streamlit-free helper module can be
imported directly by the helper and UI smoke tests.
"""

import json
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pandas as pd
import pytest

# setdefault preserves any real value supplied by CI or a developer; these are
# deliberately non-secret test placeholders, never production credentials.
os.environ.setdefault("DATABASE_PASSWORD", "test-only-not-a-real-password")
os.environ.setdefault("RAG_ENABLED", "false")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))
_FRONTEND_DIR = _REPO_ROOT / "frontend"
if str(_FRONTEND_DIR) not in sys.path:
    # Append, never prepend: backend/ is at index 0 and `import main` must
    # resolve to backend/main.py (the API app), not frontend/main.py.
    sys.path.append(str(_FRONTEND_DIR))

import analytics  # noqa: E402  (backend import must follow environment setup)
import cache  # noqa: E402
import sessions  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def clear_session_state() -> Iterator[None]:
    """Prevent chat history from one test leaking into another."""
    sessions.session_store.clear()
    yield
    sessions.session_store.clear()


@pytest.fixture(autouse=True)
def reset_analytics_cache() -> Iterator[None]:
    """Prevent a cached analytics response from one test leaking into another.

    Tests swap the patched dataframe between cases while using the same
    anonymous/no-filter cache key, so the process-wide cache must be cleared
    before and after every test.
    """
    cache.invalidate()
    yield
    cache.invalidate()


@pytest.fixture
def golden_df() -> pd.DataFrame:
    """The hand-crafted 12-row golden booking dataset."""
    return pd.read_csv(FIXTURES_DIR / "golden_bookings.csv")


@pytest.fixture
def empty_df() -> pd.DataFrame:
    """Header-only CSV: no booking rows at all."""
    return pd.read_csv(FIXTURES_DIR / "empty_bookings.csv")


@pytest.fixture
def golden_expected() -> dict:
    """Hand-computed aggregates; tests compare against these literal numbers."""
    with (FIXTURES_DIR / "golden_expected.json").open(encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture
def patch_read_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[pd.DataFrame], pd.DataFrame]:
    """Redirect the exact symbol analytics.py calls to a fixture DataFrame.

    The endpoint never reaches a real database because ``analytics.pd.read_sql``
    is replaced for the duration of the test. A copy is returned because
    ``generate_analytics`` adds a ``total_stay`` column to the frame it receives.
    """

    def _patch(dataframe: pd.DataFrame) -> pd.DataFrame:
        monkeypatch.setattr(
            analytics.pd, "read_sql", lambda *args, **kwargs: dataframe.copy()
        )
        return dataframe

    return _patch
