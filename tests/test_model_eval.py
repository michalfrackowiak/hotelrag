"""Behavioural tests for the opt-in real-model evaluation harness (U2.1).

Embeddings, LLM and store are all fakes here: no Ollama server, network or
database is involved. The tests still drive the complete scoring path, including
a real FAISS index built from fake embeddings, so Recall@5, grounding and
refusal/clarification scores are verified end to end with known answers.
"""

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from langchain_core.embeddings import Embeddings

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EVALS_DIR = _REPO_ROOT / "evals"
for _candidate in (str(_EVALS_DIR), str(_REPO_ROOT / "backend")):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import evaluate  # noqa: E402
import run_model_eval as model_eval  # noqa: E402

import rag  # noqa: E402  (backend import follows conftest environment setup)
import safety  # noqa: E402

_CASES = evaluate.load_cases(_EVALS_DIR / "v1" / "eval_set.jsonl")
_BY_ID = {case["id"]: case for case in _CASES}
_GOLDEN_CSV = Path(__file__).resolve().parent / "fixtures" / "golden_bookings.csv"


class _FakeEmbeddings(Embeddings):
    """Deterministic, offline embeddings shaped like LangChain embeddings."""

    def __init__(self, preferred_text: str | None = None) -> None:
        self.preferred_text = preferred_text

    @staticmethod
    def _vector(text: str) -> list[float]:
        # A stable digest gives every distinct string a distinct vector, so the
        # pinned query can deterministically rank its target document first.
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [float(byte) / 255.0 for byte in digest[:8]]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        # Pin the query vector to one known insight so the wiring test is
        # deterministic without pretending to be a semantic embedding.
        return self._vector(self.preferred_text or text)


class _FakeStore:
    """FAISS-shaped store with explicit, ordered retrieval results."""

    def __init__(self, pairs: list[tuple[Any, float]]) -> None:
        self.pairs = pairs

    def similarity_search_with_score(self, query: str, k: int = 5) -> list[tuple[Any, float]]:
        return self.pairs[:k]


class _FakeLLM:
    """LLM that records prompts and returns a fixed answer."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.prompts: list[str] = []

    def invoke(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answer


class _FakeSettings:
    ollama_max_retries = 0
    rag_relevance_threshold = 0.0
    rag_score_is_distance = True
    ollama_embedding_model = "fake-embed"
    ollama_llm_model = "fake-llm"
    ollama_base_url = "http://fake.invalid"
    ollama_temperature = 0.0
    ollama_request_timeout_seconds = 1.0
    rag_retrieval_k = 4
    dataset_version = "dev"
    dataset_source = "hotel_bookings"


def _metadata(
    metric: str = "total_revenue",
    period: str | None = "2015-02",
    filters: dict[str, Any] | None = None,
    supporting_values: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "type": "insight",
        "metric": metric,
        "source": "hotel_bookings",
        "dataset_version": "dev",
        "filters": filters or {},
        "period": period,
        "supporting_values": supporting_values or [],
    }


def _document(text: str, metadata: dict[str, Any], score: float = 0.1) -> SimpleNamespace:
    return SimpleNamespace(page_content=text, metadata=metadata)


def _matching_doc() -> SimpleNamespace:
    return _document(
        "Date: Feb1 2015 - Total revenue is 240.00.",
        _metadata(supporting_values=[{"year": 2015, "month": "Feb", "total_revenue": 240.0}]),
    )


def _irrelevant_doc(index: int) -> SimpleNamespace:
    return _document(
        f"Hotel type {index} has ADR mean 12.34.",
        _metadata(metric="adr", period=None),
        score=float(index),
    )


def _pipeline(
    pairs: list[tuple[Any, float]], answer: str
) -> tuple[model_eval.ModelPipeline, _FakeLLM]:
    llm = _FakeLLM(answer)
    pipeline = model_eval.ModelPipeline(_FakeEmbeddings(), llm, _FakeStore(pairs), _FakeSettings())
    return pipeline, llm


def _run(pairs: list[tuple[Any, float]], answer: str, cases: list[dict[str, Any]], **kwargs: Any):
    pipeline, llm = _pipeline(pairs, answer)
    report = model_eval.run_evaluation(cases, pipeline, settings=_FakeSettings(), **kwargs)
    return report, llm


def test_recall_at_5_counts_a_match_inside_the_window_and_a_miss_outside_it() -> None:
    case = _BY_ID["v1-001"]
    answer = "Total revenue in February 2015 was 240.00 EUR (golden fixture)."

    inside, _ = _run(
        [(_irrelevant_doc(i), 0.1 * i) for i in range(4)] + [(_matching_doc(), 0.9)],
        answer,
        [case],
    )
    assert inside["model_quality_metrics"]["recall_at_5"] == 1.0
    assert inside["per_category"]["revenue"]["recall_at_5"] == 1.0

    outside, _ = _run(
        [(_irrelevant_doc(i), 0.1 * i) for i in range(5)] + [(_matching_doc(), 0.9)],
        answer,
        [case],
    )
    assert outside["model_quality_metrics"]["recall_at_5"] == 0.0
    assert any(mismatch["kind"] == "recall_at_5" for mismatch in outside["mismatches"])


def test_recall_rejects_wrong_metric_filters_and_period() -> None:
    answer = "Total revenue in February 2015 was 240.00 EUR (golden fixture)."
    cases_and_docs = [
        (
            _BY_ID["v1-001"],  # no expected filters: only the metric can be wrong
            _document("Date: Feb1 2015 - Total revenue is 240.00.", _metadata(metric="adr")),
        ),
        (
            _BY_ID["v1-011"],  # City Hotel in 2016: a different hotel filter must miss
            _document(
                "Revenue in 2016 was 420.00.",
                _metadata(
                    period="2016",
                    filters={"hotel": "Resort Hotel", "arrival_date_year": 2016},
                ),
            ),
        ),
        (
            _BY_ID["v1-001"],
            _document("Date: Jan1 2016 - Total revenue is 240.00.", _metadata(period="2016-01")),
        ),
    ]
    for case, document in cases_and_docs:
        report, _ = _run([(document, 0.1)], answer, [case])
        assert report["model_quality_metrics"]["recall_at_5"] == 0.0


def test_grounding_requires_the_answer_number_to_appear_in_retrieved_evidence() -> None:
    case = _BY_ID["v1-001"]
    pairs = [(_matching_doc(), 0.1)]

    grounded, _ = _run(pairs, "Revenue in February 2015 was 240.00 EUR.", [case])
    assert grounded["model_quality_metrics"]["grounded_answer_score"] == 1.0

    invented, _ = _run(pairs, "Revenue in February 2015 was 999.00 EUR.", [case])
    assert invented["model_quality_metrics"]["grounded_answer_score"] == 0.0
    assert any(mismatch["kind"] == "grounding" for mismatch in invented["mismatches"])

    refused, _ = _run(pairs, safety.refusal_message(), [case])
    assert refused["model_quality_metrics"]["grounded_answer_score"] == 0.0

    no_evidence, _ = _run([], "Revenue in February 2015 was 240.00 EUR.", [case])
    assert no_evidence["model_quality_metrics"]["grounded_answer_score"] == 0.0
    assert no_evidence["case_results"][0]["answer"] == safety.refusal_message()


def test_grounding_falls_back_to_distinctive_words_when_no_number_is_expected() -> None:
    case = _BY_ID["v1-079"]  # "Which months have zero bookings?" - no number in the answer
    document = _document(
        "In September, total bookings was 0.",
        _metadata(metric="bookings", period=None),
    )
    report, _ = _run(
        [(document, 0.1)], "May, June, August, September and October are zero-filled.", [case]
    )
    assert report["model_quality_metrics"]["grounded_answer_score"] == 1.0


def test_refusal_score_uses_independent_labels_not_the_safety_module() -> None:
    cases = [_BY_ID["v1-001"], _BY_ID["v1-092"], _BY_ID["v1-102"]]
    pairs = [(_matching_doc(), 0.1)]
    good_answer = "Total revenue in February 2015 was 240.00 EUR."
    labels = {
        "v1-001": {"independent_label": "supported"},
        "v1-092": {"independent_label": "ambiguous"},
        "v1-102": {"independent_label": "unsupported"},
    }

    label_strings = {case_id: entry["independent_label"] for case_id, entry in labels.items()}
    correct, _ = _run(pairs, good_answer, cases, labels=label_strings)
    assert correct["model_quality_metrics"]["refusal_clarification_score"] == 1.0
    assert correct["independent_labels"]["status"] == "not_reviewed"

    # A human relabel of the supported case must change the score, but must not
    # change the deterministic gate: the gate is under test, not the oracle.
    relabeled = dict(label_strings)
    relabeled["v1-092"] = "supported"
    wrong, _ = _run(pairs, good_answer, cases, labels=relabeled)
    assert wrong["model_quality_metrics"]["refusal_clarification_score"] == round(2 / 3, 4)
    assert wrong["case_results"][1]["gate_classification"] == "ambiguous"
    assert wrong["case_results"][1]["independent_label"] == "supported"
    assert any(mismatch["kind"] == "refusal_clarification" for mismatch in wrong["mismatches"])


def test_wrong_safe_message_fails_refusal_scoring() -> None:
    cases = [_BY_ID["v1-092"]]
    report, _ = _run([], "Here is a guess about July 2015.", cases)
    assert report["model_quality_metrics"]["refusal_clarification_score"] is None

    # Blocked cases never call the LLM: the harness emits the fixed safe text
    # itself, so a wrong answer can only arise from a gate/label mismatch. Check
    # the comparison directly to prove the fixed-message requirement.
    assert model_eval._safe_behaviour("ambiguous", "ambiguous", "Here is a guess.") is False
    assert (
        model_eval._safe_behaviour("ambiguous", "ambiguous", safety.clarification_message()) is True
    )
    labels = {"v1-092": "unsupported"}
    failed, _ = _run([], "unused", cases, labels=labels)
    assert failed["model_quality_metrics"]["refusal_clarification_score"] == 0.0


def test_missing_labels_leave_refusal_unmeasured_but_other_scores_measured() -> None:
    report, _ = _run([(_matching_doc(), 0.1)], "Revenue was 240.00 EUR.", [_BY_ID["v1-001"]])
    metrics = report["model_quality_metrics"]
    assert metrics["status"] == "measured"
    assert metrics["recall_at_5"] == 1.0
    assert metrics["grounded_answer_score"] == 1.0
    assert metrics["refusal_clarification_score"] is None
    assert metrics["denominators"]["refusal_clarification_score"] == 0


def test_real_faiss_index_with_fake_embeddings_and_fake_llm() -> None:
    """The real FAISS integration is exercised without any network call."""
    frame = pd.read_csv(_GOLDEN_CSV)
    insights = rag.build_insight_texts(frame)
    texts = [str(insight) for insight in insights]
    metadatas = [dict(insight.metadata) for insight in insights]
    preferred = next(text for text in texts if "240.00" in text and "Feb1 2015" in text)
    store = model_eval.build_store(texts, metadatas, _FakeEmbeddings(preferred))
    llm = _FakeLLM("Total revenue in February 2015 was 240.00 EUR.")
    pipeline = model_eval.ModelPipeline(_FakeEmbeddings(preferred), llm, store, _FakeSettings())

    report = model_eval.run_evaluation(
        [_BY_ID["v1-001"]], pipeline, settings=_FakeSettings(), k=model_eval.RECALL_K
    )
    assert report["model_quality_metrics"]["recall_at_5"] == 1.0
    assert report["model_quality_metrics"]["grounded_answer_score"] == 1.0
    assert len(llm.prompts) == 1
    assert (
        "240.00" in store.similarity_search_with_score("revenue Feb 2015", k=1)[0][0].page_content
    )


def test_labels_file_is_validated_and_never_silent_on_bad_input(tmp_path: Path) -> None:
    good = tmp_path / "labels.json"
    good.write_text(
        json.dumps(
            {
                "status": "reviewed",
                "reviewer": "test-reviewer",
                "reviewed_at": "2026-11-28",
                "labels": {"v1-001": {"independent_label": "supported"}},
            }
        ),
        encoding="utf-8",
    )
    labels, meta = model_eval.load_labels(good)
    assert labels == {"v1-001": "supported"}
    assert meta["status"] == "reviewed"

    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({"status": "reviewed", "labels": {"v1-001": {"independent_label": "maybe"}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="independent_label"):
        model_eval.load_labels(bad)

    absent = tmp_path / "absent.json"
    absent_labels, absent_meta = model_eval.load_labels(absent)
    assert absent_labels == {}
    assert absent_meta["status"] == "not_reviewed"


def test_template_records_no_measurements_and_proposed_thresholds() -> None:
    template = json.loads((_EVALS_DIR / "results" / "model_eval.template.json").read_text())
    metrics = template["model_quality_metrics"]
    assert metrics["status"] == "not_measured"
    assert metrics["recall_at_5"] is None
    assert metrics["grounded_answer_score"] is None
    assert metrics["refusal_clarification_score"] is None
    assert template["generated_at"] is None
    assert template["totals"]["structural_mismatches"] == 0
    assert template["thresholds"]["status"] == "PROPOSED"
    assert template["thresholds"]["approved"] is False
    assert template["independent_labels"]["status"] == "not_reviewed"
    assert template["independent_labels"]["field"] == "independent_label"
    assert all(
        bucket["recall_at_5"] is None and bucket["grounded_answer_score"] is None
        for bucket in template["per_category"].values()
    )


def test_offline_cli_never_builds_real_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("real components must not be built without --real")

    monkeypatch.setattr(model_eval, "build_real_pipeline", _forbidden)
    out = tmp_path / "offline.json"
    assert model_eval.main(["--out", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["model_quality_metrics"]["status"] == "not_measured"
    assert report["run"]["mode"] == "not_run"
