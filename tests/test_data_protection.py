"""Hermetic tests for the data-protection policy declarations.

The policy module is loaded directly from ``backend/data_protection.py`` with
importlib, so these checks need no database, HTTP stack, model provider or
application settings. No custom pytest markers and no network access are used.
"""

import importlib.util
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_MODEL_SOURCE = _BACKEND_DIR / "models.py"
_MODULE_NAME = "_data_protection_under_test"


def _load_policy():
    """Import the stdlib-only policy module by file path."""
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _BACKEND_DIR / "data_protection.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


policy = _load_policy()
_COLUMN_RE = re.compile(r"^\s*([a-z][a-z0-9_]*):\s*Mapped\[", re.MULTILINE)


def _source_columns() -> set[str]:
    """Independently parse the real model columns from models.py source."""
    return set(_COLUMN_RE.findall(_MODEL_SOURCE.read_text(encoding="utf-8")))


# ---------------------------------------------------------------------------
# Registry coverage
# ---------------------------------------------------------------------------


def test_registry_covers_every_model_column() -> None:
    columns = _source_columns()
    assert columns, "models.py columns could not be parsed"
    assert columns == set(policy.model_columns())
    model_fields = {entry.field for entry in policy.MODEL_FIELDS}
    assert columns <= model_fields, f"unclassified columns: {columns - model_fields}"
    assert policy.registry_covers_model()
    assert len(model_fields) == len(policy.MODEL_FIELDS), "duplicate model entries"


def test_exportable_columns_excludes_sensitive_and_pii() -> None:
    exportable = policy.exportable_columns()
    assert exportable == tuple(sorted(exportable))
    for name in exportable:
        entry = policy.classify(name)
        assert entry.exportable is True
        assert entry.pii is False
        assert entry.classification != policy.SENSITIVE
    for name in ("id", "adr", "revenue", "arrival_date_day_of_month"):
        assert name not in exportable
        assert policy.classify(name).exportable is False


def test_export_columns_intersect_with_caller_order(monkeypatch: pytest.MonkeyPatch) -> None:
    analytical = ("revenue", "hotel", "adr", "country", "unreviewed_column")
    assert policy.export_columns(analytical) == ("hotel", "country")

    # The allowlist is resolved per call: a registry/allowlist change immediately
    # changes what row-level consumers may project.
    monkeypatch.setattr(policy, "exportable_columns", lambda: ("hotel", "adr", "country"))
    assert policy.export_columns(analytical) == ("hotel", "adr", "country")


def test_classify_unknown_field_fails_closed() -> None:
    entry = policy.classify("a_new_unreviewed_column")
    assert entry.classification == policy.SENSITIVE
    assert entry.pii is True
    assert entry.exportable is False
    assert entry.redaction == policy.DROP
    assert entry.source == "unknown"


def test_semantic_classes_are_namespaced_and_not_model_columns() -> None:
    semantic = {entry.field for entry in policy.SEMANTIC_FIELDS}
    assert not semantic & set(policy.model_columns())
    for name in (
        "metric:revenue",
        "metric:adr",
        "feedback:comment",
        "audit:caller",
        "candidate:guest_email",
    ):
        assert policy.classify(name).source == "semantic"
    assert policy.classify("metric:revenue").exportable is True
    assert policy.classify("feedback:session_id").pii is True
    assert policy.classify("audit:caller").pii is True
    assert policy.classify("candidate:guest_email").pii is True


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_redact_record_drops_unknown_and_non_exportable_fields() -> None:
    record = {name: 1 for name in policy.model_columns()}
    record["unknown_new_column"] = "should-not-leak"
    redacted = policy.redact_record(record)

    for name in ("id", "arrival_date_day_of_month", "unknown_new_column"):
        assert name not in redacted
    assert redacted["hotel"] == 1
    assert redacted["adr"] == 0 and redacted["revenue"] == 0  # rounded, not raw
    assert record["id"] == 1, "input record must not be mutated"


def test_redact_record_rounds_sensitive_money_values() -> None:
    redacted = policy.redact_record({"adr": 123.45, "revenue": 999, "hotel": "Resort Hotel"})
    assert redacted["adr"] == 120
    assert redacted["revenue"] == 1000
    assert redacted["hotel"] == "Resort Hotel"
    assert policy.redact_record({"adr": "not-a-number"}) == {}


def test_redact_record_replaces_and_hashes_semantic_values() -> None:
    session_id = "session-abc-123"
    redacted = policy.redact_record(
        {
            "feedback:comment": "mail me@example.com",
            "feedback:session_id": session_id,
            "feedback:audit_hash": "deadbeef",
            "audit:action": "update",
        }
    )
    assert redacted["feedback:comment"] == policy.REPLACEMENT_TEXT
    digest = redacted["feedback:session_id"]
    assert isinstance(digest, str) and len(digest) == 64
    assert digest != session_id
    assert session_id not in redacted.values()
    assert "feedback:audit_hash" not in redacted
    assert redacted["audit:action"] == "update"


def test_redact_record_rejects_non_mapping() -> None:
    with pytest.raises(TypeError):
        policy.redact_record(["not", "a", "mapping"])


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def test_retention_policies_for_all_categories() -> None:
    expected = {
        "analytics_raw": (1095, policy.DELETE_ROWS, True),
        "feedback": (180, policy.DELETE_RECORDS, True),
        "audit": (365, policy.DELETE_RECORDS, True),
        "sessions": (30, policy.EXPIRE_THEN_DELETE, False),
        "derived_indexes": (None, policy.REBUILD_ONLY, False),
    }
    assert set(policy.RETENTION_CATEGORIES) == set(expected)
    for category, (days, method, legal_hold) in expected.items():
        result = policy.retention_policy(category)
        assert result.category == category
        assert result.retention_days == days
        assert result.deletion_method == method
        assert result.legal_hold is legal_hold
    assert policy.retention_policy("derived_indexes").retention_days is None


def test_unknown_retention_category_raises() -> None:
    with pytest.raises(ValueError, match="Unknown retention category"):
        policy.retention_policy("not_a_category")


# ---------------------------------------------------------------------------
# Secret policy (names only, never values)
# ---------------------------------------------------------------------------


def test_secret_settings_are_declared() -> None:
    assert "DATABASE_PASSWORD" in policy.SECRET_SETTINGS
    assert "FEEDBACK_SESSION_SALT" in policy.SECRET_SETTINGS
    assert set(policy.REQUIRED_SECRET_SETTINGS) <= set(policy.SECRET_SETTINGS)


def test_secret_policy_flags_placeholders_without_exposing_values() -> None:
    sentinel = "SENTINEL_VALUE_MUST_NOT_APPEAR_9f3a"
    report = policy.secret_policy(
        {"DATABASE_PASSWORD": "changeme", "FEEDBACK_SESSION_SALT": sentinel}
    )
    assert report.placeholders == ("DATABASE_PASSWORD",)
    assert report.env_present == ("DATABASE_PASSWORD", "FEEDBACK_SESSION_SALT")
    assert report.env_missing == ()
    assert report.valid is False
    rendered = repr(report) + str(report)
    assert sentinel not in rendered
    assert "changeme" not in rendered


def test_secret_policy_valid_when_injected() -> None:
    report = policy.secret_policy(
        {
            "DATABASE_PASSWORD": "generated-secret-9f3a",
            "FEEDBACK_SESSION_SALT": "generated-salt-4c1b",
        }
    )
    assert report.valid is True
    assert report.env_missing == ()
    assert report.placeholders == ()


def test_secret_policy_reports_missing_required_value() -> None:
    report = policy.secret_policy({"FEEDBACK_SESSION_SALT": "generated-salt-4c1b"})
    assert report.env_missing == ("DATABASE_PASSWORD",)
    assert report.valid is False


def test_looks_like_placeholder_detects_documented_markers() -> None:
    assert policy.looks_like_placeholder("your_database_password") is True
    assert policy.looks_like_placeholder("CHANGEME") is True
    assert policy.looks_like_placeholder("<from-secret-manager>") is True
    assert policy.looks_like_placeholder("generated-secret-9f3a") is False
    assert policy.looks_like_placeholder(None) is False


# ---------------------------------------------------------------------------
# Documentation contract
# ---------------------------------------------------------------------------


def test_protection_docs_declare_proposed_status_and_infrastructure_gaps() -> None:
    paths = {
        "protection": _REPO_ROOT / "docs" / "DATA_PROTECTION.md",
        "retention": _REPO_ROOT / "docs" / "RETENTION.md",
    }
    for name, path in paths.items():
        assert path.is_file(), f"missing {name} doc"
        text = path.read_text(encoding="utf-8")
        # D7 policy values are approved; their implementation status is still
        # explicitly open in the docs.
        assert any(marker in text for marker in ("APPROVED", "PROPOSED", "Proposed"))
        assert "owner" in text  # policy has a recorded decision owner
    protection = paths["protection"].read_text(encoding="utf-8")
    assert "NOT implemented in code" in protection
    for token in ("TLS", "secret manager", "pg_dump", "exportable_columns"):
        assert token in protection
