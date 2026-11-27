"""Contract tests for the Phase 5 P2 scale-out evaluation documentation.

Standard library only: the tests read Markdown files from disk and check that
the four options, the "NOT implemented" status, measurement language and the
explicit no-benchmark disclaimer are present. No network, model, database,
third-party packages or custom pytest markers are used. These tests never run
a benchmark and never treat a PROPOSED threshold as an observation.
"""

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCALEOUT = _REPO_ROOT / "docs" / "scaleout"
_REQUIRED_DOCS = {
    "evaluation": _SCALEOUT / "EVALUATION.md",
    "decision gates": _SCALEOUT / "DECISION_GATES.md",
}
_ADR_DOCS = {
    "ADR-0007": (
        _REPO_ROOT / "docs" / "adr" / "0007-dedicated-vector-search.md",
        "dedicated vector search",
    ),
    "ADR-0008": (
        _REPO_ROOT / "docs" / "adr" / "0008-read-replicas.md",
        "read replicas",
    ),
    "ADR-0009": (
        _REPO_ROOT / "docs" / "adr" / "0009-object-storage.md",
        "object storage",
    ),
    "ADR-0010": (
        _REPO_ROOT / "docs" / "adr" / "0010-remote-model-providers.md",
        "remote model providers",
    ),
}
_OPTIONS = ("dedicated vector search", "read replicas", "object storage", "remote model providers")
_DISCLAIMER = "No benchmark or load test was executed for this evaluation"

# Patterns that would turn a proposed evaluation into a false claim of evidence.
_FORBIDDEN_CLAIMS = (
    re.compile(r"\bbenchmarks?\s+(?:were|was|have been|has been)\s+run\b", re.IGNORECASE),
    re.compile(r"\b(?:we|i)\s+(?:ran|measured|benchmarked)\b", re.IGNORECASE),
    re.compile(r"\bmeasured\s+(?:p95|latency|rebuild|backup|replication|index)\b", re.IGNORECASE),
    re.compile(
        r"\bload[ -]tests?\s+(?:results?|completed|passed|showed|demonstrated)\b", re.IGNORECASE
    ),
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_scaleout_docs_exist_and_are_nonempty() -> None:
    for name, path in _REQUIRED_DOCS.items():
        assert path.is_file(), f"missing doc: {name} ({path})"
        assert path.stat().st_size > 0, f"empty doc: {name}"


def test_both_docs_cover_all_four_options() -> None:
    for name, path in _REQUIRED_DOCS.items():
        lowered = _text(path).lower()
        missing = [option for option in _OPTIONS if option not in lowered]
        assert not missing, f"{name} does not cover: {missing}"


def test_both_docs_state_not_implemented_and_require_measurement() -> None:
    for name, path in _REQUIRED_DOCS.items():
        text = _text(path)
        lowered = text.lower()
        # One status line per option (four) plus the option-level decisions.
        assert lowered.count("not implemented") >= 4, f"{name} lacks per-option status"
        assert "requires measurement" in lowered, f"{name} lacks measurement language"
        assert "human sign-off" in lowered, f"{name} lacks sign-off language"
        assert "PROPOSED" in text, f"{name} does not mark thresholds as PROPOSED"


def test_docs_do_not_claim_benchmarks_were_run() -> None:
    for name, path in _REQUIRED_DOCS.items():
        text = _text(path)
        assert _DISCLAIMER in text, f"{name} lacks the explicit no-benchmark disclaimer"
        problems = [pattern.pattern for pattern in _FORBIDDEN_CLAIMS if pattern.search(text)]
        assert not problems, f"{name} claims an unrecorded measurement: {problems}"


def test_decision_gates_include_workflow_and_decision_template() -> None:
    text = _text(_REQUIRED_DOCS["decision gates"])
    for token in (
        "Decision record template",
        "Required workflow (ROADMAP section 9)",
        "Create the issue",
        "Write an ADR before changing architecture",
        "Get human sign-off",
        "definition of done",
        "review cadence",
        "Sign-off summary",
    ):
        assert token.lower() in text.lower(), f"decision gates missing: {token}"


def test_optional_adrs_are_proposed_and_point_to_gates() -> None:
    for name, (path, option) in _ADR_DOCS.items():
        if not path.is_file():
            continue  # The ADRs are optional deliverables.
        text = _text(path)
        lowered = text.lower()
        assert "proposed" in lowered and "not approved" in lowered, (
            f"{name} is not marked proposed/not approved"
        )
        assert option in lowered, f"{name} does not name its option: {option}"
        assert "NOT implemented" in text, f"{name} does not state NOT implemented"
        assert "../scaleout/DECISION_GATES.md" in text, f"{name} does not link the gates"
        assert "../scaleout/EVALUATION.md" in text, f"{name} does not link the evaluation"


def test_test_file_has_no_custom_markers_or_third_party_imports() -> None:
    source = _text(Path(__file__))
    lines = [line.strip() for line in source.splitlines()]
    assert not any(line.startswith("import pytest") for line in lines)
    assert not any(
        line.startswith("pytest.mark") or line.startswith("@pytest.mark") for line in lines
    )
    assert "from pathlib import Path" in source
    assert "import re" in source
