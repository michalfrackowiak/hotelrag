"""Tests for privacy-aware feedback capture, linkage, review and deletion.

The router is mounted on a local FastAPI app with the application's own error
handlers, so these tests stay hermetic and independent of when ``main.py``
registers the router. Store semantics are checked directly as well. No database,
Ollama, network, or custom pytest markers are involved.
"""

import re

import pytest
from fastapi import FastAPI
from fastapi import HTTPException as FastAPIHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

import config
import feedback
import main

_API = config.settings.api_prefix
_ERROR_BODY_KEYS = {"detail", "code", "request_id"}
_HEX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_RECORD_KEYS = {
    "id",
    "created_at",
    "session_id_hash",
    "rating",
    "comment",
    "eval_case_id",
    "app_version",
    "dataset_version",
}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> feedback.FeedbackStore:
    """Isolate the store and pin the salt and eval ids for deterministic checks."""
    fresh = feedback.FeedbackStore(max_records=10)
    monkeypatch.setattr(feedback, "feedback_store", fresh)
    monkeypatch.setattr(feedback, "_SESSION_SALT", "test-only-salt")
    monkeypatch.setattr(feedback, "_EVAL_CASE_IDS", {"v1-001", "v1-002"})
    return fresh


@pytest.fixture
def client(store: feedback.FeedbackStore) -> TestClient:
    """Mount the router with the same unified error handlers as the main app."""
    app = FastAPI()
    app.include_router(feedback.router, prefix=_API)
    app.add_exception_handler(StarletteHTTPException, main.http_exception_handler)
    app.add_exception_handler(FastAPIHTTPException, main.http_exception_handler)
    app.add_exception_handler(RequestValidationError, main.validation_exception_handler)
    app.add_exception_handler(Exception, main.unhandled_exception_handler)
    return TestClient(app, raise_server_exceptions=False)


def _create(**overrides: object) -> feedback.FeedbackCreate:
    """Build a valid request model for store-level tests."""
    payload: dict[str, object] = {
        "session_id": "session-123",
        "rating": "helpful",
        "comment": "Clear answer with cited figures.",
    }
    payload.update(overrides)
    return feedback.FeedbackCreate(**payload)


def _submit(client: TestClient, **fields: object):
    """Post one feedback payload through the API."""
    payload: dict[str, object] = {
        "session_id": "session-123",
        "rating": "helpful",
        "comment": "Clear answer",
    }
    payload.update(fields)
    return client.post(f"{_API}/feedback", json=payload)


def _assert_error(response, status: int, code: str) -> dict:
    """Assert the unified error schema and return the parsed body."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == code
    assert isinstance(body["detail"], str) and body["detail"]
    assert _REQUEST_ID_RE.fullmatch(body["request_id"])
    assert "Traceback" not in response.text
    return body


# ---------------------------------------------------------------------------
# Store level
# ---------------------------------------------------------------------------


def test_store_submit_hashes_session_id_and_redacts_pii(
    store: feedback.FeedbackStore,
) -> None:
    comment = "Email jane.doe@example.com or call +1 (555) 123-4567; revenue 240.00 EUR."
    record = store.submit(_create(comment=comment))

    assert set(record) == _RECORD_KEYS
    assert record["session_id_hash"] == feedback.hash_session_id("session-123")
    assert _HEX_ID_RE.fullmatch(str(record["session_id_hash"]))
    assert "session-123" not in str(record)
    assert "jane.doe@example.com" not in str(record["comment"])
    assert "+1 (555) 123-4567" not in str(record["comment"])
    assert feedback.REDACTED_EMAIL in str(record["comment"])
    assert feedback.REDACTED_PHONE in str(record["comment"])
    # Ordinary analytical numbers are not phone numbers and stay readable.
    assert "240.00 EUR" in str(record["comment"])

    internal = next(iter(store._records.values()))
    assert not hasattr(internal, "session_id")
    assert "session-123" not in repr(vars(internal))
    assert "jane.doe@example.com" not in repr(vars(internal))


def test_audit_id_is_hashed_and_never_stored_raw(store: feedback.FeedbackStore) -> None:
    store.submit(_create(), audit_id="alice-reviewer")
    internal = next(iter(store._records.values()))

    assert internal.audit_hash == feedback.hash_session_id("alice-reviewer")
    assert "alice-reviewer" not in repr(vars(internal))


def test_fifo_eviction_keeps_store_bounded() -> None:
    bounded = feedback.FeedbackStore(max_records=2)
    oldest = bounded.submit(_create(session_id="oldest"))
    middle = bounded.submit(_create(session_id="middle"))
    newest = bounded.submit(_create(session_id="newest"))

    retained = {str(item["id"]) for item in bounded.list_review()}
    assert retained == {str(middle["id"]), str(newest["id"])}
    assert str(oldest["id"]) not in retained
    assert bounded.delete(str(oldest["id"])) is False
    assert bounded.summary()["total"] == 2


def test_optional_blank_strings_become_none() -> None:
    model = _create(comment="   ", eval_case_id="  ", app_version="", dataset_version=None)

    assert model.comment is None
    assert model.eval_case_id is None
    assert model.app_version is None
    assert model.dataset_version is None


def test_eval_case_ids_are_loaded_from_the_versioned_set() -> None:
    ids = feedback.load_eval_case_ids()

    assert "v1-001" in ids
    assert "v1-110" in ids
    assert "not-a-real-case" not in ids


# ---------------------------------------------------------------------------
# API level
# ---------------------------------------------------------------------------


def test_valid_submit_returns_record_without_raw_session_id(client: TestClient) -> None:
    response = _submit(
        client,
        rating="not_helpful",
        eval_case_id="v1-001",
        app_version="0.1.0",
        dataset_version="v1",
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == _RECORD_KEYS
    assert body["rating"] == "not_helpful"
    assert body["eval_case_id"] == "v1-001"
    assert body["app_version"] == "0.1.0"
    assert body["dataset_version"] == "v1"
    assert _HEX_ID_RE.fullmatch(body["session_id_hash"])
    assert "session_id" not in body
    assert "session-123" not in response.text


@pytest.mark.parametrize(
    ("field", "value", "marker"),
    [
        ("rating", "definitely-maybe", "definitely-maybe"),
        ("comment", "LEAKME" + "x" * 1001, "LEAKME"),
    ],
)
def test_invalid_fields_return_422_without_echoing_input(
    client: TestClient, field: str, value: object, marker: str
) -> None:
    response = _submit(client, **{field: value})

    body = _assert_error(response, 422, "validation_error")
    assert field in body["detail"]
    assert marker not in response.text


def test_invalid_eval_case_id_returns_safe_400(client: TestClient) -> None:
    marker = "NOT-A-REAL-CASE"

    response = _submit(client, eval_case_id=marker)

    body = _assert_error(response, 400, "bad_request")
    assert body["detail"] == "Invalid evaluation case id"
    assert marker not in response.text
    assert client.get(f"{_API}/feedback/summary").json()["total"] == 0


def test_pii_is_redacted_before_storage_and_review(
    client: TestClient, store: feedback.FeedbackStore
) -> None:
    email = "guest.name@example.com"
    phone = "+1 555 123 4567"
    response = _submit(client, comment=f"Wrong: {email}, call {phone}.")

    assert response.status_code == 200, response.text
    body = response.json()
    assert email not in response.text
    assert phone not in response.text
    assert feedback.REDACTED_EMAIL in body["comment"]
    assert feedback.REDACTED_PHONE in body["comment"]

    review = client.get(f"{_API}/feedback")
    assert review.status_code == 200
    assert email not in review.text
    assert phone not in review.text
    assert all(item["comment"] is not None for item in review.json()["items"])
    assert all("session_id" not in item for item in review.json()["items"])
    assert all(email not in str(item) for item in store._records.values())


def test_review_and_summary_counts_are_privacy_aware(client: TestClient) -> None:
    _submit(client, rating="helpful", comment="Good", eval_case_id="v1-001")
    _submit(client, rating="not_helpful", comment="Wrong figure")
    _submit(client, session_id="session-456", rating=None, comment=None)

    summary = client.get(f"{_API}/feedback/summary")
    assert summary.status_code == 200
    assert summary.json() == {
        "total": 3,
        "helpful": 1,
        "not_helpful": 1,
        "unrated": 1,
        "with_comment": 2,
        "linked_to_eval": 1,
    }

    review = client.get(f"{_API}/feedback")
    assert review.status_code == 200
    body = review.json()
    assert body["count"] == 3
    assert len(body["items"]) == 3
    assert all(set(item) == _RECORD_KEYS for item in body["items"])
    assert all(_HEX_ID_RE.fullmatch(item["session_id_hash"]) for item in body["items"])

    limited = client.get(f"{_API}/feedback", params={"limit": 2})
    assert limited.status_code == 200
    assert limited.json()["count"] == 2
    assert [item["id"] for item in limited.json()["items"]] == [
        item["id"] for item in body["items"][:2]
    ]


def test_redact_and_delete_by_id(client: TestClient) -> None:
    first = _submit(client, rating="not_helpful", comment="Wrong figure")
    second = _submit(client, rating="helpful", comment="Right figure")
    first_id = first.json()["id"]
    second_id = second.json()["id"]

    redacted = client.patch(f"{_API}/feedback/{first_id}/redact")
    assert redacted.status_code == 200, redacted.text
    assert redacted.json()["comment"] is None
    assert redacted.json()["rating"] == "not_helpful"
    assert redacted.json()["eval_case_id"] is None

    items = {item["id"]: item for item in client.get(f"{_API}/feedback").json()["items"]}
    assert items[first_id]["comment"] is None
    assert items[second_id]["comment"] == "Right figure"
    assert client.get(f"{_API}/feedback/summary").json()["with_comment"] == 1

    deleted = client.delete(f"{_API}/feedback/{first_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}

    missing = client.delete(f"{_API}/feedback/{first_id}")
    body = _assert_error(missing, 404, "not_found")
    assert body["detail"] == "Feedback not found"
    assert client.patch(f"{_API}/feedback/{first_id}/redact").status_code == 404


def test_other_audit_key_cannot_delete_or_redact(client: TestClient) -> None:
    submitted = _submit(client)
    feedback_id = submitted.json()["id"]

    for method in ("delete", "patch"):
        url = f"{_API}/feedback/{feedback_id}"
        response = (
            client.delete(url, headers={"X-User-ID": "bob"})
            if method == "delete"
            else client.patch(f"{url}/redact", headers={"X-User-ID": "bob"})
        )
        body = _assert_error(response, 404, "not_found")
        assert body["detail"] == "Feedback not found"
        assert "bob" not in response.text
        assert "anonymous" not in response.text

    assert client.delete(f"{_API}/feedback/{feedback_id}").json() == {"deleted": True}


def test_unexpected_store_failure_returns_generic_500(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "SUPER_SECRET_FEEDBACK_EXCEPTION_12345"

    def _explode(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(feedback.feedback_store, "submit", _explode)

    response = _submit(client)

    body = _assert_error(response, 500, "internal_error")
    assert body["detail"] == "Internal server error"
    assert secret not in response.text
