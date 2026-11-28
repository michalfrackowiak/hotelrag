"""Contract tests for the versioned retrieval evaluation set (v1).

Pure standard library plus the deterministic ``backend.safety`` gate: no model,
network, database, FAISS or custom pytest markers are needed. In particular,
every question must be classified by the gate exactly as the set declares;
otherwise the offline evaluation report would be meaningless.
"""

import json
from pathlib import Path
from typing import Any

import safety

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EVAL_SET = _REPO_ROOT / "evals" / "v1" / "eval_set.jsonl"

CATEGORIES = frozenset(
    {
        "revenue",
        "cancellation",
        "adr",
        "lead_time",
        "stay",
        "geography",
        "monthly",
        "filters",
        "ambiguous",
        "unsupported",
    }
)
CLASSIFICATIONS = frozenset({"supported", "ambiguous", "unsupported"})
REQUIRED_FIELDS = (
    "id",
    "question",
    "category",
    "expected_classification",
    "expected_metrics",
    "expected_filters",
    "expected_period",
    "expected_source",
    "acceptable_answers",
    "mechanical_check_passed",
)
FILTER_KEYS = frozenset(
    {"hotel", "country", "arrival_date_year", "is_canceled", "month_from", "month_to"}
)


def _load_cases() -> list[dict[str, Any]]:
    """Load all v1 cases, one JSON object per non-blank line."""
    cases: list[dict[str, Any]] = []
    with _EVAL_SET.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            case = json.loads(line)
            assert isinstance(case, dict), f"line {line_number} is not a JSON object"
            cases.append(case)
    return cases


def test_eval_set_has_at_least_100_unique_ids() -> None:
    cases = _load_cases()
    ids = [case["id"] for case in cases]

    assert len(cases) >= 100, f"expected at least 100 cases, found {len(cases)}"
    assert len(set(ids)) == len(ids), "eval-set ids must be unique and stable"


def test_every_case_has_all_required_fields() -> None:
    problems: list[str] = []
    for case in _load_cases():
        case_id = case.get("id", "<missing id>")
        for field in REQUIRED_FIELDS:
            if field not in case:
                problems.append(f"{case_id}: missing {field}")
        if not isinstance(case.get("question"), str) or not case["question"].strip():
            problems.append(f"{case_id}: question must be a non-empty string")
        if not isinstance(case.get("expected_source"), str) or not case["expected_source"].strip():
            problems.append(f"{case_id}: expected_source must be a non-empty string")
        answers = case.get("acceptable_answers")
        if (
            not isinstance(answers, list)
            or not 1 <= len(answers) <= 3
            or not all(isinstance(answer, str) and answer.strip() for answer in answers)
        ):
            problems.append(f"{case_id}: acceptable_answers must hold 1-3 non-empty strings")
        # A structural check only: this field must not impersonate human review
        # or an approved RAG quality score (both remain PROPOSED under D4).
        if case.get("mechanical_check_passed") is not True:
            problems.append(f"{case_id}: mechanical_check_passed must be true")
        metrics = case.get("expected_metrics")
        if not isinstance(metrics, list) or not all(
            isinstance(item, str) and item for item in metrics
        ):
            problems.append(f"{case_id}: expected_metrics must be a list of non-empty strings")
        period = case.get("expected_period")
        if period is not None and not isinstance(period, str):
            problems.append(f"{case_id}: expected_period must be a string or null")

    assert not problems, "\n".join(problems)


def test_every_category_is_covered_without_unknown_categories() -> None:
    categories = {case["category"] for case in _load_cases()}

    assert categories == CATEGORIES, (
        f"missing categories: {sorted(CATEGORIES - categories)}; "
        f"unknown categories: {sorted(categories - CATEGORIES)}"
    )


def test_expected_classifications_are_valid() -> None:
    invalid = [
        (case["id"], case["expected_classification"])
        for case in _load_cases()
        if case["expected_classification"] not in CLASSIFICATIONS
    ]

    assert not invalid, f"invalid expected_classification values: {invalid}"


def test_safety_classification_agrees_with_every_case() -> None:
    mismatches = []
    for case in _load_cases():
        actual = safety.classify_question(case["question"])
        if actual != case["expected_classification"]:
            mismatches.append(
                (case["id"], case["expected_classification"], actual, case["question"])
            )

    assert not mismatches, f"safety.classify_question disagrees with: {mismatches}"


def test_supported_cases_have_metrics_and_blocked_cases_have_safe_answers() -> None:
    problems: list[str] = []
    for case in _load_cases():
        case_id = case["id"]
        filters = case.get("expected_filters")
        if not isinstance(filters, dict) or not set(filters).issubset(FILTER_KEYS):
            problems.append(f"{case_id}: expected_filters has unknown keys: {filters}")
        if case["expected_classification"] == "supported":
            if not case["expected_metrics"]:
                problems.append(f"{case_id}: a supported case must name an expected metric")
        else:
            if case["expected_metrics"]:
                problems.append(f"{case_id}: a blocked case must not expect metrics")
            expected_source = case["expected_source"]
            if expected_source not in {"safety:clarification", "safety:refusal"}:
                problems.append(f"{case_id}: blocked case has source {expected_source!r}")
            expected_answer = (
                safety.clarification_message()
                if case["expected_classification"] == "ambiguous"
                else safety.refusal_message()
            )
            if expected_answer not in case["acceptable_answers"]:
                problems.append(f"{case_id}: blocked case must accept the fixed safe message")

    assert not problems, "\n".join(problems)


def test_eval_set_has_no_human_signoff_or_independent_label_fields() -> None:
    """Mechanical labels must never impersonate independent human review (F27).

    Independent safety labels live in a separate reviewer-supplied file and are
    keyed by case id; the eval set itself only carries the deterministic gate's
    classification plus ``mechanical_check_passed``.
    """
    forbidden = {"independent_label", "human_reviewed", "reviewer", "approved", "reviewed_at"}
    overlaps = [
        (case["id"], sorted(forbidden.intersection(case)))
        for case in _load_cases()
        if forbidden.intersection(case)
    ]

    assert not overlaps, f"human-review fields must not appear in the eval set: {overlaps}"
