"""Regression tests for bounded, isolated chat sessions.

Session semantics are checked directly through ``SessionStore`` and through
``/api/v1/ask`` with a recording fake chain, so no Ollama or database is needed.
"""

import re
from datetime import UTC, datetime, timedelta

import identity
import pytest
from fastapi.testclient import TestClient

import config
import main
import rag
import sessions

_API = config.settings.api_prefix
_ERROR_BODY_KEYS = {"detail", "code", "request_id"}
_HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Questions carry an analytics signal so the safe-behavior gate reaches the
# chain; the assertions below are about session isolation, not classification.
_ALPHA_QUESTION = "What was revenue for Alpha Hotel?"
_BETA_QUESTION = "What was revenue for Beta Hotel?"
_FOLLOWUP_QUESTION = "What was bookings for Alpha Hotel?"
_ANSWER_PREFIX = "Mocked answer to: "


class _Doc:
    """Minimal stand-in for a FAISS retrieval result."""

    page_content = "context"


class _FakeVectorStore:
    """Return fixed context without embedding or retrieving anything."""

    def similarity_search(self, query: str):
        return [_Doc()]


class _RecordingChain:
    """Capture each invocation's history and return a deterministic answer."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def invoke(self, inputs: dict) -> dict[str, str]:
        self.calls.append(dict(inputs))
        return {"answer": f"Mocked answer to: {inputs['input']}"}


@pytest.fixture
def client() -> TestClient:
    """Return an in-process HTTP client that inspects 500 responses."""
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> sessions.SessionStore:
    """Give the API an isolated store with a small, easy-to-check bound."""
    fresh = sessions.SessionStore(max_messages=6, ttl_minutes=60)
    monkeypatch.setattr(rag, "session_store", fresh)
    return fresh


@pytest.fixture
def chain(monkeypatch: pytest.MonkeyPatch) -> _RecordingChain:
    """Replace the QA chain and vector store with deterministic fakes."""
    fake = _RecordingChain()
    monkeypatch.setattr(rag, "qa_chain", fake)
    monkeypatch.setattr(rag, "vector_store", _FakeVectorStore())
    return fake


def test_two_sessions_cannot_read_or_influence_each_other(
    client: TestClient,
    store: sessions.SessionStore,
    chain: _RecordingChain,
) -> None:
    first = client.post(
        f"{_API}/ask", json={"question": _ALPHA_QUESTION, "session_id": "session-alpha"}
    )
    second = client.post(
        f"{_API}/ask", json={"question": _BETA_QUESTION, "session_id": "session-beta"}
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["session_id"] == "session-alpha"
    assert second.json()["session_id"] == "session-beta"
    assert "Alpha Hotel" not in chain.calls[1]["chat_history"]
    assert "Beta Hotel" not in chain.calls[0]["chat_history"]

    followup = client.post(
        f"{_API}/ask", json={"question": _FOLLOWUP_QUESTION, "session_id": "session-alpha"}
    )

    assert followup.status_code == 200
    assert "Alpha Hotel" in chain.calls[2]["chat_history"]
    assert "Beta Hotel" not in chain.calls[2]["chat_history"]
    assert store.get_history("session-alpha") == [
        {"role": "user", "content": _ALPHA_QUESTION},
        {"role": "ai", "content": _ANSWER_PREFIX + _ALPHA_QUESTION},
        {"role": "user", "content": _FOLLOWUP_QUESTION},
        {"role": "ai", "content": _ANSWER_PREFIX + _FOLLOWUP_QUESTION},
    ]
    assert [msg["content"] for msg in store.get_history("session-beta")] == [
        _BETA_QUESTION,
        _ANSWER_PREFIX + _BETA_QUESTION,
    ]


def test_history_is_bounded_and_trims_oldest_messages() -> None:
    store = sessions.SessionStore(max_messages=4, ttl_minutes=60)
    for index in range(5):
        store.add_message("chat", "user", f"q{index}")
        store.add_message("chat", "assistant", f"a{index}")

    history = store.get_history("chat")

    assert history == [
        {"role": "user", "content": "q3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "q4"},
        {"role": "assistant", "content": "a4"},
    ]
    assert len(history) <= store.max_messages

    odd_store = sessions.SessionStore(max_messages=3, ttl_minutes=60)
    for index in range(4):
        odd_store.add_message("chat", "user", f"q{index}")
        odd_store.add_message("chat", "assistant", f"a{index}")
    # A lone trailing reply is dropped so the retained window starts with a user
    # message and keeps whole user/assistant pairs where possible.
    assert [msg["role"] for msg in odd_store.get_history("chat")] == ["user", "assistant"]


def test_expired_session_is_deleted_and_can_be_recreated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": datetime(2026, 1, 1, tzinfo=UTC)}
    monkeypatch.setattr(sessions, "_utcnow", lambda: clock["now"])
    store = sessions.SessionStore(max_messages=10, ttl_minutes=1)
    store.add_message("chat", "user", "old question")
    assert store.get_history("chat")

    clock["now"] += timedelta(minutes=2)

    assert store.get_history("chat") == []
    assert store.delete_session("chat") is False
    store.add_message("chat", "user", "fresh question")
    assert store.get_history("chat") == [{"role": "user", "content": "fresh question"}]


def test_explicit_delete_removes_only_the_target_session() -> None:
    store = sessions.SessionStore()
    store.add_message("a", "user", "one")
    store.add_message("b", "user", "two")

    assert store.delete_session("a") is True
    assert store.delete_session("a") is False
    assert store.get_history("a") == []
    assert store.get_history("b") == [{"role": "user", "content": "two"}]


def test_delete_endpoint_returns_unified_404_for_unknown_session(
    client: TestClient, store: sessions.SessionStore
) -> None:
    store.add_message("known", "user", "secret")

    deleted = client.delete(f"{_API}/sessions/known")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    assert store.get_history("known") == []

    missing = client.delete(f"{_API}/sessions/known")
    assert missing.status_code == 404
    body = missing.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "not_found"


def test_generated_session_ids_are_unique(client: TestClient, store: sessions.SessionStore) -> None:
    ids = [store.get_or_create()[0] for _ in range(10)]

    assert len(set(ids)) == 10
    assert all(_HEX_ID_RE.fullmatch(session_id) for session_id in ids)


def test_ask_without_session_id_generates_and_returns_one(
    client: TestClient,
    store: sessions.SessionStore,
    chain: _RecordingChain,
) -> None:
    response = client.post(f"{_API}/ask", json={"question": "What was July revenue?"})
    generated_id = response.json()["session_id"]

    assert response.status_code == 200
    assert _HEX_ID_RE.fullmatch(generated_id)
    assert store.get_history(generated_id)[0]["content"] == "What was July revenue?"


def test_cleanup_removes_only_expired_sessions(
    client: TestClient, store: sessions.SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.add_message("stale", "user", "old")
    future = datetime.now(UTC) + timedelta(minutes=61)
    monkeypatch.setattr(sessions, "_utcnow", lambda: future)
    store.add_message("fresh", "user", "recent")

    response = client.post(f"{_API}/sessions/cleanup")

    assert response.status_code == 200
    assert response.json() == {"removed": 1}
    assert store.get_history("stale") == []
    assert store.get_history("fresh") != []


@pytest.mark.parametrize("session_id", ["   \t", "x" * 129])
def test_invalid_session_id_returns_unified_422(client: TestClient, session_id: str) -> None:
    response = client.post(
        f"{_API}/ask", json={"question": "What was July revenue?", "session_id": session_id}
    )

    assert response.status_code == 422
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "validation_error"
    assert "session_id" in body["detail"]


# ---------------------------------------------------------------------------
# U0 session ownership regressions
# ---------------------------------------------------------------------------


@pytest.fixture
def shared_store(
    monkeypatch: pytest.MonkeyPatch,
) -> sessions.SessionStore:
    """Use one store for both the chat and conversation-management routers."""
    fresh = sessions.SessionStore(ttl_minutes=60)
    monkeypatch.setattr(rag, "session_store", fresh)
    monkeypatch.setattr(sessions, "session_store", fresh)
    return fresh


def test_ask_session_is_owned_and_listed_in_conversations(
    client: TestClient,
    shared_store: sessions.SessionStore,
    chain: _RecordingChain,
) -> None:
    response = client.post(
        f"{_API}/ask",
        headers={"X-User-ID": "alice"},
        json={"question": _ALPHA_QUESTION, "session_id": "alice-chat"},
    )

    assert response.status_code == 200
    assert shared_store.get_history("alice-chat", owner="alice")[0]["content"] == _ALPHA_QUESTION
    listed = client.get(f"{_API}/conversations", headers={"X-User-ID": "alice"})
    assert [item["id"] for item in listed.json()["sessions"]] == ["alice-chat"]
    assert client.get(f"{_API}/conversations", headers={"X-User-ID": "bob"}).json() == {
        "sessions": []
    }


def test_ask_prefers_a_verified_subject_over_the_provisional_header(
    client: TestClient,
    shared_store: sessions.SessionStore,
    chain: _RecordingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With verified identity available, a spoofed X-User-ID cannot own a chat."""
    monkeypatch.setattr(config.settings, "auth_enabled", True)

    async def _verified(authorization: str | None) -> identity.IdentityContext:
        return identity.IdentityContext(subject="verified-user", authenticated=True)

    monkeypatch.setattr(sessions.identity, "current_identity", _verified)

    headers = {"X-User-ID": "spoof", "Authorization": "Bearer fake-token"}
    response = client.post(
        f"{_API}/ask",
        headers=headers,
        json={"question": _ALPHA_QUESTION, "session_id": "verified-chat"},
    )

    assert response.status_code == 200
    assert [item.id for item in shared_store.list_sessions("verified-user")] == ["verified-chat"]
    assert shared_store.list_sessions("spoof") == []
    # The shared resolver means /conversations sees the same verified owner.
    listed = client.get(f"{_API}/conversations", headers=headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["sessions"]] == ["verified-chat"]
    assert listed.json()["sessions"][0]["owner"] == "verified-user"


def test_ask_with_an_invalid_token_fails_closed_without_header_fallback(
    client: TestClient,
    shared_store: sessions.SessionStore,
    chain: _RecordingChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verified-auth failure must never create a header-owned session."""
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    secret_token = "invalid-token-SENSITIVE"

    response = client.post(
        f"{_API}/ask",
        headers={"X-User-ID": "spoof", "Authorization": f"Bearer {secret_token}"},
        json={"question": _ALPHA_QUESTION, "session_id": "attacker-chat"},
    )

    assert response.status_code == 401
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "unauthorized"
    assert secret_token not in response.text
    assert shared_store.list_sessions("spoof") == []
    assert shared_store.list_sessions("anonymous") == []
    assert chain.calls == []

    conversations = client.get(
        f"{_API}/conversations", headers={"X-User-ID": "spoof", "Authorization": "Bearer bad"}
    )
    assert conversations.status_code == 401


def test_ask_with_a_foreign_session_id_returns_404_without_touching_history(
    client: TestClient,
    shared_store: sessions.SessionStore,
    chain: _RecordingChain,
) -> None:
    created = client.post(
        f"{_API}/ask",
        headers={"X-User-ID": "alice"},
        json={"question": _ALPHA_QUESTION, "session_id": "alice-chat"},
    )
    assert created.status_code == 200
    original = list(shared_store.get_history("alice-chat", owner="alice"))

    hijack = client.post(
        f"{_API}/ask",
        headers={"X-User-ID": "bob"},
        json={"question": _BETA_QUESTION, "session_id": "alice-chat"},
    )

    assert hijack.status_code == 404
    body = hijack.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "not_found"
    assert _BETA_QUESTION not in str(original)
    assert shared_store.get_history("alice-chat", owner="alice") == original
    assert len(chain.calls) == 1  # a denied session never touches the model


def test_delete_session_is_owner_scoped(
    client: TestClient,
    shared_store: sessions.SessionStore,
    chain: _RecordingChain,
) -> None:
    created = client.post(
        f"{_API}/ask",
        headers={"X-User-ID": "alice"},
        json={"question": _ALPHA_QUESTION, "session_id": "alice-chat"},
    )
    assert created.status_code == 200

    foreign = client.delete(f"{_API}/sessions/alice-chat", headers={"X-User-ID": "bob"})
    assert foreign.status_code == 404
    assert set(foreign.json()) == _ERROR_BODY_KEYS
    assert foreign.json()["code"] == "not_found"
    assert shared_store.get_history("alice-chat", owner="alice")

    owned = client.delete(f"{_API}/sessions/alice-chat", headers={"X-User-ID": "alice"})
    assert owned.status_code == 200
    assert owned.json() == {"deleted": True}
    assert shared_store.get_history("alice-chat") == []
