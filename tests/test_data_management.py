"""Tests for development-only synthetic data generation and its role gate.

The tests drive ``main.app`` in-process with ``TestClient`` using the same
pattern as ``tests/test_api.py``. ``tests/conftest.py`` installs safe environment
values before backend imports, and the database write plus the notification
thread are replaced by in-process fakes, so no PostgreSQL or Ollama service is
needed. No custom markers are used.
"""

import threading

import pytest
from fastapi.testclient import TestClient

import config
import data_gen
import main
import rag

_API = config.settings.api_prefix
_GENERATE_DATA = f"{_API}/generate-data"
_ERROR_BODY_KEYS = {"detail", "code", "request_id"}
_DISABLED_DETAIL = "Synthetic data generation is disabled"
_DENIED_DETAIL = "Synthetic data generation requires an authorized role"


@pytest.fixture
def client() -> TestClient:
    """Return an in-process HTTP client that inspects 500 responses."""
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def enabled_synthetic(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable the dev flag and replace the database write with a no-op."""
    monkeypatch.setattr(config.settings, "synthetic_data_enabled", True)
    monkeypatch.setattr(config.settings, "mutation_required_role", "administrator")
    monkeypatch.setattr(data_gen.pd.DataFrame, "to_sql", lambda *args, **kwargs: None)


def _assert_error_body(response, detail: str, code: str) -> dict:
    """Assert the unified error contract and return the parsed body."""
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["detail"] == detail
    assert body["code"] == code
    assert isinstance(body["request_id"], str) and len(body["request_id"]) == 32
    return body


# ---------------------------------------------------------------------------
# Disabled-by-default synthetic generator
# ---------------------------------------------------------------------------


def test_disabled_generator_returns_403_before_any_database_write(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _must_not_write(*args, **kwargs):
        raise AssertionError("database write attempted while generation is disabled")

    monkeypatch.setattr(config.settings, "synthetic_data_enabled", False)
    # A distinctive value proves the configured role is never echoed back.
    monkeypatch.setattr(config.settings, "mutation_required_role", "SUPER_SECRET_ROLE")
    monkeypatch.setattr(data_gen.pd.DataFrame, "to_sql", _must_not_write)

    response = client.post(_GENERATE_DATA, headers={"X-User-Role": "SUPER_SECRET_ROLE"})

    assert response.status_code == 403
    _assert_error_body(response, _DISABLED_DETAIL, "forbidden")
    assert "SUPER_SECRET_ROLE" not in response.text
    assert "Traceback" not in response.text


# ---------------------------------------------------------------------------
# Role gate: deny by default
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "role",
    [None, "", "viewer", "analyst", "ADMIN"],
)
def test_enabled_generator_denies_missing_or_wrong_role(
    client: TestClient, enabled_synthetic: None, role: str | None
) -> None:
    headers = {} if role is None else {"X-User-Role": role}

    response = client.post(_GENERATE_DATA, headers=headers)

    assert response.status_code == 403
    _assert_error_body(response, _DENIED_DETAIL, "forbidden")
    # The configured role and other config values are never disclosed.
    assert "administrator" not in response.text
    assert "synthetic_data_enabled" not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "role",
    ["administrator", "Administrator", "ADMINISTRATOR"],
)
def test_enabled_generator_allows_matching_role_case_insensitively(
    client: TestClient, enabled_synthetic: None, role: str
) -> None:
    response = client.post(_GENERATE_DATA, headers={"X-User-Role": role})

    assert response.status_code == 200
    assert response.json() == {"message": "New data record generated successfully."}
    assert response.headers.get("X-Request-ID")


# ---------------------------------------------------------------------------
# No exception text leaked on the authorized path
# ---------------------------------------------------------------------------


def test_enabled_generator_does_not_leak_exception_text(
    client: TestClient,
    enabled_synthetic: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "SUPER_SECRET_DB_PASSWORD_ABCDEFG"

    def _explode(*args, **kwargs):
        raise RuntimeError(f"{secret} / sqlalchemy / traceback")

    monkeypatch.setattr(data_gen.pd.DataFrame, "to_sql", _explode)

    response = client.post(_GENERATE_DATA, headers={"X-User-Role": "administrator"})

    assert response.status_code == 500
    body = _assert_error_body(response, "Internal server error", "internal_error")
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert secret not in response.text
    assert "Traceback" not in response.text
    assert "sqlalchemy" not in response.text


# ---------------------------------------------------------------------------
# Listener and index-rebuild behavior remains intact
# ---------------------------------------------------------------------------


def test_notification_debouncer_still_coalesces_batches() -> None:
    debouncer = data_gen.NotificationDebouncer(debounce_seconds=1.0)

    assert debouncer.seconds_until_flush(now=100.0) is None
    debouncer.add("a", now=100.0)
    debouncer.add("b", now=100.2)
    assert debouncer.flush_due(now=100.5) is None
    assert debouncer.flush_due(now=101.2) == ["a", "b"]
    assert debouncer.flush_due(now=102.0) is None

    debouncer.add("c", now=102.1)
    assert debouncer.flush_pending() == ["c"]
    assert debouncer.flush_pending() is None


def test_notification_batch_still_triggers_exactly_one_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []

    def _record(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(rag, "update_insights", _record)
    monkeypatch.setattr(config.settings, "rag_incremental_updates", True)

    data_gen.apply_notification_batch(["p1", "p2"])

    assert calls == [{"changed_payloads": ["p1", "p2"]}]

    calls.clear()
    monkeypatch.setattr(config.settings, "rag_incremental_updates", False)
    data_gen.apply_notification_batch(["p3"])

    assert calls == [{}]


def test_failed_background_rebuild_does_not_stop_the_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _explode(**kwargs):
        raise RuntimeError("rebuild failed")

    monkeypatch.setattr(rag, "update_insights", _explode)

    # The exception is logged, not propagated into the listener loop.
    data_gen.apply_notification_batch(["p1"])


def test_listener_start_and_stop_helpers_are_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list = []

    class _FakeThread:
        def __init__(self, target, daemon: bool = False) -> None:
            self.target = target
            self.daemon = daemon
            self._alive = True
            self.join_timeout: float | None = None
            started.append(self)

        def start(self) -> None:
            self._alive = True

        def is_alive(self) -> bool:
            return self._alive

        def join(self, timeout: float | None = None) -> None:
            self.join_timeout = timeout
            self._alive = False

    class _ThreadingShim:
        Thread = _FakeThread

    event = threading.Event()
    monkeypatch.setattr(data_gen, "_notification_stop_event", event)
    monkeypatch.setattr(data_gen, "_listener_thread", None)
    monkeypatch.setattr(data_gen, "threading", _ThreadingShim)

    data_gen.start_notification_listener()

    assert len(started) == 1
    assert started[0].target is data_gen.listen_to_notifications
    assert started[0].daemon is True
    assert not event.is_set()

    data_gen.stop_notification_listener()

    assert event.is_set()
    assert started[0].join_timeout == data_gen._LISTENER_JOIN_TIMEOUT_SECONDS
    assert data_gen._listener_thread is None
