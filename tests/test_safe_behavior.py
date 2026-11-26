"""Hermetic tests for the safe-behavior gate on ``/ask``.

Ollama, FAISS and the database are replaced by in-process fakes that record
whether they were called, so a refusal really does happen before generation.
"""

import asyncio
import re
from types import SimpleNamespace

import pytest

import rag
import safety
import schemas
import sessions

_SUPPORTED_QUESTION = "What was February revenue?"


class _FakeQAChain:
    """Record invocations and return a fixed answer without generating."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def invoke(self, inputs: dict) -> dict[str, str]:
        self.calls.append(dict(inputs))
        return {"answer": f"Mocked answer to: {inputs['input']}"}


class _ScoredStore:
    """Fake store returning prepared (document, score) pairs."""

    def __init__(self, results: list[tuple[object, float]]) -> None:
        self.results = results
        self.calls: list[tuple[str, int]] = []

    def similarity_search_with_score(self, query: str, k: int = rag.RETRIEVAL_K):
        self.calls.append((query, k))
        return list(self.results)


class _UnscoredStore:
    """Store with documents but no score support."""

    def __init__(self, documents: list[object]) -> None:
        self.documents = documents

    def similarity_search(self, query: str, k: int = rag.RETRIEVAL_K):
        return list(self.documents)


def _document(text: str = "Total revenue is 240.00.", **metadata: object):
    """Build a LangChain-like document without importing LangChain."""
    return SimpleNamespace(page_content=text, metadata=dict(metadata))


def _evidence(text: str = "Total revenue is 240.00."):
    return _document(
        text,
        type="insight",
        metric="total_revenue",
        source="test_bookings",
        dataset_version="v-test-1",
        period="2015 months 2-3",
        filters={},
        supporting_values=[{"month": "Feb", "total_revenue": 240.0}],
    )


@pytest.fixture
def chain(monkeypatch: pytest.MonkeyPatch) -> _FakeQAChain:
    """Give each test an isolated session store and a recording fake chain."""
    fake = _FakeQAChain()
    monkeypatch.setattr(rag, "qa_chain", fake)
    monkeypatch.setattr(rag, "session_store", sessions.SessionStore())
    return fake


def _ask(
    question: str, monkeypatch: pytest.MonkeyPatch, store: object
) -> schemas.AskResponse:
    """Ask a question through the real route with a fake store installed."""
    monkeypatch.setattr(rag, "vector_store", store)
    return asyncio.run(rag.answer_question(schemas.AskRequest(question=question)))


def test_non_analytics_question_is_refused_without_using_chain(
    chain: _FakeQAChain, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _ScoredStore([(_evidence(), 0.9)])

    response = _ask("What is the weather in Paris?", monkeypatch, store)

    assert response.status == "refused"
    assert response.answer == safety.refusal_message()
    assert response.citations == []
    assert chain.calls == []
    assert store.calls == []  # retrieval is skipped for out-of-scope questions
    assert rag.session_store.get_history(response.session_id) == [
        {"role": "user", "content": "What is the weather in Paris?"},
        {"role": "ai", "content": safety.refusal_message()},
    ]


def test_vague_question_asks_for_clarification_without_using_chain(
    chain: _FakeQAChain, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _ask("Which is best?", monkeypatch, _ScoredStore([(_evidence(), 0.9)]))

    assert response.status == "clarification"
    assert response.answer == safety.clarification_message()
    assert response.citations == []
    assert chain.calls == []


def test_supported_question_without_documents_is_refused(
    chain: _FakeQAChain, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _ask(_SUPPORTED_QUESTION, monkeypatch, _ScoredStore([]))

    assert response.status == "refused"
    assert response.answer == safety.refusal_message()
    assert response.citations == []
    assert chain.calls == []


def test_supported_question_with_low_scores_is_refused(
    chain: _FakeQAChain, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rag.settings, "rag_relevance_threshold", 0.5)
    monkeypatch.setattr(rag.settings, "rag_score_is_distance", False)
    store = _ScoredStore([(_evidence(), 0.1), (_document("Other insight"), 0.2)])

    response = _ask(_SUPPORTED_QUESTION, monkeypatch, store)

    assert response.status == "refused"
    assert response.answer == safety.refusal_message()
    assert response.citations == []
    assert chain.calls == []


def test_supported_question_with_good_evidence_is_answered(
    chain: _FakeQAChain, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _ScoredStore([(_evidence(), 0.9)])

    response = _ask(_SUPPORTED_QUESTION, monkeypatch, store)

    assert response.status == "answered"
    assert response.answer == f"Mocked answer to: {_SUPPORTED_QUESTION}"
    assert [citation.metric for citation in response.citations] == ["total_revenue"]
    assert [citation.source for citation in response.citations] == ["test_bookings"]
    assert len(chain.calls) == 1
    assert chain.calls[0]["input"] == _SUPPORTED_QUESTION
    assert rag.session_store.get_history(response.session_id) == [
        {"role": "user", "content": _SUPPORTED_QUESTION},
        {"role": "ai", "content": response.answer},
    ]


def test_store_without_scores_does_not_trigger_a_refusal(
    chain: _FakeQAChain, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _ask(_SUPPORTED_QUESTION, monkeypatch, _UnscoredStore([_evidence()]))

    assert response.status == "answered"
    assert len(chain.calls) == 1
    assert response.citations[0].score is None


@pytest.mark.parametrize(
    ("docs", "threshold", "score_is_distance", "expected"),
    [
        # Distance mode: the threshold is a MAXIMUM distance (lower is better).
        ([(_evidence(), 0.2)], 1.0, True, True),
        ([(_evidence(), 2.5)], 1.0, True, False),
        # Similarity mode: the threshold is a MINIMUM similarity (higher is better).
        ([(_evidence(), 0.9)], 0.5, False, True),
        ([(_evidence(), 0.1)], 0.5, False, False),
        # threshold <= 0 disables score filtering even for extreme scores.
        ([(_evidence(), 99.0)], 0.0, True, True),
        ([(_evidence(), -99.0)], -1.0, False, True),
    ],
)
def test_evidence_score_modes(
    docs: list[tuple[object, float]],
    threshold: float,
    score_is_distance: bool,
    expected: bool,
) -> None:
    assert safety.has_sufficient_evidence(docs, threshold, score_is_distance) is expected


def test_unscored_documents_are_accepted_with_an_active_threshold() -> None:
    assert safety.has_sufficient_evidence([_evidence()], 0.5, True) is True


def test_no_documents_are_insufficient_even_with_score_gate_disabled() -> None:
    assert safety.has_sufficient_evidence([], 0.0, True) is False


@pytest.mark.parametrize(
    ("distance", "expected_status"), [(0.2, "answered"), (4.0, "refused")]
)
def test_route_honors_distance_mode_threshold(
    chain: _FakeQAChain,
    monkeypatch: pytest.MonkeyPatch,
    distance: float,
    expected_status: str,
) -> None:
    monkeypatch.setattr(rag.settings, "rag_relevance_threshold", 1.0)
    monkeypatch.setattr(rag.settings, "rag_score_is_distance", True)

    response = _ask(
        _SUPPORTED_QUESTION, monkeypatch, _ScoredStore([(_evidence(), distance)])
    )

    assert response.status == expected_status
    assert len(chain.calls) == (1 if expected_status == "answered" else 0)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("What was February revenue?", "supported"),
        ("How many cancellations last month?", "supported"),
        ("What is ADR by hotel?", "supported"),
        ("How many bookings by country?", "supported"),
        ("What is the weather in Paris?", "unsupported"),
        ("Which is best?", "ambiguous"),
        ("What happened in July?", "ambiguous"),
        ("Tell me about hotels?", "ambiguous"),
    ],
)
def test_classification_rules_are_deterministic(question: str, expected: str) -> None:
    assert safety.classify_question(question) == expected


@pytest.mark.parametrize(
    "message", [safety.refusal_message(), safety.clarification_message()]
)
def test_safe_messages_contain_no_numeric_figures(message: str) -> None:
    assert re.search(r"\d", message) is None
