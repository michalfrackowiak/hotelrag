"""Fixtures for PostgreSQL-backed integration tests.

The safe environment setup mirrors ``tests/conftest.py`` and runs before any
backend module is imported, so settings validation accepts a non-real password
and the Ollama/RAG path stays disabled during collection. The database URL for
these tests comes **only** from ``TEST_DATABASE_URL``; the application's
``DATABASE_URL`` is never used here. When that variable is unset or the server
is unreachable, the fixture skips the test so a plain CI run still passes.
"""

import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

# setdefault preserves values supplied by CI or a developer. These are
# deliberately non-secret placeholders, never production credentials.
os.environ.setdefault("DATABASE_PASSWORD", "test-only-not-a-real-password")
os.environ.setdefault("RAG_ENABLED", "false")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from models import Base  # noqa: E402  (backend import must follow environment setup)

_SKIP_REASON = (
    "TEST_DATABASE_URL is unset or the test database is unreachable; "
    "skipping PostgreSQL-backed integration test"
)


@pytest.fixture
def test_engine():
    """Yield a clean database engine built from ``TEST_DATABASE_URL``.

    Tables are created from the real SQLAlchemy metadata before the test and
    dropped afterwards. A short connect timeout keeps an unavailable database
    from stalling an otherwise passing CI run.
    """
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        pytest.skip(_SKIP_REASON, allow_module_level=False)

    engine = None
    try:
        url = make_url(raw_url)
        connect_args = (
            {"connect_timeout": 5} if url.get_backend_name() == "postgresql" else {}
        )
        engine = create_engine(url, connect_args=connect_args)
        # Fail fast (and skip) instead of letting every query hang later.
        with engine.connect():
            pass
    except Exception:
        # Do not include the exception text: it may contain a connection URL
        # or password. The reason string alone is enough to explain the skip.
        if engine is not None:
            engine.dispose()
        pytest.skip(_SKIP_REASON, allow_module_level=False)

    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
