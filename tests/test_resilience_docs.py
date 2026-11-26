"""Contract tests for the resilience and incident-response documentation.

Standard library only: the tests read the Markdown files from disk and check
that the promised commands/procedures are present and that no credential
literals leaked into the docs. No pytest markers or third-party imports.
"""

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DOCS = {
    "resilience index": _REPO_ROOT / "docs" / "resilience" / "README.md",
    "backup and restore": _REPO_ROOT / "docs" / "resilience" / "backup-and-restore.md",
    "migration rollback": _REPO_ROOT / "docs" / "resilience" / "migration-rollback.md",
    "incident response": _REPO_ROOT / "docs" / "runbooks" / "incident-response.md",
}


def _text(name: str) -> str:
    return _DOCS[name].read_text(encoding="utf-8")


def _assert_contains(name: str, tokens: tuple[str, ...]) -> None:
    text = _text(name)
    missing = [token for token in tokens if token not in text]
    assert not missing, f"{name} is missing required content: {missing}"


def test_all_resilience_docs_exist_and_are_nonempty() -> None:
    for name, path in _DOCS.items():
        assert path.is_file(), f"missing doc: {name} ({path})"
        assert path.stat().st_size > 0, f"empty doc: {name}"


def test_index_links_all_resilience_docs() -> None:
    _assert_contains(
        "resilience index",
        (
            "backup-and-restore.md",
            "migration-rollback.md",
            "incident-response.md",
            "/health/live",
            "/health/ready",
        ),
    )


def test_backup_doc_has_dump_restore_volume_and_drill() -> None:
    _assert_contains(
        "backup and restore",
        (
            "pg_dump",
            "pg_restore",
            "postgres_data",
            "restore drill",
            "verification queries",
            "FAISS",
            "never test a restore against production",
        ),
    )


def test_volume_restore_section_uses_isolated_project() -> None:
    text = _text("backup and restore")
    parts = text.split("Restore a volume copy", 1)
    assert len(parts) == 2, "missing volume restore section"
    section = parts[1].split("## Restore drill checklist", 1)[0]

    assert "-p hotel-drill" in section
    assert "hotel-drill_postgres_data" in section
    assert "hotel-rag_postgres_data" not in section
    assert "docker compose stop db" not in section


def test_migration_doc_has_rollback_steps() -> None:
    _assert_contains(
        "migration rollback",
        (
            "alembic current",
            "alembic downgrade",
            "alembic upgrade head",
            "Expected data loss",
            "0001",
        ),
    )


def test_incident_runbook_has_symptoms_and_correlation() -> None:
    _assert_contains(
        "incident response",
        (
            "X-Request-ID",
            "/health/live",
            "/health/ready",
            "API 5xx",
            "readiness 503",
            "DB outage",
            "Ollama",
            "FAISS",
            "failed import",
            "Triage order",
            "Escalation",
            "Post-incident follow-up",
        ),
    )


# Patterns that would indicate a real credential was pasted into a procedure:
# an inline DSN, a literal assigned to a password variable, or a quoted literal
# assigned to a generic secret-like key. Values sourced from a secret manager
# ($VAR, ${VAR}, a quoted env reference, or a <placeholder>) are allowed.
_FORBIDDEN_PATTERNS = (
    re.compile(r"postgresql(?:\+psycopg2)?://[^\s:/]+:[^\s@]+@"),
    re.compile(r"\bPGPASSWORD\s*=\s*(?![\"'<$])", re.IGNORECASE),
    re.compile(r"\bDATABASE_PASSWORD\s*=\s*(?![\"'<$)])", re.IGNORECASE),
    re.compile(
        r"\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\b\s*[:=]\s*"
        r"[\"'][^\"'$\{\}<>\s]{6,}[\"']",
        re.IGNORECASE,
    ),
)
# Placeholder/default credentials from this repo's history must not reappear
# as working examples in operational documentation.
_FORBIDDEN_LITERALS = ("changeme", "your_database_password", "test-only-password")
_FORBIDDEN_WORD = re.compile(r"\badmin\b", re.IGNORECASE)


def test_docs_contain_no_credential_literals() -> None:
    problems: list[str] = []
    for name, _path in _DOCS.items():
        text = _text(name)
        for pattern in _FORBIDDEN_PATTERNS:
            match = pattern.search(text)
            if match is not None:
                problems.append(f"{name}: secret-like pattern {match.group(0)!r}")
        lowered = text.lower()
        for literal in _FORBIDDEN_LITERALS:
            if literal in lowered:
                problems.append(f"{name}: forbidden credential literal {literal!r}")
        match = _FORBIDDEN_WORD.search(text)
        if match is not None:
            problems.append(f"{name}: forbidden credential literal {match.group(0)!r}")
    assert not problems, "credentials found in resilience docs: " + "; ".join(problems)
