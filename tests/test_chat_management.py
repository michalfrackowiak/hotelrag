"""Regression tests for conversation management and opt-in persistence.

Store semantics (metadata, ownership, bounds and snapshots) are checked
directly; API behavior uses a small in-process app that includes the router
from ``backend/sessions.py`` with the same unified error schema as the main app.
No PostgreSQL, Ollama, Streamlit or custom pytest markers are needed.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

import sessions

_API = "/api/v1"
_ERROR_BODY_KEYS = {"detail", "code", "request_id"}
_HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> sessions.SessionStore:
    """Return an isolated store with file persistence disabled."""
    monkeypatch.delenv(sessions.PERSISTENCE_ENV_VAR, raising=False)
    return sessions.SessionStore(max_messages=10, ttl_minutes=60)


@pytest.fixture
def client(store: sessions.SessionStore, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Serve the sessions router with the main app's unified error shape."""
    monkeypatch.setattr(sessions, "session_store", store)
    app = FastAPI()
    app.include_router(sessions.router, prefix=_API)

    @app.exception_handler(StarletteHTTPException)
    async def http_errors(request, exc):
        codes = {403: "forbidden", 404: "not_found", 422: "validation_error"}
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": exc.detail if isinstance(exc.detail, str) else "HTTP error",
                "code": codes.get(exc.status_code, "error"),
                "request_id": uuid4().hex,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_errors(request, exc):
        return JSONResponse(
            status_code=422,
            content={
                "detail": "validation_error",
                "code": "validation_error",
                "request_id": uuid4().hex,
            },
        )

    return TestClient(app)


def _auth(user: str) -> dict[str, str]:
    """Provisional identity header used by every API call in this module."""
    return {"X-User-ID": user}


def _assert_error(response, status: int, code: str) -> dict:
    """Assert the unified error body and return it."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == code
    assert isinstance(body["detail"], str) and body["detail"]
    assert _HEX_ID_RE.fullmatch(body["request_id"])
    assert "Traceback" not in response.text
    return body


def _by_id(items: list[sessions.SessionMeta], session_id: str) -> sessions.SessionMeta:
    """Find one metadata snapshot by id."""
    return next(item for item in items if item.id == session_id)


# ---------------------------------------------------------------------------
# Store level
# ---------------------------------------------------------------------------


def test_metadata_follows_first_message_until_renamed(store: sessions.SessionStore) -> None:
    store.add_message("a", "user", "  What   was\nrevenue in July?  ")
    first = _by_id(store.list_sessions(), "a")

    assert first.title == "What was revenue in July?"
    assert first.message_count == 1
    assert first.created_at <= first.updated_at

    store.add_message("a", "ai", "answer")
    store.add_message("a", "user", "second question")
    assert _by_id(store.list_sessions(), "a").message_count == 3
    assert _by_id(store.list_sessions(), "a").title == "What was revenue in July?"

    store.rename("a", "  July revenue review  ")
    store.add_message("a", "user", "third question")
    final = _by_id(store.list_sessions(), "a")
    assert final.title == "July revenue review"
    assert final.message_count == 4
    assert final.updated_at >= final.created_at


def test_automatic_title_is_truncated_and_single_line(store: sessions.SessionStore) -> None:
    store.add_message("long", "user", "x" * 200)
    store.add_message("multi", "user", "first line\nsecond line")

    assert _by_id(store.list_sessions(), "long").title == "x" * 80
    assert len(_by_id(store.list_sessions(), "long").title) == 80
    assert _by_id(store.list_sessions(), "multi").title == "first line second line"


def test_rename_validates_and_enforces_ownership(store: sessions.SessionStore) -> None:
    store.add_message("mine", "user", "question", owner="alice")

    with pytest.raises(sessions.InvalidTitleError):
        store.rename("mine", "   ", "alice")
    with pytest.raises(sessions.InvalidTitleError):
        store.rename("mine", "x" * 81, "alice")
    with pytest.raises(sessions.SessionNotFoundError):
        store.rename("missing", "title", "alice")
    with pytest.raises(sessions.SessionForbiddenError):
        store.rename("mine", "hijacked", "bob")
    assert store.get_history("mine", owner="alice")[0]["content"] == "question"

    renamed = store.rename("mine", "Renamed", "alice")
    assert renamed.title == "Renamed"
    assert _by_id(store.list_sessions("alice"), "mine").title == "Renamed"


def test_history_ownership_and_unknown_ids(store: sessions.SessionStore) -> None:
    store.add_message("a", "user", "alice question", owner="alice")
    store.add_message("b", "user", "bob question", owner="bob")

    assert store.get_history("a") == [{"role": "user", "content": "alice question"}]
    assert store.get_history("a", owner="alice")[0]["content"] == "alice question"
    with pytest.raises(sessions.SessionForbiddenError):
        store.get_history("a", owner="bob")
    with pytest.raises(sessions.SessionNotFoundError):
        store.get_history("missing", owner="alice")


def test_get_or_create_and_delete_session_accept_an_owner(store: sessions.SessionStore) -> None:
    """The /ask helpers are owner-scoped without changing the legacy no-owner form."""
    session_id, session = store.get_or_create("chat", "alice")
    assert session_id == "chat"
    assert session.owner == "alice"

    with pytest.raises(sessions.SessionNotFoundError):
        store.get_or_create("chat", "bob")
    assert store.delete_session("chat", "bob") is False

    store.add_message("chat", "user", "alice question", owner="alice")
    assert store.get_history("chat", owner="alice")[0]["content"] == "alice question"
    assert store.delete_session("chat", "alice") is True
    assert store.get_history("chat") == []
    assert store.delete_session("chat") is False


def test_list_delete_and_clear_are_owner_scoped(store: sessions.SessionStore) -> None:
    store.add_message("a1", "user", "one", owner="alice")
    store.add_message("a2", "user", "two", owner="alice")
    store.add_message("b1", "user", "three", owner="bob")

    assert [item.id for item in store.list_sessions("alice")] == ["a2", "a1"]
    assert [item.id for item in store.list_sessions("bob")] == ["b1"]
    assert store.list_sessions("carol") == []

    with pytest.raises(sessions.SessionNotFoundError):
        store.delete("missing", "alice")
    with pytest.raises(sessions.SessionForbiddenError):
        store.delete("b1", "alice")
    assert store.delete("a1", "alice") is True
    assert store.get_history("a1") == []
    assert store.get_history("b1") != []

    assert store.clear("alice") == 1
    assert store.list_sessions("alice") == []
    assert [item.id for item in store.list_sessions("bob")] == ["b1"]
    # The no-argument form keeps the original "clear everything" behavior.
    assert store.clear() == 1
    assert store.list_sessions("bob") == []


def test_expired_conversations_are_hidden(
    store: sessions.SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = {"now": datetime(2026, 1, 1, tzinfo=UTC)}
    monkeypatch.setattr(sessions, "_utcnow", lambda: clock["now"])
    store.add_message("old", "user", "question", owner="alice")
    assert store.list_sessions("alice")

    clock["now"] += timedelta(minutes=61)

    assert store.list_sessions("alice") == []
    assert store.get_history("old") == []
    with pytest.raises(sessions.SessionNotFoundError):
        store.rename("old", "new title", "alice")


# ---------------------------------------------------------------------------
# Optional persistence
# ---------------------------------------------------------------------------


def test_persistence_round_trip_and_delete(tmp_path) -> None:
    path = tmp_path / "nested" / "sessions.json"
    persistence = sessions.JsonFileSessionPersistence(path)
    first = sessions.SessionStore(max_messages=10, ttl_minutes=60, persistence=persistence)
    first.add_message("one", "user", "revenue in July", owner="alice")
    first.add_message("one", "ai", "answer", owner="alice")
    first.rename("one", "July revenue", owner="alice")

    restored = sessions.SessionStore(max_messages=10, ttl_minutes=60, persistence=persistence)
    assert [item.id for item in restored.list_sessions("alice")] == ["one"]
    assert _by_id(restored.list_sessions("alice"), "one").title == "July revenue"
    assert restored.get_history("one", owner="alice") == [
        {"role": "user", "content": "revenue in July"},
        {"role": "ai", "content": "answer"},
    ]
    assert restored.list_sessions("bob") == []

    restored.delete("one", "alice")
    again = sessions.SessionStore(max_messages=10, ttl_minutes=60, persistence=persistence)
    assert again.list_sessions("alice") == []


def test_corrupt_persistence_file_recovers(tmp_path) -> None:
    path = tmp_path / "sessions.json"
    path.write_text("{not valid json", encoding="utf-8")
    store = sessions.SessionStore(persistence=sessions.JsonFileSessionPersistence(path))

    assert store.list_sessions() == []
    store.add_message("fresh", "user", "a question")

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["sessions"][0]["id"] == "fresh"
    assert "X-User-ID" not in path.read_text(encoding="utf-8")


def test_env_var_opts_in_persistence(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "from-env.json"
    monkeypatch.setenv(sessions.PERSISTENCE_ENV_VAR, str(path))
    store = sessions.SessionStore(max_messages=10, ttl_minutes=60)
    store.add_message("env", "user", "question")

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["sessions"][0]["id"] == "env"


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------


def test_api_create_list_rename_delete_and_clear(client: TestClient) -> None:
    created = client.post(f"{_API}/conversations", headers=_auth("alice"))
    assert created.status_code == 200, created.text
    conversation = created.json()
    session_id = conversation["id"]
    assert _HEX_ID_RE.fullmatch(session_id)
    assert conversation["owner"] == "alice"
    assert conversation["title"] == "New conversation"
    assert conversation["message_count"] == 0

    listed = client.get(f"{_API}/conversations", headers=_auth("alice"))
    assert [item["id"] for item in listed.json()["sessions"]] == [session_id]
    assert client.get(f"{_API}/conversations", headers=_auth("bob")).json() == {"sessions": []}
    anonymous = client.post(f"{_API}/conversations")
    assert anonymous.json()["owner"] == "anonymous"

    renamed = client.patch(
        f"{_API}/conversations/{session_id}",
        headers=_auth("alice"),
        json={"title": " July revenue "},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["title"] == "July revenue"

    deleted = client.delete(f"{_API}/conversations/{session_id}", headers=_auth("alice"))
    assert deleted.json()["deleted"] is True
    assert client.get(f"{_API}/conversations", headers=_auth("alice")).json()["sessions"] == []
    assert [item["id"] for item in client.get(f"{_API}/conversations").json()["sessions"]] == [
        anonymous.json()["id"]
    ]

    for _ in range(2):
        client.post(f"{_API}/conversations", headers=_auth("alice"))
    client.post(f"{_API}/conversations", headers=_auth("bob"))
    cleared = client.delete(f"{_API}/conversations", headers=_auth("alice"))
    assert cleared.json()["removed"] == 2
    assert len(client.get(f"{_API}/conversations", headers=_auth("bob")).json()["sessions"]) == 1


def test_api_ownership_and_validation_errors(client: TestClient) -> None:
    created = client.post(f"{_API}/conversations", headers=_auth("alice"))
    session_id = created.json()["id"]

    hijack = client.patch(
        f"{_API}/conversations/{session_id}",
        headers=_auth("bob"),
        json={"title": "Hijacked"},
    )
    assert _assert_error(hijack, 403, "forbidden")["detail"] == (
        "Only the owner can modify this conversation"
    )
    foreign_delete = client.delete(f"{_API}/conversations/{session_id}", headers=_auth("bob"))
    assert _assert_error(foreign_delete, 403, "forbidden")
    assert (
        client.get(f"{_API}/conversations", headers=_auth("alice")).json()["sessions"][0]["id"]
        == session_id
    )

    missing = client.delete(f"{_API}/conversations/does-not-exist", headers=_auth("alice"))
    assert _assert_error(missing, 404, "not_found")["detail"] == ("Conversation not found")

    blank = client.patch(
        f"{_API}/conversations/{session_id}",
        headers=_auth("alice"),
        json={"title": "   "},
    )
    assert _assert_error(blank, 422, "validation_error")

    overlong = client.patch(
        f"{_API}/conversations/{session_id}",
        headers=_auth("alice"),
        json={"title": "x" * 81},
    )
    assert _assert_error(overlong, 422, "validation_error")
