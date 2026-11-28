"""Citation regression tests for ``/ask`` using in-memory fake vector stores.

Retrieval results are supplied directly, so these tests need no Ollama, FAISS
index or database. They cover the mapping from retrieved document metadata to
the ``citations`` field of the response, including deduplication and fallbacks.
"""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
from langchain_core.language_models.llms import LLM
from langchain_core.runnables import RunnableLambda

import rag
import safety
import schemas
import sessions
from config import settings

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
    assert citation.supporting_values == [{"year": 2015, "month": "Feb", "total_revenue": 240.0}]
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


# ---------------------------------------------------------------------------
# U0 RAG-correctness regressions
# ---------------------------------------------------------------------------


def _indexed_document(scope: dict) -> SimpleNamespace:
    """Minimal FAISS-shaped document carrying one filter provenance."""
    return SimpleNamespace(
        page_content=f"Revenue for {scope}",
        metadata={
            "type": "insight",
            "metric": "total_revenue",
            "filters": scope,
            "period": None,
            "supporting_values": [],
        },
    )


class _RecordingChain:
    """Capture the context handed to the answer chain, without a model."""

    def __init__(self, answer: str = "Gated answer") -> None:
        self.answer = answer
        self.calls: list[dict] = []

    def invoke(self, inputs: dict) -> dict[str, str]:
        self.calls.append(dict(inputs))
        return {"answer": self.answer}


class _EchoLLM(LLM):
    """Real LangChain LLM that echoes the rendered prompt, recording every call."""

    prompts: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "echo"

    def _call(self, prompt: str, stop=None, run_manager=None, **kwargs) -> str:
        self.prompts.append(prompt)
        return f"answer from: {prompt}"


class _TwoShotStore:
    """Return different documents on the first and any later retrieval."""

    def __init__(self, first: object, later: object) -> None:
        self.first = first
        self.later = later
        self.calls: list[tuple[str, int]] = []

    def similarity_search_with_score(self, query: str, k: int = rag.RETRIEVAL_K):
        self.calls.append((query, k))
        return [(self.first if len(self.calls) == 1 else self.later, 0.9)]


def test_answer_gate_and_citations_use_one_retrieval_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second retrieval returning different docs must not affect the answer."""
    gated = _revenue_doc("Total revenue is 240.00.")
    other = _revenue_doc("Total revenue is 999.00.")
    other.metadata["dataset_version"] = "v-ungated"
    store = _TwoShotStore(gated, other)
    chain = _RecordingChain()
    monkeypatch.setattr(rag, "vector_store", store)
    monkeypatch.setattr(rag, "qa_chain", chain)

    response = _ask()

    assert response.status == "answered"
    # If /ask retrieved twice, the second search would overwrite the context.
    assert len(store.calls) == 1
    assert chain.calls[0]["context"] == gated.page_content
    assert response.answer == chain.answer
    assert [citation.text for citation in response.citations] == [gated.page_content]
    assert [citation.dataset_version for citation in response.citations] == ["v-test-1"]
    assert "999.00" not in chain.calls[0]["context"]


def test_real_single_retrieval_chain_never_overwrites_the_gated_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real LangChain stuff chain must consume the supplied text, not re-retrieve."""
    gated = _revenue_doc("Total revenue is 240.00.")
    other = _revenue_doc("Total revenue is 999.00.")

    def _boom(_: object) -> None:
        raise AssertionError("the history-aware retriever must not run")

    llm = _EchoLLM()
    store = _TwoShotStore(gated, other)
    chain = rag._SingleRetrievalQA(llm, SimpleNamespace(as_retriever=lambda: RunnableLambda(_boom)))
    monkeypatch.setattr(rag, "vector_store", store)
    monkeypatch.setattr(rag, "qa_chain", chain)

    response = _ask()

    assert response.status == "answered"
    assert len(store.calls) == 1
    assert llm.prompts, "the answer prompt must have been rendered"
    assert all("Total revenue is 240.00." in prompt for prompt in llm.prompts)
    assert all("999.00" not in prompt for prompt in llm.prompts)
    assert "Total revenue is 240.00." in response.answer
    assert "999.00" not in response.answer
    assert [citation.text for citation in response.citations] == [gated.page_content]


def test_ask_retries_transient_generation_errors_through_the_bounded_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F23: /ask uses the retry-capable invocation path, not a raw chain call."""
    calls: list[int] = []

    class _FlakyQAChain:
        def invoke(self, inputs: dict) -> dict[str, str]:
            calls.append(1)
            if len(calls) < 3:
                raise httpx.ConnectError("simulated Ollama connection drop")
            return {"answer": "recovered"}

    monkeypatch.setattr(rag, "vector_store", _ScoredStore([(_revenue_doc(), 0.25)]))
    monkeypatch.setattr(rag, "qa_chain", _FlakyQAChain())
    monkeypatch.setattr(settings, "ollama_max_retries", 2)

    response = _ask()

    assert response.status == "answered"
    assert response.answer == "recovered"
    assert len(calls) == 3


def test_history_aware_retriever_uses_a_dedicated_standalone_question_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rephrase prompt asks a question; it is not the answer/refusal prompt."""
    captured: dict[str, object] = {}

    def _capture(llm, retriever, prompt):
        captured["prompt"] = prompt
        return object()

    monkeypatch.setattr(rag, "_build_llm", lambda: object())
    monkeypatch.setattr(rag, "create_history_aware_retriever", _capture)
    monkeypatch.setattr(rag, "create_stuff_documents_chain", lambda llm, prompt: object())
    monkeypatch.setattr(rag, "create_retrieval_chain", lambda retriever, chain: object())

    class _Store:
        def as_retriever(self) -> object:
            return object()

    rag._build_qa_chain(_Store())

    prompt = captured["prompt"]
    assert prompt is rag._STANDALONE_QUESTION_PROMPT
    assert prompt is not rag._ANSWER_PROMPT
    assert prompt.input_variables == ["chat_history", "input"]
    assert prompt.template.rstrip().endswith("Standalone question:")
    rendered = prompt.format(
        chat_history="user: What was July revenue?\nai: 240.00", input="And August?"
    )
    assert rendered.rstrip().endswith("Standalone question:")
    assert "And August?" in rendered
    assert safety.refusal_message() not in rendered
    assert "Answer:" not in rendered


def test_incremental_updates_preserve_and_recover_the_filter_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A NOTIFY after a filtered rebuild cannot merge unfiltered documents."""

    class _FakeStore:
        def __init__(self, texts: list[str], metadatas: list[dict]) -> None:
            self.docstore = SimpleNamespace(
                docs={
                    str(index): SimpleNamespace(page_content=text, metadata=metadata)
                    for index, (text, metadata) in enumerate(zip(texts, metadatas, strict=True))
                }
            )

        @classmethod
        def from_texts(cls, texts, embedding, metadatas):
            return cls(list(texts), [dict(item) for item in metadatas])

        def as_retriever(self) -> object:
            return object()

        def save_local(self, path: str) -> None:
            target = Path(path)
            target.mkdir(parents=True, exist_ok=True)
            for name in ("index.faiss", "index.pkl"):
                (target / name).write_text("fake", encoding="utf-8")

    monkeypatch.setattr(rag, "FAISS", _FakeStore)
    monkeypatch.setattr(rag, "_build_llm", lambda: object())
    monkeypatch.setattr(
        rag, "create_history_aware_retriever", lambda llm, retriever, prompt: object()
    )
    monkeypatch.setattr(rag, "create_stuff_documents_chain", lambda llm, prompt: object())
    monkeypatch.setattr(rag, "create_retrieval_chain", lambda retriever, chain: object())
    monkeypatch.setattr(rag, "vector_store", None)
    monkeypatch.setattr(rag, "qa_chain", None)
    monkeypatch.setattr(rag.settings, "faiss_index_dir", str(tmp_path / "faiss_index"))
    monkeypatch.setattr(
        rag.repository, "fetch_filtered_bookings", lambda active_filters=None: object()
    )
    monkeypatch.setattr(rag, "apply_filters", lambda df, filters: df)

    version = {"value": "old"}

    def _insights(df, active_filters=None):
        scope = active_filters.model_dump(exclude_none=True) if active_filters else {}
        return [
            rag.InsightText(
                f"Revenue {version['value']} {scope}",
                {
                    "type": "insight",
                    "metric": "total_revenue",
                    "filters": scope,
                    "period": None,
                    "supporting_values": [{"year": 2017, "month": "July"}],
                },
            )
        ]

    monkeypatch.setattr(rag, "build_insight_texts", _insights)

    def _live() -> list[str]:
        return [doc.page_content for doc in rag.vector_store.docstore.docs.values()]

    filtered = schemas.AnalyticsFilters(hotel="City Hotel")
    payload = [json.dumps({"arrival_date_year": 2017, "arrival_date_month": "July"})]

    rag.update_insights(filtered)
    assert all("City Hotel" in text for text in _live())

    version["value"] = "new"
    rag.update_insights(changed_payloads=payload, active_filters=filtered)
    texts = _live()
    assert all("City Hotel" in text for text in texts)
    assert any("new" in text for text in texts)
    assert not any("old" in text for text in texts)

    # A NOTIFY without explicit filters recovers the scope from the LIVE index;
    # the store must stay installed for recovery to run at all.
    version["value"] = "recovered"
    rag.update_insights(changed_payloads=payload)
    texts = _live()
    assert texts
    assert all("City Hotel" in text for text in texts)
    assert all("recovered" in text for text in texts)
    assert not any("old" in text for text in texts)


def test_ambiguous_filter_provenance_keeps_the_live_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Mixed scopes must not become an unfiltered rebuild."""
    docs = {
        "a": _indexed_document({"hotel": "City Hotel"}),
        "b": _indexed_document({"hotel": "Resort Hotel"}),
    }
    store = SimpleNamespace(docstore=SimpleNamespace(docs=docs))
    monkeypatch.setattr(rag, "vector_store", store)
    monkeypatch.setattr(rag, "qa_chain", object())

    index_dir = tmp_path / "faiss_index"
    index_dir.mkdir()
    for name in ("index.faiss", "index.pkl"):
        (index_dir / name).write_text("fake", encoding="utf-8")
    monkeypatch.setattr(rag.settings, "faiss_index_dir", str(index_dir))

    def _no_rebuild(*args: object, **kwargs: object) -> None:
        raise AssertionError("an ambiguous filter scope must not trigger a rebuild")

    monkeypatch.setattr(rag, "build_insight_texts", _no_rebuild)
    caplog.set_level(logging.ERROR, logger="rag")

    rag.update_insights(
        changed_payloads=[json.dumps({"arrival_date_year": 2017, "arrival_date_month": "July"})]
    )

    assert rag.vector_store is store
    assert rag.is_ready() is True
    assert any("Refusing an unfiltered rebuild" in record.getMessage() for record in caplog.records)


def test_unenumerable_filter_scope_keeps_the_live_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty/unreadable live docstore must not become an unfiltered rebuild (L2)."""
    store = SimpleNamespace(docstore=SimpleNamespace(docs={}))
    monkeypatch.setattr(rag, "vector_store", store)
    monkeypatch.setattr(rag, "qa_chain", object())

    index_dir = tmp_path / "faiss_index"
    index_dir.mkdir()
    for name in ("index.faiss", "index.pkl"):
        (index_dir / name).write_text("fake", encoding="utf-8")
    monkeypatch.setattr(rag.settings, "faiss_index_dir", str(index_dir))

    def _no_rebuild(*args: object, **kwargs: object) -> None:
        raise AssertionError("an unrecoverable filter scope must not trigger a rebuild")

    monkeypatch.setattr(rag, "build_insight_texts", _no_rebuild)
    caplog.set_level(logging.ERROR, logger="rag")

    rag.update_insights(
        changed_payloads=[json.dumps({"arrival_date_year": 2017, "arrival_date_month": "July"})]
    )

    assert rag.vector_store is store
    assert rag.is_ready() is True
    assert any("scope cannot be enumerated" in record.getMessage() for record in caplog.records)
