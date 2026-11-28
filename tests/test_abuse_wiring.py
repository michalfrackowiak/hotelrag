"""Wiring checks for the provisional abuse helpers.

These tests drive ``main.app`` in process with no database, model or network:
the QA chain and the stores are replaced with in-memory fakes. They verify that
the helpers shipped in ``abuse.py`` are actually reached from the endpoints.
"""

import json
import logging
import re

import abuse
import identity
import pytest
from fastapi.testclient import TestClient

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

    # F17: quota denial is an explicit 429 with the unified error shape.
    assert response.status_code == 429
    body = response.json()
    assert body["code"] == "quota_exceeded"
    assert body["detail"] == abuse.QUOTA_EXCEEDED_DETAIL
    assert "question" not in body  # no raw input or invented evidence echoed back
    assert len(quota_calls) == 1
    assert quota_calls[0][0] == question
    assert quota_calls[0][1]  # an answer allowance was reserved before generation
    assert quota_calls[0][2] == "quota-user"


def test_verified_subject_keys_the_quota_instead_of_the_spoofable_header(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F15: rotating X-User-ID cannot reset a verified caller's token budget."""
    monkeypatch.setattr(config.settings, "auth_enabled", True)

    async def _verified(authorization: str | None) -> identity.IdentityContext:
        return identity.IdentityContext(subject="verified-user", authenticated=True)

    monkeypatch.setattr(identity, "current_identity", _verified)
    monkeypatch.setattr(rag, "qa_chain", _UnusedQAChain())
    monkeypatch.setattr(rag, "session_store", sessions.SessionStore())

    quota_calls: list[str | None] = []

    def _deny(prompt, answer="", *, caller=None, client_host=None):
        quota_calls.append(caller)
        return abuse.QuotaDecision(
            allowed=False,
            estimated_tokens=abuse.estimate_tokens(prompt, answer),
            used=10,
            limit=10,
            reset_at=0.0,
        )

    monkeypatch.setattr(main, "token_quota_decision", _deny)

    response = client.post(
        f"{_API}/ask",
        json={"question": "What was July revenue?"},
        headers={"X-User-ID": "spoofed-user", "Authorization": "Bearer fake-verified-token"},
    )

    assert response.status_code == 429
    assert quota_calls == ["verified-user"]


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


# ---------------------------------------------------------------------------
# F18: identifier-only audit lines for egress/chat/denials
# ---------------------------------------------------------------------------


def _audit_events(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [json.loads(record.getMessage()) for record in caplog.records if record.name == "audit"]


def test_ask_audit_line_never_carries_the_question(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="audit")
    secret = "QUESTION_MARKER_DO_NOT_ECHO"

    response = client.post(
        f"{_API}/ask",
        json={"question": secret},
        headers={"X-User-ID": "alice"},
    )

    assert response.status_code == 503  # no QA chain in tests
    events = _audit_events(caplog)
    assert len(events) == 1
    assert events[0]["action"] == "ask"
    assert events[0]["outcome"] == "failure"
    assert events[0]["request_id"] == response.headers["X-Request-ID"]
    rendered = caplog.records[0].getMessage()
    assert secret not in rendered
    assert "alice" not in rendered
    assert events[0]["caller_hash"] != "alice"


def test_export_audit_line_has_no_exported_content(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    patch_read_sql,
    golden_df,
) -> None:
    patch_read_sql(golden_df)
    caplog.set_level(logging.INFO, logger="audit")

    response = client.post(f"{_API}/export", json={"format": "csv"})

    assert response.status_code == 200
    events = _audit_events(caplog)
    assert len(events) == 1
    assert events[0]["action"] == "export"
    assert events[0]["outcome"] == "success"
    assert set(events[0]) == {
        "event",
        "timestamp",
        "action",
        "caller_hash",
        "request_id",
        "outcome",
        "target_id",
    }
    assert "hotel" not in caplog.records[0].getMessage()
    assert "revenue" not in caplog.records[0].getMessage()


def test_conversation_create_audit_uses_validated_identifier_only(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sessions, "session_store", sessions.SessionStore())
    caplog.set_level(logging.INFO, logger="audit")

    response = client.post(f"{_API}/conversations", headers={"X-User-ID": "alice"})
    assert response.status_code == 200

    events = _audit_events(caplog)
    assert len(events) == 1
    assert events[0]["action"] == "conversation_create"
    assert events[0]["target_id"] is None  # create has no path identifier
    assert "alice" not in caplog.records[0].getMessage()

    # A mutation with an id in the path emits that validated identifier only.
    session_id = response.json()["id"]
    caplog.clear()
    renamed = client.patch(
        f"{_API}/conversations/{session_id}",
        json={"title": "Renamed"},
        headers={"X-User-ID": "alice"},
    )
    assert renamed.status_code == 200
    events = _audit_events(caplog)
    assert len(events) == 1
    assert events[0]["action"] == "conversation_update"
    assert events[0]["target_id"] == session_id


def test_authorization_denials_emit_denied_audit_line(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="audit")
    monkeypatch.setattr(config.settings, "auth_enabled", True)

    unauthorized = client.get(f"{_API}/auth/me")  # no Bearer token
    assert unauthorized.status_code == 401

    class _ViewerVerifier:
        def verify(self, token: str) -> identity.IdentityContext:
            return identity.identity_from_claims({"sub": "viewer-sub", "roles": ["viewer"]})

    monkeypatch.setattr(identity, "_verifier", _ViewerVerifier())
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    forbidden = client.post(
        f"{_API}/export",
        json={"format": "csv"},
        headers={"Authorization": "Bearer some-token"},
    )
    assert forbidden.status_code == 403

    events = _audit_events(caplog)
    assert len(events) == 2
    assert all(event["action"] == "access_denied" for event in events)
    assert all(event["outcome"] == "denied" for event in events)
    assert all(event["target_id"] is None for event in events)
    for record in caplog.records:
        if record.name == "audit":
            assert "viewer-sub" not in record.getMessage()
            assert "some-token" not in record.getMessage()
