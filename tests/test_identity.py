"""Hermetic tests for the OIDC identity scaffold (Phase 4 P0, ADR-0001).

No network, database, model or JWT library is used: the verifier is replaced by
in-process fakes and ``Settings`` objects are built directly. No custom pytest
marker is needed. HTTP tests drive ``main.app`` in-process with the existing
error handlers, so they also check the unified error contract.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

import config
import identity
import main
from config import Settings


def _settings(**overrides: object) -> Settings:
    """Build a valid Settings instance with selected fields overridden."""
    values: dict[str, object] = {"database_password": "test-only-not-a-real-password"}
    values.update(overrides)
    return Settings(**values)


def _oidc_values(**overrides: object) -> dict[str, object]:
    """Non-secret placeholder OIDC values that pass enabled-mode validation."""
    values: dict[str, object] = {
        "auth_enabled": True,
        "oidc_issuer_url": "https://idp.example.invalid/tenant",
        "oidc_audience": "hotel-rag-api",
        "oidc_client_id": "hotel-rag-frontend",
        "oidc_jwks_url": "https://idp.example.invalid/tenant/.well-known/jwks.json",
    }
    values.update(overrides)
    return values


class _FakeVerifier:
    """Records verified tokens and returns a fixed result or failure."""

    def __init__(
        self,
        result: identity.IdentityContext | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.tokens: list[str] = []

    def verify(self, token: str) -> identity.IdentityContext:
        self.tokens.append(token)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def _verified_context(roles: tuple[str, ...] = ()) -> identity.IdentityContext:
    return identity.IdentityContext(
        subject="alice",
        roles=roles,
        claims={"sub": "alice", "roles": list(roles), "email": "private@example.invalid"},
        token_id="token-1",
        authenticated=True,
    )


def _resolve_roles(
    dependency: Callable[[identity.IdentityContext], Awaitable[identity.IdentityContext]],
    header: str = "Bearer test-token",
) -> identity.IdentityContext:
    """Resolve a role dependency through current_identity and a fake verifier."""

    async def _run() -> identity.IdentityContext:
        resolved = await identity.current_identity(header)
        return await dependency(resolved)

    return asyncio.run(_run())


@pytest.fixture(autouse=True)
def default_auth_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every case in the documented opt-in default, with no fake verifier."""
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    monkeypatch.setattr(identity, "_verifier", None)


@pytest.fixture
def client() -> TestClient:
    """In-process client; lifespan is not started, so no services are needed."""
    return TestClient(main.app, raise_server_exceptions=False)


def _assert_unified_error(response: Any, code: str, detail: str) -> None:
    """Check the shared ErrorResponse shape without leaking the token."""
    body = response.json()
    assert set(body) == {"detail", "code", "request_id"}
    assert body["detail"] == detail
    assert body["code"] == code
    assert isinstance(body["request_id"], str) and body["request_id"]


# ---------------------------------------------------------------------------
# Disabled mode (default)
# ---------------------------------------------------------------------------


def test_disabled_mode_returns_anonymous_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    assert identity.get_verifier().__class__ is identity.NoopVerifier

    context = asyncio.run(identity.current_identity("Bearer any-token"))
    assert context == identity.anonymous_identity()
    assert context.to_dict() == {
        "subject": "anonymous",
        "roles": [],
        "claims": {},
        "token_id": None,
        "authenticated": False,
    }


def test_disabled_mode_direct_verification_fails_closed() -> None:
    with pytest.raises(identity.AuthError) as exc:
        identity.verify_bearer_token("any-token")
    assert exc.value.detail == identity.AUTH_NOT_CONFIGURED_DETAIL
    assert "any-token" not in str(exc.value)


def test_auth_me_is_safe_while_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    response = client.get(f"{config.settings.api_prefix}/auth/me")
    assert response.status_code == 200
    assert response.json() == {
        "subject": "anonymous",
        "roles": [],
        "claims": {},
        "token_id": None,
        "authenticated": False,
    }


def test_auth_me_ignores_bearer_header_while_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    response = client.get(
        f"{config.settings.api_prefix}/auth/me",
        headers={"Authorization": "Bearer ignored-token"},
    )
    assert response.status_code == 200
    assert response.json()["subject"] == "anonymous"
    assert "ignored-token" not in response.text


# ---------------------------------------------------------------------------
# Enabled mode: 401s without echoing tokens
# ---------------------------------------------------------------------------


def test_auth_me_requires_bearer_when_enabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    response = client.get(f"{config.settings.api_prefix}/auth/me")
    assert response.status_code == 401
    _assert_unified_error(response, "unauthorized", identity.MISSING_BEARER_DETAIL)
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.headers["X-Request-ID"]


@pytest.mark.parametrize(
    "header",
    ["Basic super-secret-token", "Bearer first second", "Bearer ", "bearer"],
)
def test_malformed_authorization_headers_are_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    response = client.get(
        f"{config.settings.api_prefix}/auth/me", headers={"Authorization": header}
    )
    assert response.status_code == 401
    _assert_unified_error(response, "unauthorized", identity.MISSING_BEARER_DETAIL)
    assert "super-secret-token" not in response.text


def test_unverifiable_token_uses_fixed_message(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    response = client.get(
        f"{config.settings.api_prefix}/auth/me",
        headers={"Authorization": "Bearer super-secret-token"},
    )
    assert response.status_code == 401
    _assert_unified_error(response, "unauthorized", identity.JWT_LIBRARY_REQUIRED_DETAIL)
    assert "super-secret-token" not in response.text


def test_verifier_failure_never_echoes_its_exception_text(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    monkeypatch.setattr(
        identity,
        "_verifier",
        _FakeVerifier(error=identity.AuthError("leaked super-secret-token")),
    )
    response = client.get(
        f"{config.settings.api_prefix}/auth/me",
        headers={"Authorization": "Bearer super-secret-token"},
    )
    assert response.status_code == 401
    _assert_unified_error(response, "unauthorized", identity.INVALID_TOKEN_DETAIL)
    assert "super-secret-token" not in response.text


def test_verified_context_exposes_only_safe_fields(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    fake = _FakeVerifier(result=_verified_context(("admin",)))
    monkeypatch.setattr(identity, "_verifier", fake)

    response = client.get(
        f"{config.settings.api_prefix}/auth/me",
        headers={"Authorization": "Bearer opaque-handle"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "subject": "alice",
        "roles": ["admin"],
        "claims": {"sub": "alice", "roles": ["admin"]},
        "token_id": "token-1",
        "authenticated": True,
    }
    assert fake.tokens == ["opaque-handle"]
    assert "private@example.invalid" not in response.text
    assert "opaque-handle" not in response.text


# ---------------------------------------------------------------------------
# Role dependency
# ---------------------------------------------------------------------------


def test_require_roles_allows_and_denies_with_fake_verifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    fake = _FakeVerifier(result=_verified_context(("admin",)))
    monkeypatch.setattr(identity, "_verifier", fake)

    allowed = _resolve_roles(identity.require_roles("viewer", "ADMIN"))
    assert allowed.subject == "alice"
    assert fake.tokens == ["test-token"]

    with pytest.raises(HTTPException) as exc:
        _resolve_roles(identity.require_roles("administrator"))
    assert exc.value.status_code == 403
    assert exc.value.detail == identity.ROLE_FORBIDDEN_DETAIL


def test_require_roles_denies_by_default_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", True)
    monkeypatch.setattr(identity, "_verifier", _FakeVerifier(result=_verified_context()))
    with pytest.raises(HTTPException) as exc:
        _resolve_roles(identity.require_roles())
    assert exc.value.status_code == 403


def test_require_roles_is_documented_noop_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.settings, "auth_enabled", False)
    assert _resolve_roles(identity.require_roles("admin")).subject == "anonymous"


# ---------------------------------------------------------------------------
# Config validation and public-path helpers
# ---------------------------------------------------------------------------


def test_auth_defaults_are_opt_in_and_safe() -> None:
    settings = _settings()
    assert settings.auth_enabled is False
    assert settings.oidc_issuer_url is None
    assert settings.oidc_allowed_algorithms == ["RS256"]
    assert settings.oidc_claim_subject == "sub"
    assert settings.oidc_claim_roles == "roles"
    assert settings.oidc_clock_skew_seconds == 60
    assert identity.is_auth_optional_path(" /api/v1/health/live ")
    assert identity.is_auth_optional_path("/docs")
    assert identity.is_auth_optional_path("/metrics")
    assert not identity.is_auth_optional_path(f"{settings.api_prefix}/ask")


def test_enabled_auth_accepts_valid_oidc_settings() -> None:
    settings = _settings(**_oidc_values())
    assert settings.auth_enabled is True
    assert settings.oidc_issuer_url == "https://idp.example.invalid/tenant"
    assert settings.oidc_jwks_url.endswith("/.well-known/jwks.json")
    assert f"{settings.api_prefix}/health/live" in settings.auth_optional_paths


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("oidc_issuer_url", None),
        ("oidc_audience", ""),
        ("oidc_client_id", "  "),
        ("oidc_jwks_url", None),
        ("oidc_issuer_url", "http://idp.example.invalid/tenant"),
        ("oidc_jwks_url", "/relative/jwks.json"),
    ],
)
def test_enabled_auth_rejects_incomplete_or_insecure_settings(
    field: str, value: object
) -> None:
    with pytest.raises(ValueError, match=field.upper()):
        _settings(**_oidc_values(**{field: value}))


def test_validation_errors_name_the_field_without_echoing_values() -> None:
    with pytest.raises(ValidationError) as exc:
        _settings(**_oidc_values(oidc_issuer_url="http://secret-host.example.invalid"))
    # Inspect our validator's message, not Pydantic's repr of the whole input.
    messages = [error["msg"] for error in exc.value.errors()]
    assert any("OIDC_ISSUER_URL" in message for message in messages)
    assert all("secret-host" not in message for message in messages)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("oidc_allowed_algorithms", []),
        ("oidc_allowed_algorithms", ["none"]),
        ("oidc_allowed_algorithms", [" "]),
        ("oidc_clock_skew_seconds", -1),
        ("oidc_clock_skew_seconds", 301),
        ("oidc_claim_subject", ""),
        ("oidc_claim_roles", "  "),
        ("auth_optional_paths", ["relative/path"]),
    ],
)
def test_invalid_supporting_auth_settings_are_rejected(
    field: str, value: object
) -> None:
    with pytest.raises(ValueError):
        _settings(**{field: value})


def test_optional_paths_always_include_health_docs_and_metrics() -> None:
    settings = _settings(auth_optional_paths=["/custom/public"])
    assert "/custom/public" in settings.auth_optional_paths
    for path in ("/docs", "/metrics", f"{settings.api_prefix}/health"):
        assert path in settings.auth_optional_paths
