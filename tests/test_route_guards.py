"""Hermetic tests for the opt-in route guards wired in main.py.

No database, network, Ollama, FAISS or JWT library is used. Identity is
supplied by in-process fake verifiers and the in-memory view/feedback stores
are reset per case. No custom pytest marker is needed.

Covered contract:
  * both flags OFF (default) -> every endpoint behaves exactly as before;
  * AUTHORIZATION_ENFORCED with no verified identity -> fail closed;
  * verified principal with the right role -> allowed, wrong role -> 403;
  * X-User-Role cannot spoof a role (or a tenant) when auth_enabled=True;
  * TENANT_ISOLATION_ENFORCED with no verified claims -> 503; cross-tenant
    selection -> 403; public probes stay reachable.
"""

import identity
import pytest
from fastapi.testclient import TestClient

import config
import feedback
import main
import views

_API = config.settings.api_prefix
_AUTH_HEADERS = {"Authorization": "Bearer fake-verified-token"}


class _FakeVerifier:
    """Return one fixed verified context, without any cryptography or I/O."""

    def __init__(self, context: identity.IdentityContext) -> None:
        self.context = context
        self.tokens: list[str] = []

    def verify(self, token: str) -> identity.IdentityContext:
        self.tokens.append(token)
        return self.context


def _verified(
    roles: tuple[str, ...] = (),
    *,
    subject: str = "alice",
    tenant_id: str | None = None,
    property_id: str | None = None,
) -> identity.IdentityContext:
    """Build an authenticated context with only safe, allowlisted claim keys."""
    claims: dict[str, object] = {"sub": subject, "roles": list(roles)}
    if tenant_id is not None:
        claims["tenant_id"] = tenant_id
    if property_id is not None:
        claims["property_id"] = property_id
    return identity.IdentityContext(
        subject=subject,
        roles=roles,
        claims=claims,
        token_id="fake-token-id",
        authenticated=True,
    )


def _install(context: identity.IdentityContext, monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable auth and install a fake verifier returning ``context``."""
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    monkeypatch.setattr(identity, "_verifier", _FakeVerifier(context))


def _assert_error(response: object, status: int, code: str, detail: str) -> None:
    """Check the unified ErrorResponse shape with no raw input echoed back."""
    assert response.status_code == status  # type: ignore[attr-defined]
    body = response.json()  # type: ignore[attr-defined]
    assert set(body) == {"detail", "code", "request_id"}
    assert body["code"] == code
    assert body["detail"] == detail
    assert isinstance(body["request_id"], str) and body["request_id"]


@pytest.fixture(autouse=True)
def _opt_in_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every case starts with both flags off and no verifier installed."""
    monkeypatch.setattr(config.settings, "authorization_enforced", False)
    monkeypatch.setattr(config.settings, "tenant_isolation_enforced", False)
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    monkeypatch.setattr(identity, "_verifier", None)
    monkeypatch.setattr(views, "view_store", views.ViewStore())
    monkeypatch.setattr(feedback, "feedback_store", feedback.FeedbackStore())


@pytest.fixture
def client() -> TestClient:
    """In-process client; lifespan is not started, so no services are needed."""
    return TestClient(main.app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# Flags OFF: unchanged behavior
# ---------------------------------------------------------------------------


def test_flags_off_leave_endpoints_open(client: TestClient) -> None:
    assert client.get(f"{_API}/views").status_code == 200
    assert client.post(f"{_API}/views", json={"name": "Open"}).status_code == 200
    # analyst/admin-only endpoints stay open too, exactly as before wiring.
    assert client.get(f"{_API}/feedback").status_code == 200
    assert client.get(f"{_API}/imports").status_code == 200
    assert client.get(f"{_API}/conversations").status_code == 200


def test_flags_off_ignore_spoofed_headers(client: TestClient) -> None:
    """Provisional headers keep their documented, pre-wiring meaning."""
    response = client.post(
        f"{_API}/views",
        json={"name": "Provisional"},
        headers={"X-User-ID": "alice", "X-User-Role": "administrator", "X-Tenant-ID": "other"},
    )
    assert response.status_code == 200
    assert response.json()["owner"] == "alice"


# ---------------------------------------------------------------------------
# Authorization flag
# ---------------------------------------------------------------------------


def test_authorization_flag_fails_closed_without_identity(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    # No verifier is installed: the scaffold's JWKSVerifier rejects every token.
    _assert_error(client.get(f"{_API}/views"), 401, "unauthorized", identity.MISSING_BEARER_DETAIL)
    _assert_error(
        client.get(f"{_API}/views", headers={"Authorization": "Bearer forged"}),
        401,
        "unauthorized",
        identity.JWT_LIBRARY_REQUIRED_DETAIL,
    )


def test_authorization_flag_provisional_mode_defaults_to_viewer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    _assert_error(
        client.get(f"{_API}/feedback"),
        403,
        "forbidden",
        "Insufficient role for this operation",
    )
    assert client.get(f"{_API}/views").status_code == 200


def test_verified_role_allows_only_its_permissions(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    _install(_verified(("analyst",)), monkeypatch)
    assert (
        client.post(f"{_API}/views", json={"name": "Allowed"}, headers=_AUTH_HEADERS).status_code
        == 200
    )

    _install(_verified(("administrator",)), monkeypatch)
    assert client.get(f"{_API}/feedback", headers=_AUTH_HEADERS).status_code == 200
    assert client.get(f"{_API}/imports", headers=_AUTH_HEADERS).status_code == 200


def test_wrong_verified_role_is_forbidden(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    _install(_verified(("viewer",)), monkeypatch)
    _assert_error(
        client.post(f"{_API}/views", json={"name": "Denied"}, headers=_AUTH_HEADERS),
        403,
        "forbidden",
        "Insufficient role for this operation",
    )
    _assert_error(
        client.get(f"{_API}/feedback", headers=_AUTH_HEADERS),
        403,
        "forbidden",
        "Insufficient role for this operation",
    )


def test_spoofed_role_header_cannot_escalate_with_auth_enabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    _install(_verified(("viewer",)), monkeypatch)
    _assert_error(
        client.post(
            f"{_API}/views",
            json={"name": "Spoofed"},
            headers={**_AUTH_HEADERS, "X-User-Role": "administrator", "X-User-ID": "alice"},
        ),
        403,
        "forbidden",
        "Insufficient role for this operation",
    )
    # A verified analyst is allowed even if a client sends a lower role header.
    _install(_verified(("analyst",)), monkeypatch)
    assert (
        client.post(
            f"{_API}/views",
            json={"name": "Verified analyst"},
            headers={**_AUTH_HEADERS, "X-User-Role": "viewer"},
        ).status_code
        == 200
    )


def test_provisional_role_header_cannot_escalate_when_enforcement_is_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AUTHORIZATION_ENFORCED=true with AUTH_ENABLED=false never trusts X-User-Role."""
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    spoofed = {"X-User-Role": "administrator", "X-User-ID": "attacker"}

    for method, path, body in (
        ("GET", f"{_API}/feedback", None),
        ("GET", f"{_API}/feedback/summary", None),
        ("GET", f"{_API}/imports", None),
        ("POST", f"{_API}/export", {}),
        ("POST", f"{_API}/imports/imp-1/rollback", {}),
        ("POST", f"{_API}/generate-data", None),
    ):
        response = (
            client.get(path, headers=spoofed)
            if method == "GET"
            else client.post(path, json=body, headers=spoofed)
        )
        _assert_error(response, 403, "forbidden", "Insufficient role for this operation")

    # Viewer-only reads are unaffected; the escalation path is what closes.
    assert client.get(f"{_API}/views", headers=spoofed).status_code == 200


# ---------------------------------------------------------------------------
# Tenant flag
# ---------------------------------------------------------------------------


def test_tenant_flag_fails_closed_without_verified_claims(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "tenant_isolation_enforced", True)
    # Auth disabled: current_identity is anonymous, so there is no verified
    # claim to scope by, regardless of a spoofed tenant header.
    _assert_error(
        client.get(f"{_API}/views", headers={"X-Tenant-ID": "acme"}),
        503,
        "service_unavailable",
        "Tenant scope is unavailable",
    )
    # Auth enabled but no token: also unavailable, never an implicit allow.
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    _assert_error(
        client.get(f"{_API}/views"),
        503,
        "service_unavailable",
        "Tenant scope is unavailable",
    )


def test_verified_tenant_allows_matching_scope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "tenant_isolation_enforced", True)
    _install(_verified(("viewer",), tenant_id="acme", property_id="p1"), monkeypatch)
    assert (
        client.get(
            f"{_API}/views",
            headers={**_AUTH_HEADERS, "X-Tenant-ID": "acme", "X-Property-ID": "p1"},
        ).status_code
        == 200
    )
    # Omitting the tenant headers does not select a foreign scope either.
    assert client.get(f"{_API}/views", headers=_AUTH_HEADERS).status_code == 200


def test_cross_tenant_selection_is_denied(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "tenant_isolation_enforced", True)
    _install(_verified(("viewer",), tenant_id="acme", property_id="p1"), monkeypatch)
    _assert_error(
        client.get(f"{_API}/views", headers={**_AUTH_HEADERS, "X-Tenant-ID": "other"}),
        403,
        "forbidden",
        "Cross-tenant access denied",
    )
    _assert_error(
        client.get(
            f"{_API}/views",
            headers={**_AUTH_HEADERS, "X-Tenant-ID": "acme", "X-Property-ID": "p2"},
        ),
        403,
        "forbidden",
        "Cross-tenant access denied",
    )


def test_public_paths_stay_open_with_both_flags_on(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    monkeypatch.setattr(config.settings, "tenant_isolation_enforced", True)
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    assert client.get(f"{_API}/health/live").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_both_flags_fail_closed_together(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "authorization_enforced", True)
    monkeypatch.setattr(config.settings, "tenant_isolation_enforced", True)
    _install(_verified(("viewer",), tenant_id="acme"), monkeypatch)
    _assert_error(
        client.post(
            f"{_API}/views",
            json={"name": "Both flags"},
            headers={**_AUTH_HEADERS, "X-User-Role": "administrator", "X-Tenant-ID": "acme"},
        ),
        403,
        "forbidden",
        "Insufficient role for this operation",
    )
    _assert_error(
        client.get(
            f"{_API}/views",
            headers={**_AUTH_HEADERS, "X-Tenant-ID": "foreign", "X-User-Role": "administrator"},
        ),
        403,
        "forbidden",
        "Cross-tenant access denied",
    )
