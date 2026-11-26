"""Contract tests for the offline retrieval experiment harness.

Pure standard library plus ``evals/retrieval_experiments.py``: no model, network,
database, pandas, FAISS or custom pytest markers. The tests check determinism,
bounded Recall@k, the metadata-filtering monotonicity guarantee and the report
schema; they do not claim any result is a real-embedding measurement.
"""

import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EVALS_DIR = _REPO_ROOT / "evals"
if str(_EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(_EVALS_DIR))

import retrieval_experiments as experiments  # noqa: E402

_EVAL_SET = _REPO_ROOT / "evals" / "v1" / "eval_set.jsonl"
_REPORT = _REPO_ROOT / "evals" / "results" / "retrieval_comparison.json"


def _cases() -> list[dict[str, Any]]:
    return experiments.load_cases(_EVAL_SET)


def _supported_cases() -> list[dict[str, Any]]:
    return [
        case
        for case in _cases()
        if case.get("expected_classification") == "supported" and case.get("expected_metrics")
    ]


def _corpus() -> list[dict[str, Any]]:
    return experiments.build_corpus(experiments.load_golden())


def test_ranking_is_deterministic() -> None:
    cases = _supported_cases()
    corpus = _corpus()
    assert [document["doc_id"] for document in corpus] == [
        document["doc_id"] for document in _corpus()
    ]

    for strategy in experiments.STRATEGIES:
        for case in cases:
            first = [
                document["doc_id"]
                for document in experiments.rank_documents(case, corpus, strategy)
            ]
            second = [
                document["doc_id"]
                for document in experiments.rank_documents(case, corpus, strategy)
            ]
            assert first == second, f"{case['id']} / {strategy} is not deterministic"

    first_report = experiments.build_report(_cases(), _EVAL_SET)
    second_report = experiments.build_report(_cases(), _EVAL_SET)
    assert first_report["results"] == second_report["results"]


def test_recall_at_k_is_in_unit_interval() -> None:
    report = experiments.build_report(_cases(), _EVAL_SET)
    corpus = _corpus()
    case = _supported_cases()[0]
    ranked = experiments.rank_documents(case, corpus, "vector")

    assert experiments.recall_hit(case, ranked, 1) in (0, 1)
    for strategy in experiments.STRATEGIES:
        for k in experiments.K_VALUES:
            bucket = report["results"][strategy][str(k)]
            assert 0.0 <= bucket["recall"] <= 1.0
            assert bucket["cases"] == report["supported_cases"]
            assert 0 <= bucket["hits"] <= bucket["cases"]
            assert sum(item["hits"] for item in bucket["per_category"].values()) == bucket["hits"]
            for category in bucket["per_category"].values():
                assert 0.0 <= category["recall"] <= 1.0


def test_metadata_filtering_never_decreases_recall() -> None:
    cases = _supported_cases()
    corpus = _corpus()
    for case in cases:
        vector = experiments.rank_documents(case, corpus, "vector")
        filtered = experiments.rank_documents(case, corpus, "metadata_filtered")
        for k in experiments.K_VALUES:
            assert experiments.recall_hit(case, filtered, k) >= experiments.recall_hit(
                case, vector, k
            ), f"{case['id']} at k={k}"


def test_report_has_all_strategies_and_k_values() -> None:
    report = experiments.build_report(_cases(), _EVAL_SET)
    expected_strategies = {strategy for strategy in experiments.STRATEGIES}
    expected_k = {str(k) for k in experiments.K_VALUES}

    assert set(report["results"]) == expected_strategies
    for strategy in expected_strategies:
        buckets = report["results"][strategy]
        assert set(buckets) == expected_k
        for bucket in buckets.values():
            assert {"hits", "cases", "recall", "per_category"}.issubset(bucket)

    on_disk = json.loads(_REPORT.read_text(encoding="utf-8"))
    assert on_disk["strategies"] == list(experiments.STRATEGIES)
    assert on_disk["k_values"] == list(experiments.K_VALUES)
    assert set(on_disk["results"]) == expected_strategies
    assert on_disk["is_real_embedding_measurement"] is False
    assert "PROXY" in on_disk["note"]
