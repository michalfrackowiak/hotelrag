"""API-level regression tests for the FastAPI application.

The tests drive ``main.app`` in-process with Starlette's ``TestClient``. The
shared ``tests/conftest.py`` installs safe environment values before any backend
module is imported, so no PostgreSQL or Ollama service is needed. Database
reads, the engine, and RAG state are patched locally. ``raise_server_exceptions``
is disabled so the application's own 500 handler produces an inspectable body.
"""

import json
import re

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import analytics
import config
import data_gen
import health
import main
import rag

_API = config.settings.api_prefix
_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_ERROR_BODY_KEYS = {"detail", "code", "request_id"}
_CHART_KEYS = {
    "revenue_trend",
    "cancellation_rate",
    "geographical_dist",
    "lead_time_dist",
    "adr_distribution",
    "stay_duration",
    "monthly_trends",
}


def _assert_valid_request_id(value: str | None) -> None:
    """Assert a value is a uuid4 hex id, as minted by the request-id middleware."""
    assert value is not None
    assert _REQUEST_ID_RE.fullmatch(value), value


class _BrokenEngine:
    """Engine stub whose connect() fails like an unreachable database."""

    def connect(self):
        raise RuntimeError("connection refused: password=super-secret-db-password")


class _HealthyConnection:
    """Minimal connection context manager accepted by the readiness probe."""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, statement):
        return None


class _HealthyEngine:
    """Engine stub whose connect() succeeds for readiness tests."""

    def connect(self):
        return _HealthyConnection()


@pytest.fixture(autouse=True)
def clear_request_state():
    """Reset the request-id contextvar after each test (sessions reset in conftest)."""
    token = main.request_id_var.set("")
    try:
        yield
    finally:
        main.request_id_var.reset(token)


@pytest.fixture
def client() -> TestClient:
    """Return an in-process HTTP client that inspects 500 responses."""
    return TestClient(main.app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "echo_marker"),
    [
        pytest.param({}, None, id="missing-question"),
        pytest.param({"question": ""}, "", id="empty-question"),
        pytest.param({"question": "   \t\n  "}, "   \t\n  ", id="whitespace-question"),
        pytest.param(
            {"question": "LEAKME" + "x" * 1001},
            "LEAKME" + "x" * 1001,
            id="over-1000-chars",
        ),
    ],
)
def test_invalid_ask_payload_returns_unified_422_without_echoing_input(
    client: TestClient, payload: dict, echo_marker: str | None
) -> None:
    response = client.post(f"{_API}/ask", json=payload)

    assert response.status_code == 422
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "validation_error"
    assert isinstance(body["detail"], str) and "question" in body["detail"]
    _assert_valid_request_id(body["request_id"])
    assert response.headers["X-Request-ID"] == body["request_id"]
    if echo_marker:
        assert echo_marker not in response.text


# ---------------------------------------------------------------------------
# Chat initialization
# ---------------------------------------------------------------------------


def test_ask_returns_503_when_qa_chain_is_not_initialized(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rag, "qa_chain", None)

    response = client.post(f"{_API}/ask", json={"question": "What was July revenue?"})

    assert response.status_code == 503
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "service_unavailable"
    assert body["detail"] == "Service not initialized"
    _assert_valid_request_id(body["request_id"])
    assert "Traceback" not in response.text
    assert "NoneType" not in response.text


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------


def test_analytics_returns_all_seven_charts_for_golden_data(
    client: TestClient, patch_read_sql, golden_df: pd.DataFrame
) -> None:
    patch_read_sql(golden_df)

    response = client.post(f"{_API}/analytics")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == _CHART_KEYS | {"kpi_summary"}
    for name in _CHART_KEYS:
        assert isinstance(body[name], str), name
        assert "data" in json.loads(body[name]), name


def test_analytics_returns_404_for_empty_dataset(
    client: TestClient, patch_read_sql, empty_df: pd.DataFrame
) -> None:
    patch_read_sql(empty_df)

    response = client.post(f"{_API}/analytics")

    assert response.status_code == 404
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "not_found"
    assert body["detail"] == "No data found"
    _assert_valid_request_id(body["request_id"])


def test_analytics_returns_generic_500_when_database_read_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "SUPER_SECRET_CONNECTION_STRING_12345"

    def _explode(*args, **kwargs):
        raise RuntimeError(f"{secret} / sqlalchemy / traceback")

    monkeypatch.setattr(analytics.pd, "read_sql", _explode)

    response = client.post(f"{_API}/analytics")

    assert response.status_code == 500
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["detail"] == "Internal server error"
    assert body["code"] == "internal_error"
    _assert_valid_request_id(body["request_id"])
    assert secret not in response.text
    assert "Traceback" not in response.text
    assert "sqlalchemy" not in response.text


# ---------------------------------------------------------------------------
# Health and readiness
# ---------------------------------------------------------------------------


def test_liveness_is_ok_even_when_database_is_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "engine", _BrokenEngine())

    response = client.get(f"{_API}/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/health", "/health/ready"])
def test_readiness_is_not_ready_when_database_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(health, "engine", _BrokenEngine())
    monkeypatch.setattr(health.rag, "is_ready", lambda: False)

    response = client.get(f"{_API}{path}")

    assert response.status_code == 503
    body = response.json()
    assert set(body) == {"status", "dependencies"}
    assert body["status"] == "not ready"
    assert body["dependencies"] == {
        "database": "not available",
        "vector_store": "not initialized",
        "qa_chain": "not initialized",
    }
    assert "password" not in response.text.lower()
    assert "Traceback" not in response.text


@pytest.mark.parametrize("path", ["/health", "/health/ready"])
def test_readiness_is_not_ready_when_rag_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(health, "engine", _HealthyEngine())
    monkeypatch.setattr(health.rag, "is_ready", lambda: False)

    response = client.get(f"{_API}{path}")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not ready"
    assert body["dependencies"] == {
        "database": "connected",
        "vector_store": "not initialized",
        "qa_chain": "not initialized",
    }
    assert "Traceback" not in response.text


@pytest.mark.parametrize("path", ["/health", "/health/ready"])
def test_readiness_is_ready_when_database_and_rag_available(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(health, "engine", _HealthyEngine())
    monkeypatch.setattr(health.rag, "is_ready", lambda: True)

    response = client.get(f"{_API}{path}")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "dependencies": {
            "database": "connected",
            "vector_store": "initialized",
            "qa_chain": "initialized",
        },
    }


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def test_request_id_header_and_body_id_match_on_success_and_error(
    client: TestClient,
) -> None:
    success = client.get(f"{_API}/health/live")

    assert success.status_code == 200
    _assert_valid_request_id(success.headers.get("X-Request-ID"))

    error = client.post(f"{_API}/ask", json={})

    assert error.status_code == 422
    error_body = error.json()
    _assert_valid_request_id(error_body["request_id"])
    assert error.headers["X-Request-ID"] == error_body["request_id"]


def test_unhandled_route_error_returns_generic_500_without_leaking_exception(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "SUPER_SECRET_DB_PASSWORD_ABCDEFG"

    def _explode(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(data_gen.pd.DataFrame, "to_sql", _explode)
    # The synthetic generator is deny-by-default; enable it and supply the
    # provisional admin role so this test reaches the error-handling path.
    monkeypatch.setattr(config.settings, "synthetic_data_enabled", True)

    response = client.post(
        f"{_API}/generate-data",
        headers={"X-User-Role": config.settings.mutation_required_role},
    )

    assert response.status_code == 500
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["detail"] == "Internal server error"
    assert body["code"] == "internal_error"
    _assert_valid_request_id(body["request_id"])
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert secret not in response.text
    assert "Traceback" not in response.text


def test_ask_returns_503_when_rag_index_is_not_ready(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A damaged index at runtime gates /ask even though the chain exists."""
    monkeypatch.setattr(config.settings, "rag_enabled", True)
    monkeypatch.setattr(rag, "qa_chain", object())
    monkeypatch.setattr(rag, "vector_store", object())
    monkeypatch.setattr(rag, "is_ready", lambda: False)

    response = client.post(f"{_API}/ask", json={"question": "What was July revenue?"})

    assert response.status_code == 503
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "service_unavailable"
    assert body["detail"] == "Service not ready"
    _assert_valid_request_id(body["request_id"])
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert "Traceback" not in response.text


def test_oversized_payload_returns_unified_413_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "max_request_body_bytes", 64)
    oversized = "LARGEPAYLOAD" + "x" * 1000

    response = client.post(f"{_API}/ask", json={"question": oversized})

    assert response.status_code == 413
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "payload_too_large"
    assert body["detail"] == "Request payload too large"
    _assert_valid_request_id(body["request_id"])
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert oversized not in response.text
