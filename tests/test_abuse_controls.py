"""Hermetic tests for provisional abuse controls (rate limit, quota, audit).

No database, model or network service is used. The limiter and quota accept an
injected clock, and the single HTTP test drives ``main.app`` in-process with a
small limiter instance. Environment values come from ``tests/conftest.py``.
"""

import json
import logging
import re

import abuse
import pytest
from fastapi.testclient import TestClient

import config
import main
import rag
import sessions


class _FakeClock:
    """Deterministic monotonic/epoch clock for window tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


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


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


def test_rate_limiter_enforces_burst_and_sliding_windows() -> None:
    clock = _FakeClock()
    limiter = abuse.RateLimiter(requests_per_minute=3, burst=2, clock=clock)

    assert limiter.check("caller").allowed
    assert limiter.check("caller").allowed

    denied = limiter.check("caller")
    assert not denied.allowed
    assert 0 < denied.retry_after <= abuse.BURST_WINDOW_SECONDS

    # One second later the burst window is clear, but the minute window still
    # holds the two earlier hits, so exactly one more request is admitted.
    clock.advance(1.0)
    assert limiter.check("caller").allowed
    assert not limiter.check("caller").allowed

    # A different caller has an independent budget.
    assert limiter.check("other").allowed

    # After the full minute window elapses every timestamp has aged out.
    clock.advance(abuse.RATE_WINDOW_SECONDS)
    assert limiter.check("caller").allowed


def test_rate_limiter_can_be_disabled_and_reset() -> None:
    clock = _FakeClock()
    disabled = abuse.RateLimiter(requests_per_minute=0, burst=1, clock=clock)
    for _ in range(20):
        assert disabled.check("caller").allowed

    limiter = abuse.RateLimiter(requests_per_minute=1, burst=1, clock=clock)
    assert limiter.check("caller").allowed
    assert not limiter.check("caller").allowed
    limiter.reset()
    assert limiter.check("caller").allowed


def test_health_and_docs_paths_are_rate_limit_exempt() -> None:
    prefix = config.settings.api_prefix
    for path in (
        f"{prefix}/health",
        f"{prefix}/health/live",
        f"{prefix}/health/ready",
        "/docs",
        "/redoc",
        "/openapi.json",
    ):
        assert abuse.is_rate_limit_exempt(path), path

    for path in (f"{prefix}/ask", f"{prefix}/imports", "/compare"):
        assert not abuse.is_rate_limit_exempt(path), path


def test_rate_limited_response_uses_unified_429_body(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        main,
        "rate_limiter",
        abuse.RateLimiter(requests_per_minute=1, burst=1, clock=_FakeClock()),
    )
    path = f"{config.settings.api_prefix}/ask"
    payload = {"question": "What was July revenue?"}

    first = client.post(path, json=payload)
    assert first.status_code in {200, 503}  # RAG is disabled in tests

    second = client.post(path, json=payload)
    assert second.status_code == 429
    body = second.json()
    assert set(body) == {"detail", "code", "request_id"}
    assert body["code"] == "rate_limited"
    assert body["detail"] == abuse.RATE_LIMIT_DETAIL
    assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
    assert second.headers["X-Request-ID"] == body["request_id"]
    assert int(second.headers["Retry-After"]) >= 1
    assert "Traceback" not in second.text

    # Exempt probes remain usable after the budget is exhausted.
    assert client.get(f"{config.settings.api_prefix}/health/live").status_code == 200


def test_disabled_rate_limit_config_skips_enforcement(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.settings, "rate_limit_requests_per_minute", 0)
    monkeypatch.setattr(
        main,
        "rate_limiter",
        abuse.RateLimiter(requests_per_minute=1, burst=1, clock=_FakeClock()),
    )
    path = f"{config.settings.api_prefix}/ask"
    for _ in range(3):
        assert client.post(path, json={"question": "What was July revenue?"}).status_code != 429


# ---------------------------------------------------------------------------
# Model token quota
# ---------------------------------------------------------------------------


def test_estimated_tokens_are_bounded_and_non_negative() -> None:
    assert abuse.estimate_tokens("", "") == 0
    # 40 + newline + 40 = 81 chars; ceil(81 / 4) = 21
    assert abuse.estimate_tokens("x" * 40, "y" * 40) == 21
    assert abuse.estimate_tokens("hello") >= 1


def test_token_quota_exceeded_and_resets_at_utc_midnight() -> None:
    clock = _FakeClock(86_400.0 + 100.0)  # day 1, 00:01:40 UTC
    quota = abuse.TokenQuota(daily_token_limit=10, clock=clock)

    first = quota.check("caller", 6)
    assert first.allowed and first.used == 6 and first.limit == 10

    denied = quota.check("caller", 5)
    assert not denied.allowed and denied.used == 6  # no partial consumption

    clock.advance(86_400.0)  # day 2: usage resets
    after_reset = quota.check("caller", 5)
    assert after_reset.allowed and after_reset.used == 5
    assert after_reset.reset_at == (2 + 1) * 86_400.0


def test_token_quota_zero_limit_disables_accounting() -> None:
    quota = abuse.TokenQuota(daily_token_limit=0, clock=_FakeClock())
    assert quota.check("caller", 100_000).allowed

    decision = abuse.check_model_quota("caller", "x" * 400, quota=quota)
    assert decision.allowed and decision.estimated_tokens == 100

    # The /ask route owns the 429 body via abuse.quota_error; there is no
    # second response builder in main to drift from it.
    assert abuse.quota_error("req-1")["code"] == "quota_exceeded"


# ---------------------------------------------------------------------------
# Audit events
# ---------------------------------------------------------------------------


def test_audit_line_has_expected_shape_without_sensitive_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="audit")
    token = main.request_id_var.set("abc123def456")
    try:
        abuse.audit_action("import", target_id="imp-42", caller="alice")
    finally:
        main.request_id_var.reset(token)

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
    assert event["action"] == "import"
    assert event["outcome"] == "success"
    assert event["request_id"] == "abc123def456"
    assert event["target_id"] == "imp-42"
    assert event["timestamp"].endswith("Z")
    assert re.fullmatch(r"[0-9a-f]{64}", event["caller_hash"])
    assert event["caller_hash"] != "alice"
    assert "alice" not in records[0].getMessage()
    for forbidden in ("password", "comment", "Traceback"):
        assert forbidden not in records[0].getMessage()


def test_audit_rejects_free_text_and_unknown_actions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="audit")

    with pytest.raises(ValueError):
        abuse.audit_action("drop_table", target_id="db")
    with pytest.raises(ValueError):
        abuse.audit_action("delete", outcome="boom")
    with pytest.raises(ValueError):
        abuse.audit_action("delete", target_id="password=hunter2\ncomment")
    with pytest.raises(TypeError):
        abuse.audit_action("create", target_id={"payload": "secret"})

    assert [record for record in caplog.records if record.name == "audit"] == []


def test_audit_can_be_disabled(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="audit")
    monkeypatch.setattr(config.settings, "audit_log_enabled", False)
    abuse.audit_action("delete", target_id="view-1")
    assert [record for record in caplog.records if record.name == "audit"] == []


def test_main_exposes_thin_audit_and_quota_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog_records: list[logging.LogRecord] = []
    monkeypatch.setattr(abuse.logger, "info", lambda *args, **kwargs: caplog_records.append(args))
    main.audit_action("share", target_id="view-9", outcome="denied")
    assert caplog_records and json.loads(caplog_records[-1][1])["target_id"] == "view-9"

    decision = main.token_quota_decision("x" * 400, caller="alice", client_host="testclient")
    assert decision.allowed
    # Zero quota is the test default, so no consumption is recorded.
    assert decision.limit == 0


# ---------------------------------------------------------------------------
# Configuration validation
# ---------------------------------------------------------------------------


def _settings(**overrides) -> config.Settings:
    values = {
        "database_password": "test-only-not-a-real-password",
        "rag_enabled": False,
    }
    values.update(overrides)
    return config.Settings(**values)


def test_abuse_config_accepts_valid_bounds() -> None:
    settings = _settings(
        rate_limit_requests_per_minute=0,
        rate_limit_burst=100_000,
        max_upload_bytes=1,
        model_daily_token_quota=10_000,
        audit_log_enabled=False,
    )
    assert settings.rate_limit_requests_per_minute == 0
    assert settings.rate_limit_burst == 100_000
    assert settings.max_upload_bytes == 1
    assert settings.model_daily_token_quota == 10_000
    assert settings.audit_log_enabled is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rate_limit_requests_per_minute", -1),
        ("rate_limit_requests_per_minute", 1_000_001),
        ("rate_limit_burst", 0),
        ("rate_limit_burst", 100_001),
        ("rate_limit_burst", 601),  # above the default 600/min sustained limit
        ("max_upload_bytes", 0),
        ("max_upload_bytes", 5 * 1024 * 1024 + 1),
        ("model_daily_token_quota", -1),
        ("model_daily_token_quota", 100_000_001),
    ],
)
def test_abuse_config_rejects_out_of_range_values(field: str, value: object) -> None:
    with pytest.raises(ValueError):
        _settings(**{field: value})


# ---------------------------------------------------------------------------
# U0 quota contract regression
# ---------------------------------------------------------------------------


def test_ask_quota_denial_returns_unified_429_and_records_refusal(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quota exhaustion is detectable by clients, without echoing the question."""

    class _UnusedQAChain:
        def invoke(self, inputs: dict) -> dict[str, str]:
            raise AssertionError("qa_chain invoked after quota denial")

    store = sessions.SessionStore()
    monkeypatch.setattr(rag, "session_store", store)
    monkeypatch.setattr(rag, "qa_chain", _UnusedQAChain())

    def _deny(prompt, answer="", *, caller=None, client_host=None):
        return abuse.QuotaDecision(
            allowed=False,
            estimated_tokens=abuse.estimate_tokens(prompt, answer),
            used=10,
            limit=10,
            reset_at=0.0,
        )

    monkeypatch.setattr(main, "token_quota_decision", _deny)
    secret = "SECRET_MARKER_DO_NOT_ECHO"
    response = client.post(
        f"{config.settings.api_prefix}/ask",
        json={"question": f"What was July revenue {secret}?"},
        headers={"X-User-ID": "quota-user"},
    )

    assert response.status_code == 429
    body = response.json()
    assert set(body) == {"detail", "code", "request_id"}
    assert body["code"] == "quota_exceeded"
    assert body["detail"] == abuse.QUOTA_EXCEEDED_DETAIL
    assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert secret not in response.text
    assert "Traceback" not in response.text

    session_id = store.list_sessions("quota-user")[0].id
    messages = store.get_history(session_id, owner="quota-user")
    assert [(message["role"], message["content"]) for message in messages] == [
        ("user", f"What was July revenue {secret}?"),
        ("ai", abuse.QUOTA_EXCEEDED_DETAIL),
    ]
