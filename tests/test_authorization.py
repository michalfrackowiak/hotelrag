"""Hermetic tests for the central authorization layer (Phase 4 P0, ADR-0002).

No database, network, model or JWT library is used. HTTP tests drive a tiny
in-process FastAPI app with an exception handler shaped like ``main.py``'s
unified error handler, so they also check the client-facing error contract.
No custom pytest marker is required.
"""

import asyncio
import logging
from typing import Any

import authorization as authz
import identity
import pytest
from authorization import Permission, Principal, Role
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

import config


class _FakeVerifier:
    """Return a fixed verified context, or raise, without any real crypto."""

    def __init__(
        self,
        context: identity.IdentityContext | None = None,
        error: Exception | None = None,
    ) -> None:
        self.context = context
        self.error = error
        self.tokens: list[str] = []

    def verify(self, token: str) -> identity.IdentityContext:
        self.tokens.append(token)
        if self.error is not None:
            raise self.error
        assert self.context is not None
        return self.context


def _verified(
    roles: tuple[str, ...] = (), *, subject: str = "alice", authenticated: bool = True
) -> identity.IdentityContext:
    return identity.IdentityContext(
        subject=subject,
        roles=roles,
        claims={"sub": subject, "roles": list(roles)},
        authenticated=authenticated,
    )


def _tiny_app(*permissions: Permission) -> FastAPI:
    """One protected route whose only behavior is the dependency decision."""
    app = FastAPI()

    @app.exception_handler(StarletteHTTPException)
    async def _unified_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {403: "forbidden", 401: "unauthorized"}.get(exc.status_code, "error")
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": str(exc.detail),
                "code": code,
                "request_id": "test-request-id",
            },
        )

    dependencies = [Depends(authz.require_permission(permission)) for permission in permissions]

    @app.get("/protected", dependencies=dependencies)
    async def _protected() -> dict[str, bool]:
        return {"ok": True}

    return app


@pytest.fixture(autouse=True)
def _default_auth_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every case starts in the documented opt-in default, without a verifier."""
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    monkeypatch.setattr(identity, "_verifier", None)


@pytest.fixture
def client() -> Any:
    """Factory for tiny apps so each case chooses its own permission."""

    def _make(*permissions: Permission) -> TestClient:
        return TestClient(_tiny_app(*permissions), raise_server_exceptions=False)

    return _make


def _resolve_principal(
    role: str | None = None,
    user_id: str | None = None,
    authorization: str | None = None,
) -> Principal:
    """Resolve the principal dependency directly, without an HTTP app."""
    dependency = authz.current_principal()
    return asyncio.run(dependency(role, user_id, authorization))


# ---------------------------------------------------------------------------
# Matrix completeness and deny-by-default helpers
# ---------------------------------------------------------------------------


def test_matrix_is_complete_and_monotonic() -> None:
    assert {permission.value for permission in authz.Permission} == {
        "analytics:read",
        "compare:read",
        "export:create",
        "ask:use",
        "import:create",
        "import:rollback",
        "data:generate",
        "views:read",
        "views:write",
        "views:share",
        "conversations:read",
        "conversations:write",
        "feedback:write",
        "feedback:review",
        "admin:audit",
    }
    assert authz.ALL_PERMISSIONS == frozenset(authz.Permission)

    viewer = authz.permissions_for(Role.VIEWER)
    analyst = authz.permissions_for(Role.ANALYST)
    administrator = authz.permissions_for(Role.ADMINISTRATOR)
    for grants in (viewer, analyst, administrator):
        assert isinstance(grants, frozenset)
    assert viewer < analyst < administrator
    assert administrator == authz.ALL_PERMISSIONS
    assert all(permission in authz.ALL_PERMISSIONS for permission in viewer | analyst)


def test_proposed_boundaries_withhold_privileged_operations() -> None:
    for permission in (
        Permission.EXPORT_CREATE,
        Permission.IMPORT_CREATE,
        Permission.VIEWS_WRITE,
        Permission.VIEWS_SHARE,
        Permission.IMPORT_ROLLBACK,
        Permission.DATA_GENERATE,
        Permission.FEEDBACK_REVIEW,
        Permission.ADMIN_AUDIT,
    ):
        assert not authz.has_permission(Role.VIEWER, permission)
    for permission in (
        Permission.IMPORT_ROLLBACK,
        Permission.DATA_GENERATE,
        Permission.FEEDBACK_REVIEW,
        Permission.ADMIN_AUDIT,
    ):
        assert not authz.has_permission(Role.ANALYST, permission)
    for permission in (
        Permission.ANALYTICS_READ,
        Permission.COMPARE_READ,
        Permission.ASK_USE,
        Permission.VIEWS_READ,
        Permission.CONVERSATIONS_READ,
        Permission.CONVERSATIONS_WRITE,
        Permission.FEEDBACK_WRITE,
    ):
        assert authz.has_permission(Role.ANALYST, permission)


@pytest.mark.parametrize(
    "role",
    [
        None,
        7,
        "",
        "   ",
        "superuser",
        "administrator,viewer",
        "viewer admin",
        "ADMINISTRATOR\nviewer",
        "x" * (authz.MAX_ROLE_HEADER_LENGTH + 1),
    ],
)
def test_unknown_roles_and_inputs_get_no_permissions(role: object) -> None:
    assert authz.permissions_for(role) == frozenset()
    assert authz.has_permission(role, Permission.ANALYTICS_READ) is False
    assert authz.enforce(role, None) is False


@pytest.mark.parametrize("permission", [None, 7, "", "admin:all", "analytics:read,"])
def test_unknown_permissions_are_denied_even_for_administrators(permission: object) -> None:
    assert authz.has_permission(Role.ADMINISTRATOR, permission) is False
    assert authz.enforce(Role.ADMINISTRATOR, permission) is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("admin", Role.ADMINISTRATOR),
        (" ADMIN ", Role.ADMINISTRATOR),
        ("Analyst", Role.ANALYST),
        ("viewer", Role.VIEWER),
        ("administrator:", None),
        ("administrator viewer", None),
    ],
)
def test_role_matching_is_exact_and_case_insensitive(raw: str, expected: Role | None) -> None:
    assert authz._coerce_role(raw) is expected  # noqa: SLF001 - deliberate contract test


# ---------------------------------------------------------------------------
# Pure ownership / sharing helper
# ---------------------------------------------------------------------------


def test_enforce_allows_owner_and_administrator_mutations() -> None:
    assert authz.enforce(Role.ANALYST, Permission.VIEWS_WRITE, "alice", "alice")
    assert authz.enforce(Role.ANALYST, Permission.VIEWS_SHARE, " alice ", "alice")
    assert authz.enforce(Role.ANALYST, Permission.VIEWS_WRITE, "José", " José ")
    assert authz.enforce(Role.ADMINISTRATOR, Permission.VIEWS_WRITE, "alice", "bob")
    assert authz.enforce(Role.ADMINISTRATOR, Permission.FEEDBACK_REVIEW)


def test_enforce_denies_foreign_or_unknown_callers() -> None:
    assert not authz.enforce(Role.VIEWER, Permission.VIEWS_WRITE, "alice", "bob")
    assert not authz.enforce(Role.VIEWER, Permission.VIEWS_WRITE, "alice", None)
    assert not authz.enforce(Role.VIEWER, Permission.VIEWS_WRITE, "alice", "")
    assert not authz.enforce(Role.VIEWER, Permission.VIEWS_WRITE, "   ", "alice")
    assert not authz.enforce(Role.ADMINISTRATOR, Permission.VIEWS_WRITE, "alice", "   ")


def test_enforce_requires_the_permission_even_for_the_owner() -> None:
    assert not authz.enforce(Role.VIEWER, Permission.EXPORT_CREATE, "alice", "alice")
    assert not authz.enforce(Role.ANALYST, Permission.IMPORT_ROLLBACK, "alice", "alice")
    assert authz.enforce(Role.VIEWER, None, "alice", "alice")
    assert authz.enforce(Role.ANALYST, Permission.EXPORT_CREATE)


# ---------------------------------------------------------------------------
# Principal resolution
# ---------------------------------------------------------------------------


def test_anonymous_defaults_to_viewer_only_when_auth_is_disabled() -> None:
    principal = _resolve_principal()
    assert principal.role is Role.VIEWER
    assert principal.caller_id == "anonymous"
    assert principal.authenticated is False


def test_provisional_header_selects_role_and_caller_when_disabled() -> None:
    principal = _resolve_principal("ANALYST", "  alice  ")
    assert principal.role is Role.ANALYST
    assert principal.caller_id == "alice"
    assert _resolve_principal("superuser", "alice").role is None
    assert _resolve_principal(" " * 200, "alice").role is None
    assert _resolve_principal(None, " " * 200).caller_id == "anonymous"


def test_enforcement_ignores_spoofed_role_header_without_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With enforcement on and auth off, a spoofed admin header grants nothing."""
    monkeypatch.setattr(config.settings, "authorization_enforced", True)

    principal = _resolve_principal("administrator", "attacker")

    assert principal.role is Role.VIEWER
    assert principal.caller_id == authz.ANONYMOUS_CALLER
    assert principal.authenticated is False
    assert not authz.has_permission(principal.role, Permission.EXPORT_CREATE)
    assert not authz.has_permission(principal.role, Permission.IMPORT_ROLLBACK)


def test_verified_claims_override_and_ignore_provisional_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    fake = _FakeVerifier(_verified(("viewer",), subject="verified-subject"))
    monkeypatch.setattr(identity, "_verifier", fake)

    principal = _resolve_principal("administrator", "spoofed-owner", "Bearer opaque")
    assert principal.role is Role.VIEWER
    assert principal.caller_id == "verified-subject"
    assert principal.authenticated is True
    assert not authz.has_permission(principal.role, Permission.EXPORT_CREATE)
    assert fake.tokens == ["opaque"]


@pytest.mark.parametrize(
    "roles",
    [(), ("unknown",), ("viewer,administrator",), ("viewer administrator",)],
)
def test_unrecognized_verified_roles_fail_closed(
    monkeypatch: pytest.MonkeyPatch, roles: tuple[str, ...]
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    monkeypatch.setattr(identity, "_verifier", _FakeVerifier(_verified(roles)))
    with pytest.raises(StarletteHTTPException) as exc:
        _resolve_principal(None, None, "Bearer opaque")
    assert exc.value.status_code == 403
    assert exc.value.detail == authz.FORBIDDEN_DETAIL


def test_verified_highest_role_and_admin_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    monkeypatch.setattr(identity, "_verifier", _FakeVerifier(_verified(("viewer", "admin"))))
    assert _resolve_principal(None, None, "Bearer opaque").role is Role.ADMINISTRATOR


def test_unauthenticated_verified_context_is_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    monkeypatch.setattr(
        identity, "_verifier", _FakeVerifier(_verified(("administrator",), authenticated=False))
    )
    with pytest.raises(StarletteHTTPException) as exc:
        _resolve_principal("administrator", None, "Bearer opaque")
    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# Dependency allow / deny through a tiny TestClient app
# ---------------------------------------------------------------------------


def _assert_unified(response: Any, status: int, code: str, detail: str) -> None:
    body = response.json()
    assert response.status_code == status
    assert set(body) == {"detail", "code", "request_id"}
    assert body["detail"] == detail
    assert body["code"] == code
    assert body["request_id"] == "test-request-id"


def test_viewer_allowed_and_privileged_denied(client: Any) -> None:
    viewer_app = client(Permission.ANALYTICS_READ)
    assert viewer_app.get("/protected").json() == {"ok": True}
    assert viewer_app.get("/protected", headers={"X-User-Role": "analyst"}).status_code == 200

    admin_app = client(Permission.ADMIN_AUDIT)
    _assert_unified(admin_app.get("/protected"), 403, "forbidden", authz.FORBIDDEN_DETAIL)
    assert admin_app.get("/protected", headers={"X-User-Role": "administrator"}).json() == {
        "ok": True
    }
    assert admin_app.get("/protected", headers={"X-User-Role": "analyst"}).status_code == 403


def test_analyst_boundaries_and_invalid_header_deny(client: Any) -> None:
    export_app = client(Permission.EXPORT_CREATE)
    assert export_app.get("/protected", headers={"X-User-Role": "analyst"}).json() == {"ok": True}
    assert export_app.get("/protected").status_code == 403

    rollback_app = client(Permission.IMPORT_ROLLBACK)
    assert rollback_app.get("/protected", headers={"X-User-Role": "analyst"}).status_code == 403
    assert rollback_app.get("/protected", headers={"X-User-Role": "administrator"}).json() == {
        "ok": True
    }

    any_app = client(Permission.ASK_USE)
    _assert_unified(
        any_app.get("/protected", headers={"X-User-Role": "administrator,viewer"}),
        403,
        "forbidden",
        authz.FORBIDDEN_DETAIL,
    )
    _assert_unified(
        any_app.get("/protected", headers={"X-User-Role": "x" * 200}),
        403,
        "forbidden",
        authz.FORBIDDEN_DETAIL,
    )


def test_verified_claims_control_dependency_when_auth_enabled(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    fake = _FakeVerifier(_verified(("viewer",)))
    monkeypatch.setattr(identity, "_verifier", fake)

    export_app = client(Permission.EXPORT_CREATE)
    _assert_unified(
        export_app.get(
            "/protected",
            headers={"X-User-Role": "administrator", "Authorization": "Bearer opaque"},
        ),
        403,
        "forbidden",
        authz.FORBIDDEN_DETAIL,
    )
    monkeypatch.setattr(identity, "_verifier", _FakeVerifier(_verified(("analyst",))))
    assert export_app.get("/protected", headers={"Authorization": "Bearer opaque"}).json() == {
        "ok": True
    }
    assert fake.tokens == ["opaque"]


def test_missing_token_is_a_unified_401_not_a_403(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    _assert_unified(
        client(Permission.ANALYTICS_READ).get("/protected"),
        401,
        "unauthorized",
        identity.MISSING_BEARER_DETAIL,
    )


def test_unknown_permission_always_denies(client: Any) -> None:
    app = FastAPI()

    @app.get("/protected", dependencies=[Depends(authz.require_permission("admin:all"))])
    async def _protected() -> dict[str, bool]:
        return {"ok": True}

    response = TestClient(app, raise_server_exceptions=False).get(
        "/protected", headers={"X-User-Role": "administrator"}
    )
    assert response.status_code == 403
    assert response.json()["detail"] == authz.FORBIDDEN_DETAIL


# ---------------------------------------------------------------------------
# No header, token or exception text leakage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "expected_status"),
    [
        ({"X-User-Role": "super-secret-role-token"}, 403),
        ({"X-User-ID": "super-secret-user-id"}, 403),
        ({"X-User-Role": "administrator", "X-User-ID": "super-secret-user-id"}, 200),
    ],
)
def test_provisional_headers_are_never_echoed(
    client: Any,
    caplog: pytest.LogCaptureFixture,
    headers: dict[str, str],
    expected_status: int,
) -> None:
    with caplog.at_level(logging.DEBUG):
        response = client(Permission.ADMIN_AUDIT).get("/protected", headers=headers)
    assert response.status_code == expected_status
    for secret in headers.values():
        assert secret not in response.text
        assert secret not in caplog.text
    assert authz.FORBIDDEN_DETAIL == "Insufficient role for this operation"


def test_verifier_exception_text_never_reaches_client_or_logs(
    client: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    monkeypatch.setattr(
        identity,
        "_verifier",
        _FakeVerifier(error=RuntimeError("leaked-super-secret-token")),
    )
    with caplog.at_level(logging.DEBUG):
        response = client(Permission.ANALYTICS_READ).get(
            "/protected", headers={"Authorization": "Bearer secret-token-value"}
        )
    assert response.status_code == 401
    assert "leaked-super-secret-token" not in response.text
    assert "secret-token-value" not in response.text
    assert "leaked-super-secret-token" not in caplog.text
    assert "secret-token-value" not in caplog.text


# ---------------------------------------------------------------------------
# Object-ownership contract used by views/feedback (U1.1 / F14)
# ---------------------------------------------------------------------------


def test_object_ownership_enforce_uses_opaque_keys_and_verified_admin_override() -> None:
    """Ownership-only enforce matches stored/caller keys and lets admins override.

    Views pass owner ids; feedback passes salted audit hashes. Both are opaque
    keys to ``enforce``; only a verified administrator role overrides a foreign
    key, never a client-supplied role string.
    """
    stored_owner = "a" * 64
    same_caller = "a" * 64
    foreign_caller = "b" * 64

    assert authz.enforce(Role.VIEWER, None, resource_owner=stored_owner, caller_id=same_caller)
    assert not authz.enforce(
        Role.VIEWER, None, resource_owner=stored_owner, caller_id=foreign_caller
    )
    assert authz.enforce(
        "administrator", None, resource_owner=stored_owner, caller_id=foreign_caller
    )
    assert not authz.enforce(
        "spoofed-administrator", None, resource_owner=stored_owner, caller_id=foreign_caller
    )
    assert not authz.enforce(Role.VIEWER, None, resource_owner=stored_owner, caller_id=None)
