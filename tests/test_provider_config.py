"""Config-surface tests for the provider abstraction (ADR-0006).

Settings are built directly and the Ollama constructor helpers are exercised
against in-process fakes, so no model, network or database is involved. No
custom pytest marker is needed.
"""

import math
from urllib.parse import unquote, urlparse

import httpx
import pytest
from sqlalchemy.engine import make_url

import rag
from config import Settings, settings


def _settings(**overrides: object) -> Settings:
    """Build a valid Settings instance with selected fields overridden."""
    values: dict[str, object] = {"database_password": "test-only-not-a-real-password"}
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ollama_temperature", -0.1),
        ("ollama_temperature", 2.1),
        ("ollama_temperature", math.nan),
        ("ollama_request_timeout_seconds", 0.0),
        ("ollama_request_timeout_seconds", -5.0),
        ("ollama_request_timeout_seconds", math.inf),
        ("ollama_max_retries", -1),
        ("ollama_max_retries", 6),
        ("rag_retrieval_k", 0),
        ("rag_retrieval_k", 21),
        ("ollama_max_tokens", 0),
        ("ollama_embedding_dimensions", 0),
    ],
)
def test_invalid_provider_settings_are_rejected(field: str, value: object) -> None:
    """Out-of-range runtime values fail validation instead of reaching the SDK."""
    with pytest.raises(ValueError):
        _settings(**{field: value})


def test_none_optional_limits_and_blank_keep_alive_are_accepted() -> None:
    """Unset token/dimension limits and a blank keep-alive use SDK defaults."""
    config = _settings(
        ollama_max_tokens=None,
        ollama_embedding_dimensions=None,
        ollama_keep_alive="  ",
    )
    assert config.ollama_max_tokens is None
    assert config.ollama_embedding_dimensions is None
    assert config.ollama_keep_alive is None


def test_only_ollama_provider_is_accepted() -> None:
    """Other providers are rejected with a clear, ADR-referencing error."""
    assert _settings().llm_provider == "ollama"
    assert _settings(llm_provider=" OLLAMA ").llm_provider == "ollama"
    with pytest.raises(ValueError, match="not implemented"):
        _settings(llm_provider="openai")


def test_default_provider_values_are_safe() -> None:
    """Documented defaults are within the validated ranges."""
    config = _settings()
    assert config.ollama_temperature == 0.0
    assert config.ollama_request_timeout_seconds == 120.0
    assert config.ollama_max_retries == 2
    assert config.rag_retrieval_k == 4
    assert config.ollama_max_tokens is None


class _FakeEmbeddings:
    """Records constructor kwargs; never embeds anything."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeLLM:
    """Records constructor kwargs; never generates anything."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


def test_embedding_helper_passes_only_supported_configured_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Embeddings get model/URL/temperature plus the real HTTP client timeout."""
    calls: list[dict] = []

    def fake_embeddings(**kwargs: object) -> _FakeEmbeddings:
        calls.append(dict(kwargs))
        return _FakeEmbeddings(**kwargs)

    monkeypatch.setattr(rag, "OllamaEmbeddings", fake_embeddings)
    monkeypatch.setattr(settings, "ollama_embedding_model", "embed-x:latest")
    monkeypatch.setattr(settings, "ollama_base_url", "http://example.invalid:11434")
    monkeypatch.setattr(settings, "ollama_temperature", 0.25)
    monkeypatch.setattr(settings, "ollama_request_timeout_seconds", 30.5)
    monkeypatch.setattr(settings, "ollama_keep_alive", "10m")
    monkeypatch.setattr(settings, "ollama_embedding_dimensions", 768)

    built = rag._build_embeddings()

    assert isinstance(built, _FakeEmbeddings)
    assert calls == [
        {
            "model": "embed-x:latest",
            "base_url": "http://example.invalid:11434",
            "temperature": 0.25,
            "client_kwargs": {"timeout": 30.5},
        }
    ]
    # OllamaEmbeddings has no keep_alive field; forwarding it would fail.
    assert "keep_alive" not in calls[0]
    assert "embedding_dimensions" not in calls[0]


def test_llm_helper_passes_only_supported_configured_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generation gets keep-alive plus model/URL/temperature/token limit."""
    calls: list[dict] = []

    def fake_llm(**kwargs: object) -> _FakeLLM:
        calls.append(dict(kwargs))
        return _FakeLLM(**kwargs)

    monkeypatch.setattr(rag, "OllamaLLM", fake_llm)
    monkeypatch.setattr(settings, "ollama_llm_model", "llm-x:latest")
    monkeypatch.setattr(settings, "ollama_base_url", "http://example.invalid:11434")
    monkeypatch.setattr(settings, "ollama_temperature", 0.25)
    monkeypatch.setattr(settings, "ollama_keep_alive", "10m")
    monkeypatch.setattr(settings, "ollama_request_timeout_seconds", 30.5)
    monkeypatch.setattr(settings, "ollama_max_tokens", 512)
    monkeypatch.setattr(settings, "ollama_max_retries", 4)

    built = rag._build_llm()

    assert isinstance(built, _FakeLLM)
    assert calls == [
        {
            "model": "llm-x:latest",
            "base_url": "http://example.invalid:11434",
            "temperature": 0.25,
            "keep_alive": "10m",
            "num_predict": 512,
            "client_kwargs": {"timeout": 30.5},
        }
    ]
    # The SDK has no timeout/max_retries constructor fields: the timeout goes
    # through client_kwargs and retries are bounded at the chain boundary.
    assert "max_retries" not in calls[0]


def test_generation_retries_only_transient_errors_with_a_bounded_attempt_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F23: a dropped connection is retried, exhausted retries propagate."""
    calls: list[dict] = []

    class _FlakyChain:
        def invoke(self, inputs: dict) -> dict[str, str]:
            calls.append(dict(inputs))
            if len(calls) < 3:
                raise httpx.ConnectError("simulated Ollama connection drop")
            return {"answer": "recovered"}

    monkeypatch.setattr(settings, "ollama_max_retries", 2)
    assert rag._invoke_qa_chain(_FlakyChain(), {"input": "question"}) == {"answer": "recovered"}
    assert len(calls) == 3

    calls.clear()

    class _AlwaysFailingChain:
        def invoke(self, inputs: dict) -> dict[str, str]:
            calls.append(dict(inputs))
            raise httpx.ReadTimeout("simulated stalled Ollama response")

    monkeypatch.setattr(settings, "ollama_max_retries", 1)
    with pytest.raises(httpx.ReadTimeout):
        rag._invoke_qa_chain(_AlwaysFailingChain(), {"input": "question"})
    assert len(calls) == 2  # one initial attempt plus one bounded retry


def test_generation_never_retries_application_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bad prompt/chain error is not a network blip and must fail immediately."""
    calls: list[int] = []

    class _BrokenChain:
        def invoke(self, inputs: dict) -> dict[str, str]:
            calls.append(1)
            raise ValueError("bad chain input")

    monkeypatch.setattr(settings, "ollama_max_retries", 5)
    with pytest.raises(ValueError, match="bad chain input"):
        rag._invoke_qa_chain(_BrokenChain(), {"input": "question"})
    assert len(calls) == 1


def test_helpers_skip_unset_optional_constructor_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """None values are omitted so the pinned SDK applies its own defaults."""
    embedding_calls: list[dict] = []
    llm_calls: list[dict] = []
    monkeypatch.setattr(
        rag,
        "OllamaEmbeddings",
        lambda **kwargs: embedding_calls.append(dict(kwargs)) or _FakeEmbeddings(**kwargs),
    )
    monkeypatch.setattr(
        rag,
        "OllamaLLM",
        lambda **kwargs: llm_calls.append(dict(kwargs)) or _FakeLLM(**kwargs),
    )
    monkeypatch.setattr(settings, "ollama_keep_alive", None)
    monkeypatch.setattr(settings, "ollama_max_tokens", None)

    rag._build_embeddings()
    rag._build_llm()

    assert "keep_alive" not in embedding_calls[0]
    assert "keep_alive" not in llm_calls[0]
    assert "num_predict" not in llm_calls[0]


def test_retrieval_uses_configured_k(monkeypatch: pytest.MonkeyPatch) -> None:
    """The configured k reaches the store; an explicit k still overrides it."""
    calls: list[int] = []

    class FakeStore:
        def similarity_search_with_score(self, query: str, k: int) -> list:
            calls.append(k)
            return []

    monkeypatch.setattr(settings, "rag_retrieval_k", 7)
    monkeypatch.setattr(rag, "vector_store", FakeStore())

    assert rag._search_with_scores("any question") == []
    rag._search_with_scores("any question", k=2)

    assert calls == [7, 2]


# ---------------------------------------------------------------------------
# Database URL and enforcement-flag safety (UPDATE_PLAN F5 / F13)
# ---------------------------------------------------------------------------


def test_database_url_percent_encodes_special_character_credentials() -> None:
    """Reserved characters in userinfo cannot change how SQLAlchemy parses it."""
    config = _settings(
        database_user="user@name",
        database_password="p@ss/w:rd?#with space",
        database_host="db.example.invalid",
        database_port=5433,
        database_name="hotel_db",
    )

    url = config.database_url

    assert isinstance(url, str)
    assert url == (
        "postgresql://user%40name:p%40ss%2Fw%3Ard%3F%23with%20space"
        "@db.example.invalid:5433/hotel_db"
    )
    parsed = urlparse(url)
    assert unquote(parsed.username or "") == "user@name"
    assert unquote(parsed.password or "") == "p@ss/w:rd?#with space"
    assert parsed.hostname == "db.example.invalid"
    assert parsed.port == 5433

    # SQLAlchemy (and therefore Alembic) recovers the original credentials.
    engine_url = make_url(url)
    assert engine_url.username == "user@name"
    assert engine_url.password == "p@ss/w:rd?#with space"


def test_database_url_keeps_string_type_and_empty_password_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers such as migrations/env.py and data_gen.py still receive a str."""
    monkeypatch.setattr(settings, "database_password", "")

    assert settings.database_url == "postgresql://postgres:@localhost:5432/hotel_db"


def test_authorization_enforcement_requires_verified_identity() -> None:
    """The unsafe AUTH_ENABLED=false + AUTHORIZATION_ENFORCED=true pair fails at startup."""
    with pytest.raises(ValueError, match="AUTH_ENABLED"):
        _settings(authorization_enforced=True, auth_enabled=False)

    default = _settings()
    assert default.auth_enabled is False
    assert default.authorization_enforced is False


# ---------------------------------------------------------------------------
# F19: startup secret policy (names only, no values in errors)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "password",
    ["", "   ", "changeme", "your_database_password", "EXAMPLE_PASSWORD", "<from-vault>"],
)
def test_placeholder_database_password_fails_startup(password: str) -> None:
    """secret_policy() rejects placeholders copied from .env.example/defaults."""
    with pytest.raises(ValueError, match="DATABASE_PASSWORD") as excinfo:
        _settings(database_password=password)
    if password.strip():  # the empty-string check is trivially contained in any text
        assert password.strip() not in str(excinfo.value)


def test_optional_feedback_salt_can_stay_empty() -> None:
    """The conservative rule requires only the database secret while auth is off."""
    config = _settings(database_password="generated-secret-9f3a", auth_enabled=False)
    assert config.database_password == "generated-secret-9f3a"
    # No FEEDBACK_SESSION_SALT is present in _settings; that is intentional.
