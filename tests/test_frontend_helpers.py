"""Unit tests for the Streamlit-free frontend configuration/error helpers.

These tests use only pytest and the standard library: no Streamlit, no network,
and no running API. ``tests/conftest.py`` exposes the ``frontend`` directory on
``sys.path`` so the shared ``api_client`` module imports as a top-level module,
exactly as it does when Streamlit runs ``frontend/main.py``.
"""

from types import SimpleNamespace

import pytest

from api_client import (
    DEFAULT_API_ENDPOINT,
    api_error_message,
    extract_error_detail,
    get_api_endpoint,
    get_request_timeout,
)


def _fake_response(payload, status_code=500):
    """Minimal response stub with only the attributes the helper reads."""
    return SimpleNamespace(status_code=status_code, json=lambda: payload)


# ---------------------------------------------------------------------------
# API endpoint
# ---------------------------------------------------------------------------


def test_get_api_endpoint_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRONTEND_API_ENDPOINT", raising=False)

    assert get_api_endpoint() == DEFAULT_API_ENDPOINT


def test_get_api_endpoint_accepts_custom_absolute_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRONTEND_API_ENDPOINT", "https://api.example.com/api/v1")

    assert get_api_endpoint() == "https://api.example.com/api/v1"


@pytest.mark.parametrize(
    "value", ["not-a-url", "ftp://example.com", "http://", "//example.com/api"]
)
def test_get_api_endpoint_rejects_invalid_url(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("FRONTEND_API_ENDPOINT", value)

    with pytest.raises(ValueError, match="FRONTEND_API_ENDPOINT"):
        get_api_endpoint()


# ---------------------------------------------------------------------------
# Request timeouts
# ---------------------------------------------------------------------------


def test_get_request_timeout_uses_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("FRONTEND_READ_TIMEOUT_SECONDS", raising=False)

    assert get_request_timeout() == (5.0, 30.0)


def test_get_request_timeout_accepts_custom_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("FRONTEND_READ_TIMEOUT_SECONDS", "60")

    assert get_request_timeout() == (2.5, 60.0)


@pytest.mark.parametrize(
    "value", ["", "abc", "nan", "NaN", "inf", "-inf", "0", "-1"]
)
def test_invalid_connect_timeout_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", value)
    monkeypatch.delenv("FRONTEND_READ_TIMEOUT_SECONDS", raising=False)

    assert get_request_timeout() == (5.0, 30.0)


@pytest.mark.parametrize(
    "value", ["", "abc", "nan", "NaN", "inf", "-inf", "0", "-1"]
)
def test_invalid_read_timeout_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.delenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("FRONTEND_READ_TIMEOUT_SECONDS", value)

    assert get_request_timeout() == (5.0, 30.0)


def test_one_invalid_timeout_does_not_discard_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRONTEND_CONNECT_TIMEOUT_SECONDS", "-3")
    monkeypatch.setenv("FRONTEND_READ_TIMEOUT_SECONDS", "12.5")

    assert get_request_timeout() == (5.0, 12.5)


# ---------------------------------------------------------------------------
# Error detail extraction
# ---------------------------------------------------------------------------


def test_extract_error_detail_from_string_detail() -> None:
    assert extract_error_detail({"detail": "Service not initialized"}) == (
        "Service not initialized"
    )


def test_extract_error_detail_from_validation_list() -> None:
    payload = {
        "detail": [
            {"loc": ["body", "question"], "msg": "Field required"},
            {"loc": ["body", "count"], "msg": "Invalid value"},
            {"msg": "Missing location"},
            "plain item",
        ]
    }

    assert extract_error_detail(payload) == (
        "body.question: Field required; body.count: Invalid value; "
        "Missing location; plain item"
    )


def test_extract_error_detail_from_legacy_error_key() -> None:
    assert extract_error_detail({"error": "Legacy failure"}) == "Legacy failure"


@pytest.mark.parametrize("payload", ["plain failure", 42, ["oops"]])
def test_extract_error_detail_from_non_dict_payload(payload) -> None:
    assert extract_error_detail(payload) == str(payload)


@pytest.mark.parametrize("payload", [{}, {"detail": "", "error": ""}, {"detail": []}])
def test_extract_error_detail_without_usable_keys(payload) -> None:
    assert extract_error_detail(payload) == "Unknown error"


# ---------------------------------------------------------------------------
# User-facing API error messages
# ---------------------------------------------------------------------------


def test_api_error_message_includes_code_and_request_id() -> None:
    response = _fake_response(
        {
            "detail": "Internal server error",
            "code": "internal_error",
            "request_id": "0f3a9c",
        }
    )

    assert api_error_message(response) == (
        "Internal server error (code=internal_error, request_id=0f3a9c)"
    )


def test_api_error_message_without_optional_context() -> None:
    assert api_error_message(_fake_response({"detail": "No data found"}, 404)) == (
        "No data found"
    )


def test_api_error_message_falls_back_to_legacy_error() -> None:
    assert api_error_message(_fake_response({"error": "Legacy failure"})) == (
        "Legacy failure"
    )


def test_api_error_message_handles_validation_error_list() -> None:
    response = _fake_response(
        {"detail": [{"loc": ["body", "question"], "msg": "Field required"}]}, 422
    )

    assert api_error_message(response) == "body.question: Field required"


def test_api_error_message_does_not_leak_exception_text() -> None:
    secret = "SUPER_SECRET_CONNECTION_STRING"

    def _bad_json():
        raise ValueError(f"{secret} / traceback details")

    response = SimpleNamespace(status_code=502, json=_bad_json)

    message = api_error_message(response)
    assert message == "HTTP 502"
    assert secret not in message
