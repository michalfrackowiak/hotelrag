"""Wiring checks for the provisional abuse helpers.

These tests drive ``main.app`` in process with no database, model or network:
the QA chain and the stores are replaced with in-memory fakes. They verify that
the helpers shipped in ``abuse.py`` are actually reached from the endpoints.
"""

import json
import logging
import re

import pytest
from fastapi.testclient import TestClient

import abuse
import config
import imports
import main
import rag
import sessions
import views

_API = config.settings.api_prefix


@pytest.fixture(autouse=True)
def reset_request_id():
    """Keep the contextvar-backed audit request id isolated between tests."""
    token = main.request_id_var.set("")
    try:
        yield
    finally:
        main.request_id_var.reset(token)


@pytest.fixture
def client() -> TestClient:
    """In-process client; lifespan is not started, so no services are needed."""
    return TestClient(main.app, raise_server_exceptions=False)


class _UnusedQAChain:
    """Fail loudly if a denied quota request still reaches the model."""

    def invoke(self, inputs: dict) -> dict[str, str]:
        raise AssertionError("qa_chain invoked after quota denial")


def test_quota_denial_short_circuits_ask(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rag, "qa_chain", _UnusedQAChain())
    monkeypatch.setattr(rag, "session_store", sessions.SessionStore())

    quota_calls: list[tuple[str, str, str | None]] = []

    def _deny(prompt, answer="", *, caller=None, client_host=None):
        quota_calls.append((prompt, answer, caller))
        return abuse.QuotaDecision(
            allowed=False,
            estimated_tokens=abuse.estimate_tokens(prompt, answer),
            used=10,
            limit=10,
            reset_at=0.0,
        )

    monkeypatch.setattr(main, "token_quota_decision", _deny)

    question = "What was July revenue?"
    response = client.post(
        f"{_API}/ask", json={"question": question}, headers={"X-User-ID": "quota-user"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "refused"
    assert body["answer"] == abuse.QUOTA_EXCEEDED_DETAIL
    assert body["citations"] == []  # no invented evidence on a denial
    assert len(quota_calls) == 1
    assert quota_calls[0][0] == question
    assert quota_calls[0][1]  # an answer allowance was reserved before generation
    assert quota_calls[0][2] == "quota-user"
    history = rag.session_store.get_history(body["session_id"])
    assert [(message["role"], message["content"]) for message in history] == [
        ("user", question),
        ("ai", abuse.QUOTA_EXCEEDED_DETAIL),
    ]


def test_view_create_emits_allowlisted_audit_event(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(views, "view_store", views.ViewStore())
    caplog.set_level(logging.INFO, logger="audit")

    response = client.post(
        f"{_API}/views",
        json={"name": "Quarterly view"},
        headers={"X-User-ID": "alice"},
    )

    assert response.status_code == 200
    body = response.json()
    records = [record for record in caplog.records if record.name == "audit"]
    assert len(records) == 1
    event = json.loads(records[0].getMessage())
    assert set(event) == {
        "event",
        "timestamp",
        "action",
        "caller_hash",
        "request_id",
        "outcome",
        "target_id",
    }
    assert event["event"] == "audit"
    assert event["action"] == "create"
    assert event["outcome"] == "success"
    assert event["target_id"] == body["id"]
    assert event["request_id"] == response.headers["X-Request-ID"]
    assert event["timestamp"].endswith("Z")
    assert re.fullmatch(r"[0-9a-f]{64}", event["caller_hash"])
    # No payload, raw identity or free text reaches the audit line.
    assert "alice" not in records[0].getMessage()
    assert "Quarterly view" not in records[0].getMessage()


def test_audit_can_be_disabled_for_mutations(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(views, "view_store", views.ViewStore())
    monkeypatch.setattr(config.settings, "audit_log_enabled", False)
    caplog.set_level(logging.INFO, logger="audit")

    response = client.post(f"{_API}/views", json={"name": "No audit"})

    assert response.status_code == 200
    assert [record for record in caplog.records if record.name == "audit"] == []


def test_upload_cap_uses_configured_setting(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The endpoint constant stays at its default; the configured ceiling must
    # still be the effective cap for the upload handler.
    assert imports.MAX_UPLOAD_BYTES > 32
    monkeypatch.setattr(config.settings, "max_upload_bytes", 32)

    response = client.post(
        f"{_API}/imports/preview",
        files={"file": ("big.csv", b"x" * 100, "text/csv")},
    )

    assert response.status_code == 413
    assert response.json()["detail"] == imports.MSG_TOO_LARGE
