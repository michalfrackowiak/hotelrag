"""Fixtures for PostgreSQL-backed integration tests.

The safe environment setup mirrors ``tests/conftest.py`` and runs before any
backend module is imported, so settings validation accepts a non-real password
and the Ollama/RAG path stays disabled during collection. The database URL for
these tests comes **only** from ``TEST_DATABASE_URL``; the application's
``DATABASE_URL`` is never used here.

When ``TEST_DATABASE_URL`` is unset the tests are skipped (a plain local run
stays hermetic). When it **is** set, an unreachable database or a bad URL is a
hard failure: CI must never go green with zero database assertions. Error and
skip messages never include the URL or any credential.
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

_SKIP_REASON = "TEST_DATABASE_URL is not set; skipping PostgreSQL-backed integration test"
_FAIL_REASON = (
    "TEST_DATABASE_URL is set but the test database is unreachable or invalid; "
    "failing rather than silently skipping (connection details omitted)"
)
_ZERO_ASSERTIONS_REASON = (
    "TEST_DATABASE_URL is set but fewer than {expected} integration tests were collected; "
    "refusing to report a green database job with no assertions"
)
_SKIPPED_ASSERTIONS_REASON = (
    "TEST_DATABASE_URL is set but {count} integration test(s) were skipped; "
    "refusing to report a green database job without executing every assertion"
)

# Two schema/constraint tests, one mocked-RAG test and one Alembic up/down test.
# This is a floor, not an exact count: new integration tests only strengthen it.
_MIN_INTEGRATION_TESTS = 4

_INTEGRATION_NODEIDS: set[str] = set()
_SKIPPED_INTEGRATION: list[str] = []
_COLLECTION_SHORTFALL = ""


def _database_requested() -> bool:
    return bool(os.environ.get("TEST_DATABASE_URL", "").strip())


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Fail if a configured database run would collect no integration tests."""
    if not _database_requested():
        return
    _INTEGRATION_NODEIDS.clear()
    _INTEGRATION_NODEIDS.update(item.nodeid for item in items if "integration" in item.keywords)
    global _COLLECTION_SHORTFALL
    collected = len(_INTEGRATION_NODEIDS)
    if collected < _MIN_INTEGRATION_TESTS:
        # Fail at session finish rather than raising here: pytest.fail inside a
        # collection hook would surface as an internal error, not a test result.
        _COLLECTION_SHORTFALL = _ZERO_ASSERTIONS_REASON.format(expected=_MIN_INTEGRATION_TESTS)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Record any integration test that tries to skip while a DB is configured."""
    if (
        _database_requested()
        and report.nodeid in _INTEGRATION_NODEIDS
        and report.outcome == "skipped"
        and report.when in {"setup", "call"}
    ):
        _SKIPPED_INTEGRATION.append(report.nodeid)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Turn configured-but-skipped database tests into a failing CI job."""
    if _COLLECTION_SHORTFALL:
        print(_COLLECTION_SHORTFALL, file=sys.stderr)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if _SKIPPED_INTEGRATION:
        print(
            _SKIPPED_ASSERTIONS_REASON.format(count=len(_SKIPPED_INTEGRATION)),
            file=sys.stderr,
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def test_engine():
    """Yield a clean database engine built from ``TEST_DATABASE_URL``.

    Tables are created from the real SQLAlchemy metadata before the test and
    dropped afterwards. A short connect timeout keeps an unavailable database
    from stalling an otherwise passing CI run. A connection failure is a test
    failure whenever the URL was explicitly configured.
    """
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        pytest.skip(_SKIP_REASON, allow_module_level=False)

    engine = None
    connection_failed = False
    try:
        url = make_url(raw_url)
        connect_args = {"connect_timeout": 5} if url.get_backend_name() == "postgresql" else {}
        engine = create_engine(url, connect_args=connect_args)
        # Fail fast instead of letting every query hang later.
        with engine.connect():
            pass
    except Exception:
        connection_failed = True
    if connection_failed:
        # Report OUTSIDE the except block so pytest does not chain the original
        # driver error, whose repr can contain the DSN and password. No URL,
        # exception text or credential reaches the test report.
        if engine is not None:
            engine.dispose()
        pytest.fail(_FAIL_REASON)

    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
