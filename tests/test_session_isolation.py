"""Regression tests for bounded, isolated chat sessions.

Session semantics are checked directly through ``SessionStore`` and through
``/api/v1/ask`` with a recording fake chain, so no Ollama or database is needed.
"""

import re
from datetime import datetime, timedelta, timezone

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
    clock = {"now": datetime(2026, 1, 1, tzinfo=timezone.utc)}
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
    future = datetime.now(timezone.utc) + timedelta(minutes=61)
    monkeypatch.setattr(sessions, "_utcnow", lambda: future)
    store.add_message("fresh", "user", "recent")

    response = client.post(f"{_API}/sessions/cleanup")

    assert response.status_code == 200
    assert response.json() == {"removed": 1}
    assert store.get_history("stale") == []
    assert store.get_history("fresh") != []


@pytest.mark.parametrize("session_id", ["   \t", "x" * 129])
def test_invalid_session_id_returns_unified_422(
    client: TestClient, session_id: str
) -> None:
    response = client.post(
        f"{_API}/ask", json={"question": "What was July revenue?", "session_id": session_id}
    )

    assert response.status_code == 422
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == "validation_error"
    assert "session_id" in body["detail"]
