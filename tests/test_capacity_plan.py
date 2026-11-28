"""Documentation-only contract checks for the Phase 4 capacity-planning docs.

These tests read Markdown from disk to check that agreed/missing inputs,
scenarios, safety warnings and correlation hooks are *documented*, and that no
document presents a proposal as a measured result. They are NOT evidence: no
service is started, no load test or fault injection is executed, and none of
these checks may be used to satisfy a load-test exit criterion. Executed
evidence must be recorded from a real run (e.g. under ``evidence/``) and gated
separately; all PROPOSED numbers remain unapproved under D4.
"""

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_CAPACITY_DIR = _ROOT / "docs" / "capacity"
_DOCS = {
    "capacity plan": _CAPACITY_DIR / "CAPACITY_PLAN.md",
    "load-test scenarios": _CAPACITY_DIR / "LOAD_TEST_SCENARIOS.md",
    "failure injection": _CAPACITY_DIR / "FAILURE_INJECTION.md",
}


def _text(name: str) -> str:
    return _DOCS[name].read_text(encoding="utf-8")


def _assert_contains(name: str, tokens: tuple[str, ...]) -> None:
    text = _text(name).lower()
    missing = [token for token in tokens if token.lower() not in text]
    assert not missing, f"{name} is missing required content: {missing}"


def test_capacity_docs_exist_and_are_nonempty() -> None:
    for name, path in _DOCS.items():
        assert path.is_file(), f"missing doc: {name} ({path})"
        assert path.stat().st_size > 0, f"empty doc: {name}"


def test_capacity_plan_separates_agreed_missing_and_baseline() -> None:
    _assert_contains(
        "capacity plan",
        (
            "AGREED inputs vs MISSING inputs",
            "no measured SLO baseline exists yet",
            "99.9%",
            "Phase 1 baselines",
            "agreed production hardware",
            "79,887",
            "Decisions requiring human sign-off",
            "p50/p95/p99",
            "database",
            "model",
            "worker",
        ),
    )


def test_capacity_plan_defines_dataset_and_concurrency_tiers() -> None:
    _assert_contains(
        "capacity plan",
        (
            "Dataset size tiers",
            "Concurrency tiers",
            "Tier A",
            "Tier B",
            "79,887",
            "Tier E",
            "RPS",
            "PROPOSED",
        ),
    )


def test_load_test_scenarios_cover_all_existing_endpoints() -> None:
    _assert_contains(
        "load-test scenarios",
        (
            "/api/v1/health/live",
            "/api/v1/health/ready",
            "/api/v1/health",
            "/api/v1/analytics",
            "/api/v1/compare",
            "/api/v1/ask",
            "/api/v1/export",
            "/api/v1/imports/preview",
            "/api/v1/imports/{id}/rollback",
            "/api/v1/imports",
        ),
    )


def test_load_test_scenario_doc_lists_required_signals() -> None:
    """Documentation check only - not executed load-test evidence."""
    _assert_contains(
        "load-test scenarios",
        (
            "p50",
            "p95",
            "p99",
            "error rate",
            "DB active/idle connections",
            "cache hit rate",
            "/metrics",
            "--profile ollama",
            "X-Request-ID",
            "PROPOSED",
        ),
    )


def test_load_test_scenarios_have_safety_warnings() -> None:
    _assert_contains(
        "load-test scenarios",
        (
            "never load-test production",
            "synthetic data only",
            "never test a restore against production",
            "against another project name",
            "not measured",
        ),
    )


def test_failure_injection_doc_lists_dependency_and_worker_faults() -> None:
    """Documentation check only - not executed fault-injection evidence."""
    _assert_contains(
        "failure injection",
        (
            "DB outage",
            "readiness 503",
            "Ollama",
            "FAISS",
            "dead-letter",
            "worker",
            "rate-limit",
            "quota",
            "cache stampede",
            "X-Request-ID",
            "incident-response.md",
            "PROPOSED",
        ),
    )


def test_failure_injection_doc_ties_faults_to_health_and_correlation() -> None:
    """Documentation check only - not executed fault-injection evidence."""
    _assert_contains(
        "failure injection",
        (
            "/api/v1/health/live",
            "/api/v1/health/ready",
            "[request_id=...]",
            "[correlation_id=...]",
            "dependencies",
            "runbook",
            "not measured",
        ),
    )


def test_capacity_docs_disclaim_measured_results() -> None:
    """Doc-hygiene check only: no unrecorded measurement may be claimed here.

    The absence of a false claim is not evidence that a drill happened.
    """
    no_baseline_phrases = ("not measured", "no measured", "no load test", "no fault was injected")
    claim_patterns = (
        re.compile(
            r"\b(?:we|team|harness|compose stack)\s+(?:measured|observed|achieved|benchmarked)\b",
            re.I,
        ),
        # Require a number after the metric so "achieved RPS" (a field to
        # record) is not mistaken for a claim such as "measured p95 of 250 ms".
        re.compile(
            r"\b(?:measured|observed|achieved|benchmarked|recorded)\s+"
            r"(?:p50|p95|p99|latency|rps|throughput|availability)"
            r"(?:\s+(?:of|at|is|was|equals|=|~|≤))?\s*\d",
            re.I,
        ),
        re.compile(r"\b(?:p50|p95|p99)\s+(?:is|was|were|equals|=)\s*\d", re.I),
        re.compile(
            r"\b\d+(?:\.\d+)?\s*%\s+(?:monthly\s+)?availability\s+"
            r"(?:measured|observed|achieved)\b",
            re.I,
        ),
    )
    problems: list[str] = []
    for name in _DOCS:
        text = _text(name)
        if "PROPOSED" not in text:
            problems.append(f"{name}: no PROPOSED marker")
        if not any(phrase in text.lower() for phrase in no_baseline_phrases):
            problems.append(f"{name}: no 'not measured'/no-baseline language")
        for pattern in claim_patterns:
            match = pattern.search(text)
            if match is not None:
                problems.append(f"{name}: result-claim phrasing {match.group(0)!r}")
    assert not problems, "capacity docs claim measured results: " + "; ".join(problems)


def test_docs_contain_no_credential_literals() -> None:
    forbidden = ("changeme", "test-only-password", "postgresql://")
    problems: list[str] = []
    for name in _DOCS:
        lowered = _text(name).lower()
        for literal in forbidden:
            if literal in lowered:
                problems.append(f"{name}: forbidden literal {literal!r}")
    assert not problems, "credentials in capacity docs: " + "; ".join(problems)
