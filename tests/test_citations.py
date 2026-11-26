"""Citation regression tests for ``/ask`` using in-memory fake vector stores.

Retrieval results are supplied directly, so these tests need no Ollama, FAISS
index or database. They cover the mapping from retrieved document metadata to
the ``citations`` field of the response, including deduplication and fallbacks.
"""

import asyncio
from types import SimpleNamespace

import pandas as pd
import pytest

import rag
import safety
import schemas
import sessions

_REQUIRED_CITATION_KEYS = {
    "metric",
    "source",
    "dataset_version",
    "period",
    "filters",
    "supporting_values",
    "text",
    "score",
}
_QUESTION = "What was February revenue?"


def _document(text: str, **metadata: object) -> SimpleNamespace:
    """Build a LangChain-like document without importing LangChain."""
    return SimpleNamespace(page_content=text, metadata=dict(metadata))


def _revenue_doc(text: str = "Total revenue is 240.00.") -> SimpleNamespace:
    """One metadata-bearing revenue insight, as stored in FAISS."""
    return _document(
        text,
        type="insight",
        metric="total_revenue",
        source="test_bookings",
        dataset_version="v-test-1",
        period="2015 months 2-3",
        filters={"hotel": "City Hotel", "month_from": 2, "month_to": 3},
        supporting_values=[{"year": 2015, "month": "Feb", "total_revenue": 240.0}],
        generated_at="2026-01-01T00:00:00+00:00",
        dimensions=["date"],
    )


class _ScoredStore:
    """Fake store returning prepared (document, score) pairs."""

    def __init__(self, results: list[tuple[object, float]]) -> None:
        self.results = results
        self.calls: list[tuple[str, int]] = []

    def similarity_search_with_score(self, query: str, k: int = rag.RETRIEVAL_K):
        self.calls.append((query, k))
        return list(self.results)

    def similarity_search(self, query: str, k: int = rag.RETRIEVAL_K):
        raise AssertionError("scored search should be used when available")


class _SimpleStore:
    """Fake store without score support, exercising the fallback path."""

    def __init__(self, documents: list[object]) -> None:
        self.documents = documents

    def similarity_search(self, query: str, k: int = rag.RETRIEVAL_K):
        return list(self.documents)


class _FakeQAChain:
    """Return a fixed answer shape; no model is invoked."""

    def invoke(self, inputs: dict) -> dict[str, str]:
        return {"answer": f"Mocked answer to: {inputs['input']}"}


@pytest.fixture(autouse=True)
def isolated_rag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test an isolated session store and a stub QA chain."""
    monkeypatch.setattr(rag, "session_store", sessions.SessionStore())
    monkeypatch.setattr(rag, "qa_chain", _FakeQAChain())


def _ask() -> schemas.AskResponse:
    """Ask one question through the real route with a fake store installed."""
    return asyncio.run(rag.answer_question(schemas.AskRequest(question=_QUESTION)))


def test_citations_come_only_from_retrieved_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bookings = _document(
        "Country GBR had 3 bookings.",
        type="insight",
        metric="bookings",
        source="other_dataset",
        dataset_version="v-other",
        period=None,
        filters={},
        supporting_values=[{"country": "GBR", "bookings": 3}],
    )
    store = _ScoredStore([(_revenue_doc(), 0.25), (bookings, 0.75)])
    monkeypatch.setattr(rag, "vector_store", store)

    response = _ask()

    assert response.answer == f"Mocked answer to: {_QUESTION}"
    assert len(response.citations) == 2
    assert [citation.metric for citation in response.citations] == [
        "total_revenue",
        "bookings",
    ]
    assert [citation.source for citation in response.citations] == [
        "test_bookings",
        "other_dataset",
    ]
    for citation in response.citations:
        assert set(citation.model_dump()) == _REQUIRED_CITATION_KEYS
    assert store.calls == [(_QUESTION, rag.RETRIEVAL_K)]


def test_supporting_values_and_provenance_are_propagated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rag, "vector_store", _ScoredStore([(_revenue_doc(), 1.5)]))

    citation = _ask().citations[0]

    assert citation.metric == "total_revenue"
    assert citation.source == "test_bookings"
    assert citation.dataset_version == "v-test-1"
    assert citation.period == "2015 months 2-3"
    assert citation.filters == {"hotel": "City Hotel", "month_from": 2, "month_to": 3}
    assert citation.supporting_values == [
        {"year": 2015, "month": "Feb", "total_revenue": 240.0}
    ]
    assert citation.text == "Total revenue is 240.00."
    assert citation.score == 1.5


def test_duplicate_documents_are_deduplicated_by_metric_period_and_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_period = _revenue_doc()
    other_period.metadata["period"] = "2016"
    monkeypatch.setattr(
        rag,
        "vector_store",
        _ScoredStore(
            [
                (_revenue_doc(), 0.1),
                (_revenue_doc(), 0.2),  # same key: dropped
                (other_period, 0.3),  # different period: kept
            ]
        ),
    )

    citations = _ask().citations

    assert len(citations) == 2
    assert citations[0].score == 0.1  # first occurrence wins
    assert citations[1].period == "2016"


def test_no_retrieved_documents_returns_safe_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rag, "vector_store", _ScoredStore([]))

    response = _ask()

    assert response.status == "refused"
    assert response.answer == safety.refusal_message()
    assert response.citations == []


def test_store_without_scores_yields_none_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rag, "vector_store", _SimpleStore([_revenue_doc()]))

    citation = _ask().citations[0]

    assert citation.metric == "total_revenue"
    assert citation.score is None


def test_documents_without_metadata_do_not_produce_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rag, "vector_store", _SimpleStore([SimpleNamespace(page_content="plain text")])
    )

    assert _ask().citations == []


def test_insight_metadata_carries_supporting_values(golden_df: pd.DataFrame) -> None:
    insights = rag.build_insight_texts(golden_df)
    values = [
        value
        for text in insights
        if text.metadata["metric"] == "total_revenue"
        for value in text.metadata["supporting_values"]
    ]

    assert {"year": 2015, "month": "Feb", "total_revenue": 240.0} in values
