"""Offline evaluation harness for the versioned retrieval evaluation set.

Standard library plus ``backend.safety`` only: no LLM, network, database,
pandas or FAISS calls. The harness checks case structure, deterministic
classification agreement, and - when an index metadata manifest is supplied - a
simple, best-effort metadata match for expected metrics, filters and periods.

It deliberately does NOT compute Recall@5, grounded-answer score or
refusal/clarification accuracy: those need a reviewed run with a real model and
a populated index. The JSON report records them as ``null`` with that note.
"""

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import safety  # noqa: E402  (backend import must follow sys.path setup)

CATEGORIES = (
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
)
CLASSIFICATIONS = ("supported", "ambiguous", "unsupported")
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
METRIC_ALIASES = {
    "revenue": "total_revenue",
    "cancellation": "cancellation_rate",
    "lead_time": "avg_lead_time",
    "stay": "total_stay",
    "stay_length": "total_stay",
}
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_MONTH_RANGE_RE = re.compile(r"months\s+(\d{1,2})-(\d{1,2})")
_NOT_MEASURED_NOTE = (
    "Not measured by this offline harness. Recall@5, grounded-answer score and "
    "refusal/clarification accuracy require a separate reviewed run with a real "
    "Ollama model and a populated FAISS index; no value is inferred here. "
    "Use the opt-in harness `python evals/run_model_eval.py --real ...` for evidence; "
    "its tracked template stays not_measured until such a run exists."
)


def load_cases(path: Path) -> list[dict[str, Any]]:
    """Read one JSON object per non-blank line of a JSONL evaluation set."""
    cases: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                case = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
            if not isinstance(case, dict):
                raise ValueError(f"{path}:{line_number}: expected a JSON object")
            cases.append(case)
    return cases


def load_documents(path: Path) -> list[dict[str, Any]]:
    """Load an optional index manifest: a list of documents with metadata."""
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict):
        payload = payload.get("documents", [])
    if not isinstance(payload, list):
        raise ValueError(f"{path}: expected a list of documents")
    return [document for document in payload if isinstance(document, dict)]


def schema_problems(case: dict[str, Any]) -> list[str]:
    """Return a list of human-readable structural problems for one case."""
    problems: list[str] = []
    missing = [field for field in REQUIRED_FIELDS if field not in case]
    if missing:
        problems.append(f"missing fields: {', '.join(missing)}")

    question = case.get("question")
    if not isinstance(question, str) or not question.strip():
        problems.append("question must be a non-empty string")
    if case.get("category") not in CATEGORIES:
        problems.append(f"category must be one of {', '.join(CATEGORIES)}")
    if case.get("expected_classification") not in CLASSIFICATIONS:
        problems.append("expected_classification is not a valid class")
    # A boolean mechanical check, never a human sign-off (F27). Quality
    # thresholds stay PROPOSED until an owner approves a real measured run.
    if case.get("mechanical_check_passed") is not True:
        problems.append("mechanical_check_passed must be true (structural check only)")

    metrics = case.get("expected_metrics")
    if not isinstance(metrics, list) or not all(isinstance(item, str) and item for item in metrics):
        problems.append("expected_metrics must be a list of non-empty strings")
    elif case.get("expected_classification") == "supported" and not metrics:
        problems.append("a supported case must name at least one expected metric")

    filters = case.get("expected_filters")
    if not isinstance(filters, dict) or not set(filters).issubset(FILTER_KEYS):
        problems.append(f"expected_filters must use keys from {', '.join(sorted(FILTER_KEYS))}")

    period = case.get("expected_period")
    if period is not None and not isinstance(period, str):
        problems.append("expected_period must be a string or null")

    source = case.get("expected_source")
    if not isinstance(source, str) or not source.strip():
        problems.append("expected_source must be a non-empty string")

    answers = case.get("acceptable_answers")
    if (
        not isinstance(answers, list)
        or not 1 <= len(answers) <= 3
        or not all(isinstance(item, str) and item.strip() for item in answers)
    ):
        problems.append("acceptable_answers must hold 1-3 non-empty strings")
    return problems


def _metric_matches(document_metric: object, expected_metrics: list[str]) -> bool:
    """Check the insight's metric name against one of the expected metric names."""
    document_name = str(document_metric or "").lower()
    for metric in expected_metrics:
        canonical = METRIC_ALIASES.get(metric.lower(), metric.lower())
        if document_name == canonical or document_name == metric.lower():
            return True
    return False


def _filters_match(document_filters: object, expected_filters: dict[str, Any]) -> bool:
    """Every expected filter must be present with the same value in the metadata."""
    actual = document_filters if isinstance(document_filters, dict) else {}
    return all(key in actual and actual[key] == value for key, value in expected_filters.items())


def _period_matches(document_period: object, expected_period: str | None) -> bool:
    """Best-effort comparison of a provenance period label with an expected period.

    Unrecognized period syntax is left unchecked so a manifest cannot fail on a
    format the harness does not understand. A period-scoped case with a document
    that has no period metadata is treated as unmatched.
    """
    if not expected_period:
        return True
    document_text = str(document_period or "")
    year_match = _YEAR_RE.search(document_text)
    parts = expected_period.split("..")
    first = parts[0]
    if len(first) == 4 and first.isdigit():
        return bool(year_match and year_match.group(0) in parts)
    if len(first) == 7 and first[4] == "-" and first[:4].isdigit():
        if not year_match or year_match.group(0) != first[:4]:
            return False
        month_range = _MONTH_RANGE_RE.search(document_text)
        if not month_range:
            return True
        month = int(first[5:7])
        return int(month_range.group(1)) <= month <= int(month_range.group(2))
    return True


def evidence_status(case: dict[str, Any], documents: list[dict[str, Any]]) -> str:
    """Return 'matched' or 'no_matching_evidence' for one supported case."""
    expected_metrics = case.get("expected_metrics") or []
    expected_filters = case.get("expected_filters") or {}
    expected_period = case.get("expected_period")
    candidates = []
    for document in documents:
        metadata = document.get("metadata")
        if not isinstance(metadata, dict):
            continue
        if not _metric_matches(metadata.get("metric"), expected_metrics):
            continue
        if not _filters_match(metadata.get("filters"), expected_filters):
            continue
        if not _period_matches(metadata.get("period"), expected_period):
            continue
        candidates.append(document)
    # Same no-documents gate as safety.has_sufficient_evidence; scores, when a
    # manifest supplies them, are intentionally not filtered (threshold 0).
    if safety.has_sufficient_evidence(candidates, 0.0):
        return "matched"
    return "no_matching_evidence"


def build_report(
    cases: list[dict[str, Any]],
    set_path: Path,
    index_path: Path | None,
    documents: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the JSON-serializable report for one evaluation run."""
    mismatches: list[dict[str, Any]] = []
    per_category: dict[str, dict[str, Any]] = {
        category: {"cases": 0, "classification_agreements": 0, "schema_problems": 0}
        for category in CATEGORIES
    }
    agreements = 0
    schema_problem_cases = 0
    evidence_checked = 0
    evidence_matched = 0

    for case in cases:
        category = case.get("category")
        bucket = per_category.setdefault(
            str(category), {"cases": 0, "classification_agreements": 0, "schema_problems": 0}
        )
        bucket["cases"] += 1

        problems = schema_problems(case)
        if problems:
            schema_problem_cases += 1
            bucket["schema_problems"] += 1
            mismatches.append(
                {
                    "id": case.get("id"),
                    "category": category,
                    "kind": "schema",
                    "expected": "a structurally valid case",
                    "actual": "; ".join(problems),
                }
            )

        question = case.get("question")
        expected = case.get("expected_classification")
        actual = safety.classify_question(question) if isinstance(question, str) else None
        if actual == expected:
            agreements += 1
            bucket["classification_agreements"] += 1
        else:
            mismatches.append(
                {
                    "id": case.get("id"),
                    "category": category,
                    "kind": "classification",
                    "expected": expected,
                    "actual": actual,
                    "question": question,
                }
            )

        if index_path is not None and expected == "supported":
            evidence_checked += 1
            status = evidence_status(case, documents)
            if status == "matched":
                evidence_matched += 1
            else:
                mismatches.append(
                    {
                        "id": case.get("id"),
                        "category": category,
                        "kind": "evidence_metadata",
                        "expected": "a document with matching metric/filters/period",
                        "actual": status,
                    }
                )

    count = len(cases)
    unique_ids = len({case.get("id") for case in cases})
    for bucket in per_category.values():
        bucket["classifier_agreement"] = (
            round(bucket["classification_agreements"] / bucket["cases"], 4)
            if bucket["cases"]
            else None
        )

    evidence: dict[str, Any]
    if index_path is None:
        evidence = {
            "status": "not_measured",
            "reason": "No --index manifest supplied; metadata checks were skipped.",
        }
    else:
        evidence = {
            "status": "checked",
            "manifest": str(index_path),
            "documents": len(documents),
            "checked_cases": evidence_checked,
            "matched_cases": evidence_matched,
            "match_rate": round(evidence_matched / evidence_checked, 4)
            if evidence_checked
            else None,
            "note": (
                "Informational metadata match only. It is not retrieval Recall@k: "
                "an index built without matching filters has no filter/period metadata."
            ),
        }

    return {
        "eval_set": str(set_path),
        "generated_at": datetime.now(UTC).isoformat(),
        "totals": {
            "cases": count,
            "unique_ids": unique_ids,
            "classification_agreements": agreements,
            "classifier_agreement": round(agreements / count, 4) if count else None,
            "schema_problem_cases": schema_problem_cases,
            "evidence_checked": evidence_checked,
            "evidence_matched": evidence_matched,
            "mismatches": len(mismatches),
        },
        "per_category": per_category,
        "evidence": evidence,
        "model_quality_metrics": {
            "recall_at_5": None,
            "grounded_answer_score": None,
            "refusal_clarification_score": None,
            "status": "not_measured",
            "note": _NOT_MEASURED_NOTE,
        },
        "mismatches": mismatches,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", type=Path, default=Path("evals/v1/eval_set.jsonl"))
    parser.add_argument("--out", type=Path, default=Path("evals/results/v1_initial.json"))
    parser.add_argument(
        "--index",
        type=Path,
        default=None,
        help="Optional JSON manifest of retrieved documents with metadata.",
    )
    args = parser.parse_args()

    cases = load_cases(args.set)
    documents = load_documents(args.index) if args.index is not None else []
    report = build_report(cases, args.set, args.index, documents)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    totals = report["totals"]
    print(
        f"cases={totals['cases']} unique_ids={totals['unique_ids']} "
        f"classifier_agreement={totals['classifier_agreement']} "
        f"mismatches={totals['mismatches']}"
    )
    print(f"report: {args.out}")
    print("Recall@5 / grounding / refusal scores: not measured (real Ollama run required).")
    return 1 if totals["mismatches"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
