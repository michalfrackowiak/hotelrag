"""Regression tests for saved views and their provisional ownership rules.

Store semantics are checked directly through ``ViewStore``; API behaviour uses
the same in-process ``TestClient`` pattern as ``tests/test_api.py`` with an
isolated store. No PostgreSQL, Ollama or Streamlit service is needed.
"""

import re

import identity
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import config
import main
import views

_API = config.settings.api_prefix
_ERROR_BODY_KEYS = {"detail", "code", "request_id"}
_HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> views.ViewStore:
    """Give the app an isolated view store for the duration of one test."""
    fresh = views.ViewStore()
    monkeypatch.setattr(views, "view_store", fresh)
    return fresh


@pytest.fixture
def client() -> TestClient:
    """Return an in-process HTTP client that inspects 500 responses."""
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def verified_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace identity with a fake verifier mapping tokens to verified users.

    A token ``Bearer alice:viewer`` resolves to subject ``alice``; no token is
    accepted once auth is enabled, so header-only callers fail closed.
    """
    monkeypatch.setattr(config.settings, "auth_enabled", True)

    async def _verified(authorization: str | None) -> identity.IdentityContext:
        if not authorization:
            raise HTTPException(
                status_code=401,
                detail=identity.MISSING_BEARER_DETAIL,
                headers={"WWW-Authenticate": "Bearer"},
            )
        subject, *roles = authorization.removeprefix("Bearer ").split(":")
        return identity.IdentityContext(
            subject=subject or "verified-user",
            roles=tuple(role for role in roles if role),
            authenticated=True,
        )

    monkeypatch.setattr(identity, "current_identity", _verified)


def _auth(user: str) -> dict[str, str]:
    """Provisional identity header used by every API test in this module."""
    return {"X-User-ID": user}


def _assert_error(response, status: int, code: str) -> dict:
    """Assert a response follows the unified error schema; return its body."""
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == _ERROR_BODY_KEYS
    assert body["code"] == code
    assert isinstance(body["detail"], str) and body["detail"]
    assert _HEX_ID_RE.fullmatch(body["request_id"])
    assert "Traceback" not in response.text
    return body


def _create(
    client: TestClient,
    *,
    name: str = "Revenue view",
    user: str = "alice",
    chart: str | None = "Revenue Trends",
    country: str | None = None,
    shared: bool = False,
) -> dict:
    """Create a view through the API and optionally share it."""
    response = client.post(
        f"{_API}/views",
        headers=_auth(user),
        json={
            "name": name,
            "filters": {"country": country},
            "selected_chart": chart,
        },
    )
    assert response.status_code == 200, response.text
    view = response.json()
    if shared:
        patched = client.patch(
            f"{_API}/views/{view['id']}/share",
            headers=_auth(user),
            json={"shared": True},
        )
        assert patched.status_code == 200, patched.text
        view["shared"] = True
    return view


# ---------------------------------------------------------------------------
# Store level
# ---------------------------------------------------------------------------


def test_store_create_list_get_and_update(store: views.ViewStore) -> None:
    first = store.create("Revenue", "alice", {"country": "PT"}, "Revenue Trends")
    second = store.create("Cancellations", "bob", {}, "Cancellation Rate")

    assert _HEX_ID_RE.fullmatch(first["id"])
    assert first["owner"] == "alice"
    assert first["shared"] is False
    assert first["filters"] == {"country": "PT"}
    assert first["created_at"] == first["updated_at"]
    assert [view["id"] for view in store.list_for("alice")] == [first["id"]]
    assert [view["id"] for view in store.list_for("bob")] == [second["id"]]
    assert store.get(first["id"], "alice")["name"] == "Revenue"

    updated = store.update(
        first["id"],
        "alice",
        name="Renamed",
        filters={"month_from": 3},
        selected_chart="All Charts",
    )
    assert updated["name"] == "Renamed"
    assert updated["filters"] == {"month_from": 3}
    assert updated["selected_chart"] == "All Charts"
    assert updated["updated_at"] >= updated["created_at"]
    # Snapshots are copies: mutating a returned view cannot change stored state.
    updated["filters"]["month_from"] = 12
    assert store.get(first["id"], "alice")["filters"] == {"month_from": 3}
    # An absent field is left untouched.
    assert store.update(first["id"], "alice", name="Final")["filters"] == {"month_from": 3}


def test_store_fields_set_lets_explicit_nulls_clear(store: views.ViewStore) -> None:
    view = store.create("Original", "alice", {"country": "PT"}, "Revenue Trends")

    cleared_chart = store.update(
        view["id"], "alice", selected_chart=None, fields_set={"selected_chart"}
    )
    assert cleared_chart["selected_chart"] is None
    assert cleared_chart["filters"] == {"country": "PT"}
    assert cleared_chart["name"] == "Original"

    cleared_filters = store.update(view["id"], "alice", filters=None, fields_set={"filters"})
    assert cleared_filters["filters"] == {}
    assert cleared_filters["selected_chart"] is None

    with pytest.raises(ValueError):
        store.update(view["id"], "alice", name=None, fields_set={"name"})
    assert store.get(view["id"], "alice")["name"] == "Original"


def test_store_denies_reads_and_mutations_to_other_owners(
    store: views.ViewStore,
) -> None:
    view = store.create("Private", "alice")

    assert store.list_for("mallory") == []
    with pytest.raises(views.ViewNotFoundError):
        store.get(view["id"], "mallory")
    with pytest.raises(views.ViewForbiddenError):
        store.update(view["id"], "mallory", name="Hijacked")
    with pytest.raises(views.ViewForbiddenError):
        store.set_shared(view["id"], "mallory", True)
    with pytest.raises(views.ViewForbiddenError):
        store.delete(view["id"], "mallory")
    assert store.get(view["id"], "alice")["name"] == "Private"


def test_store_shared_view_is_readable_but_not_writable_by_others(
    store: views.ViewStore,
) -> None:
    view = store.create("Shared", "alice")
    store.set_shared(view["id"], "alice", True)

    assert store.get(view["id"], "bob")["shared"] is True
    assert [item["id"] for item in store.list_for("bob")] == [view["id"]]
    with pytest.raises(views.ViewForbiddenError):
        store.set_shared(view["id"], "bob", False)
    with pytest.raises(views.ViewForbiddenError):
        store.update(view["id"], "bob", name="Taken over")
    assert store.get(view["id"], "alice")["shared"] is True


def test_store_duplicate_assigns_new_id_and_caller_owner(
    store: views.ViewStore,
) -> None:
    source = store.create("Original", "alice", {"country": "PT"}, "Revenue Trends")
    store.set_shared(source["id"], "alice", True)

    duplicate = store.duplicate(source["id"], "bob")

    assert _HEX_ID_RE.fullmatch(duplicate["id"])
    assert duplicate["id"] != source["id"]
    assert duplicate["owner"] == "bob"
    assert duplicate["name"] == "Copy of Original"
    assert duplicate["filters"] == source["filters"]
    assert duplicate["selected_chart"] == source["selected_chart"]
    assert duplicate["shared"] is False
    # Bob sees both his own duplicate and Alice's shared source view.
    assert {item["id"] for item in store.list_for("bob")} == {
        source["id"],
        duplicate["id"],
    }
    assert store.get(source["id"], "alice")["owner"] == "alice"

    named = store.duplicate(source["id"], "bob", "My copy")
    assert named["name"] == "My copy"
    assert named["id"] != duplicate["id"]


def test_store_delete_is_owner_only(store: views.ViewStore) -> None:
    first = store.create("First", "alice")
    second = store.create("Second", "bob")

    assert store.delete(first["id"], "alice") is True
    with pytest.raises(views.ViewNotFoundError):
        store.get(first["id"], "alice")
    assert store.get(second["id"], "bob")["name"] == "Second"
    with pytest.raises(views.ViewNotFoundError):
        store.delete(first["id"], "alice")


# ---------------------------------------------------------------------------
# API level
# ---------------------------------------------------------------------------


def test_api_full_crud_flow(client: TestClient, store: views.ViewStore) -> None:
    created = _create(client)
    view_id = created["id"]
    assert _HEX_ID_RE.fullmatch(view_id)
    assert created["owner"] == "alice"
    assert created["shared"] is False
    assert created["selected_chart"] == "Revenue Trends"
    assert created["filters"]["country"] is None

    listed = client.get(f"{_API}/views", headers=_auth("alice"))
    assert listed.status_code == 200
    assert [view["id"] for view in listed.json()["views"]] == [view_id]

    fetched = client.get(f"{_API}/views/{view_id}", headers=_auth("alice"))
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "Revenue view"

    updated = client.put(
        f"{_API}/views/{view_id}",
        headers=_auth("alice"),
        json={"name": "Renamed", "filters": {"month_from": 6}, "selected_chart": None},
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["name"] == "Renamed"
    assert body["filters"]["month_from"] == 6
    assert body["selected_chart"] is None

    shared = client.patch(
        f"{_API}/views/{view_id}/share",
        headers=_auth("alice"),
        json={"shared": True},
    )
    assert shared.json() == {"id": view_id, "shared": True}

    deleted = client.delete(f"{_API}/views/{view_id}", headers=_auth("alice"))
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    _assert_error(client.get(f"{_API}/views/{view_id}", headers=_auth("alice")), 404, "not_found")


def test_api_explicit_null_clears_filters_and_chart(
    client: TestClient, store: views.ViewStore
) -> None:
    view = _create(client, chart="Revenue Trends", country="PT")
    assert view["selected_chart"] == "Revenue Trends"

    response = client.put(
        f"{_API}/views/{view['id']}",
        headers=_auth("alice"),
        json={"filters": None, "selected_chart": None},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["selected_chart"] is None
    assert all(value is None for value in body["filters"].values())
    assert body["name"] == "Revenue view"


def test_api_null_name_is_rejected(client: TestClient, store: views.ViewStore) -> None:
    view = _create(client)

    body = _assert_error(
        client.put(f"{_API}/views/{view['id']}", headers=_auth("alice"), json={"name": None}),
        422,
        "validation_error",
    )
    assert "name" in body["detail"]
    assert (
        client.get(f"{_API}/views/{view['id']}", headers=_auth("alice")).json()["name"]
        == "Revenue view"
    )


def test_api_other_user_cannot_rename_delete_or_share(
    client: TestClient, store: views.ViewStore
) -> None:
    view = _create(client)
    view_id = view["id"]

    forbidden = [
        client.put(f"{_API}/views/{view_id}", headers=_auth("mallory"), json={"name": "Hijacked"}),
        client.patch(
            f"{_API}/views/{view_id}/share",
            headers=_auth("mallory"),
            json={"shared": True},
        ),
        client.delete(f"{_API}/views/{view_id}", headers=_auth("mallory")),
    ]
    for response in forbidden:
        body = _assert_error(response, 403, "forbidden")
        assert body["detail"] == "Only the owner can modify this view"
        assert "Hijacked" not in response.text

    # A private view cannot even be duplicated by another user.
    _assert_error(
        client.post(f"{_API}/views/{view_id}/duplicate", headers=_auth("mallory"), json={}),
        404,
        "not_found",
    )
    assert client.get(f"{_API}/views", headers=_auth("mallory")).json()["views"] == []
    assert (
        client.get(f"{_API}/views/{view_id}", headers=_auth("alice")).json()["name"]
        == "Revenue view"
    )


def test_api_shared_view_is_readable_and_duplicable_by_others(
    client: TestClient, store: views.ViewStore
) -> None:
    view = _create(client, shared=True, chart="ADR Distribution", country="PT")

    other_list = client.get(f"{_API}/views", headers=_auth("bob"))
    assert [item["id"] for item in other_list.json()["views"]] == [view["id"]]
    fetched = client.get(f"{_API}/views/{view['id']}", headers=_auth("bob"))
    assert fetched.status_code == 200
    assert fetched.json()["filters"]["country"] == "PT"
    assert fetched.json()["selected_chart"] == "ADR Distribution"

    duplicated = client.post(
        f"{_API}/views/{view['id']}/duplicate",
        headers=_auth("bob"),
        json={"name": "Bob copy"},
    )
    assert duplicated.status_code == 200
    copy = duplicated.json()
    assert copy["id"] != view["id"]
    assert copy["owner"] == "bob"
    assert copy["name"] == "Bob copy"
    assert copy["shared"] is False
    assert copy["filters"] == fetched.json()["filters"]

    copy_path = f"{_API}/views/{copy['id']}"
    assert (
        client.put(copy_path, headers=_auth("bob"), json={"name": "Bob renamed"}).status_code == 200
    )
    assert client.delete(copy_path, headers=_auth("bob")).json() == {"deleted": True}
    assert (
        client.get(f"{_API}/views/{view['id']}", headers=_auth("alice")).json()["name"]
        == "Revenue view"
    )


def test_api_default_owner_is_anonymous(client: TestClient, store: views.ViewStore) -> None:
    created = client.post(f"{_API}/views", json={"name": "Anonymous view"})
    assert created.status_code == 200
    assert created.json()["owner"] == "anonymous"

    same_user = client.get(f"{_API}/views")
    assert [view["id"] for view in same_user.json()["views"]] == [created.json()["id"]]
    other_user = client.get(f"{_API}/views", headers=_auth("someone"))
    assert other_user.json()["views"] == []


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        pytest.param({"name": "   "}, "name", id="blank-name"),
        pytest.param({"name": "x" * 101}, "name", id="long-name"),
        pytest.param(
            {"name": "Valid", "filters": {"month_from": 13}}, "month_from", id="bad-month"
        ),
        pytest.param(
            {"name": "Valid", "filters": {"is_canceled": 2}}, "is_canceled", id="bad-canceled"
        ),
        pytest.param(
            {"name": "Valid", "selected_chart": "y" * 65}, "selected_chart", id="long-chart"
        ),
    ],
)
def test_api_create_view_validation(
    client: TestClient, store: views.ViewStore, payload: dict, field: str
) -> None:
    response = client.post(f"{_API}/views", headers=_auth("alice"), json=payload)

    body = _assert_error(response, 422, "validation_error")
    assert field in body["detail"]


def test_api_validation_does_not_echo_submitted_input(
    client: TestClient, store: views.ViewStore
) -> None:
    marker = "LEAKME_SECRET_VALIDATION"
    response = client.post(
        f"{_API}/views", headers=_auth("alice"), json={"name": marker + "x" * 100}
    )

    _assert_error(response, 422, "validation_error")
    assert marker not in response.text


def test_api_update_requires_at_least_one_field(client: TestClient, store: views.ViewStore) -> None:
    view = _create(client)

    body = _assert_error(
        client.put(f"{_API}/views/{view['id']}", headers=_auth("alice"), json={}),
        422,
        "validation_error",
    )
    assert "request" in body["detail"]


def test_api_share_requires_a_boolean_flag(client: TestClient, store: views.ViewStore) -> None:
    view = _create(client)

    body = _assert_error(
        client.patch(f"{_API}/views/{view['id']}/share", headers=_auth("alice"), json={}),
        422,
        "validation_error",
    )
    assert "shared" in body["detail"]


@pytest.mark.parametrize("action", ["get", "put", "duplicate", "share", "delete"])
def test_api_unknown_view_returns_404(
    client: TestClient, store: views.ViewStore, action: str
) -> None:
    path = f"{_API}/views/{'0' * 32}"
    headers = _auth("alice")
    calls = {
        "get": lambda: client.get(path, headers=headers),
        "put": lambda: client.put(path, headers=headers, json={"name": "New"}),
        "duplicate": lambda: client.post(f"{path}/duplicate", headers=headers, json={}),
        "share": lambda: client.patch(f"{path}/share", headers=headers, json={"shared": True}),
        "delete": lambda: client.delete(path, headers=headers),
    }

    body = _assert_error(calls[action](), 404, "not_found")
    assert body["detail"] == "View not found"


# ---------------------------------------------------------------------------
# Verified-subject ownership (U1.1 / F14)
# ---------------------------------------------------------------------------


def test_verified_subject_owns_views_and_spoofed_header_is_ignored(
    client: TestClient, store: views.ViewStore, verified_identity: None
) -> None:
    """The verified subject owns and manages a view; a spoofed id cannot."""
    alice = {"Authorization": "Bearer alice-verified:viewer", "X-User-ID": "bob-spoof"}
    created = client.post(f"{_API}/views", headers=alice, json={"name": "Private view"})
    assert created.status_code == 200, created.text
    view = created.json()
    assert view["owner"] == "alice-verified"
    assert "bob-spoof" not in created.text

    listed = client.get(f"{_API}/views", headers=alice)
    assert [item["id"] for item in listed.json()["views"]] == [view["id"]]
    assert client.get(f"{_API}/views/{view['id']}", headers=alice).status_code == 200

    bob = {"Authorization": "Bearer bob-verified:viewer", "X-User-ID": "alice-verified"}
    assert client.get(f"{_API}/views", headers=bob).json()["views"] == []
    _assert_error(client.get(f"{_API}/views/{view['id']}", headers=bob), 404, "not_found")

    path = f"{_API}/views/{view['id']}"
    forbidden = [
        client.put(path, headers=bob, json={"name": "Hijacked"}),
        client.patch(f"{path}/share", headers=bob, json={"shared": True}),
        client.delete(path, headers=bob),
    ]
    for response in forbidden:
        body = _assert_error(response, 403, "forbidden")
        assert body["detail"] == "Only the owner can modify this view"
        assert "Hijacked" not in response.text
        assert "alice-verified" not in response.text
        assert "bob-spoof" not in response.text
    # A foreign private view is not visible, so duplication looks like a 404.
    _assert_error(client.post(f"{path}/duplicate", headers=bob, json={}), 404, "not_found")

    unchanged = client.get(path, headers=alice).json()
    assert unchanged["name"] == "Private view"
    assert unchanged["owner"] == "alice-verified"
    assert unchanged["shared"] is False


def test_verified_administrator_can_manage_another_owner_view(
    client: TestClient, store: views.ViewStore, verified_identity: None
) -> None:
    """A verified administrator overrides ownership; the copy is admin-owned."""
    created = client.post(
        f"{_API}/views",
        headers={"Authorization": "Bearer alice-verified:viewer"},
        json={"name": "Alice view"},
    )
    view = created.json()
    admin = {"Authorization": "Bearer admin-verified:administrator", "X-User-ID": "nobody"}
    path = f"{_API}/views/{view['id']}"

    assert [item["id"] for item in client.get(f"{_API}/views", headers=admin).json()["views"]] == [
        view["id"]
    ]
    assert client.get(path, headers=admin).json()["name"] == "Alice view"
    renamed = client.put(path, headers=admin, json={"name": "Admin renamed"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Admin renamed"
    assert client.patch(f"{path}/share", headers=admin, json={"shared": True}).status_code == 200
    duplicated = client.post(f"{path}/duplicate", headers=admin, json={"name": "Admin copy"})
    assert duplicated.status_code == 200, duplicated.text
    assert duplicated.json()["owner"] == "admin-verified"
    assert client.delete(path, headers=admin).json() == {"deleted": True}
    _assert_error(client.get(path, headers=admin), 404, "not_found")


def test_verified_auth_without_token_cannot_reach_views(
    client: TestClient, store: views.ViewStore, verified_identity: None
) -> None:
    """With auth enabled a header-only caller is rejected, not treated as owner."""
    created = client.post(
        f"{_API}/views",
        headers={"Authorization": "Bearer alice-verified:viewer"},
        json={"name": "Private view"},
    )
    path = f"{_API}/views/{created.json()['id']}"
    spoofed = {"X-User-ID": "alice-verified"}

    for response in (
        client.get(f"{_API}/views", headers=spoofed),
        client.get(path, headers=spoofed),
        client.put(path, headers=spoofed, json={"name": "Hijacked"}),
        client.delete(path, headers=spoofed),
    ):
        body = _assert_error(response, 401, "unauthorized")
        assert body["detail"] == "Missing Bearer authorization token"
    assert (
        client.get(path, headers={"Authorization": "Bearer alice-verified:viewer"}).status_code
        == 200
    )


def test_auth_disabled_keeps_provisional_ownership_and_ignores_role_header(
    client: TestClient, store: views.ViewStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth off, X-User-ID still owns views and X-User-Role changes nothing."""
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    created = client.post(f"{_API}/views", headers=_auth("alice"), json={"name": "Local view"})
    view = created.json()
    assert view["owner"] == "alice"

    assert [
        item["id"] for item in client.get(f"{_API}/views", headers=_auth("alice")).json()["views"]
    ] == [view["id"]]
    assert client.get(f"{_API}/views", headers=_auth("mallory")).json()["views"] == []
    path = f"{_API}/views/{view['id']}"
    spoofed_admin = {"X-User-ID": "mallory", "X-User-Role": "administrator"}
    _assert_error(
        client.put(path, headers=spoofed_admin, json={"name": "Hijacked"}), 403, "forbidden"
    )
    _assert_error(client.delete(path, headers=spoofed_admin), 403, "forbidden")
    assert client.get(path, headers=_auth("alice")).json()["name"] == "Local view"
