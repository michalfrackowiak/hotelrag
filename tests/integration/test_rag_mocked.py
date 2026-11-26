"""Integration test for the RAG rebuild and ``/ask`` path with mocked models.

Ollama embeddings and the LLM are replaced by deterministic in-process fakes,
and the LangChain chain builders are stubbed so no model call can escape. The
FAISS store itself is real, which verifies that ``update_insights()`` writes an
index into the configured directory and that ``is_ready()`` flips to True.
"""

import asyncio
from pathlib import Path

import pandas as pd
import pytest
from langchain_community.vectorstores import FAISS
from langchain_core.embeddings import Embeddings

import rag
import schemas
import sessions
from config import settings


class _FakeEmbeddings(Embeddings):
    """Deterministic embeddings with a stable dimension; never calls Ollama."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    @staticmethod
    def _vector(text: str) -> list[float]:
        return [float(len(text)), float(sum(ord(char) for char in text) % 97), 1.0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


class _FakeLLM:
    """Records construction arguments; no generation or network access."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeQAChain:
    """Return a fixed, safe answer shape instead of invoking a real model."""

    def invoke(self, inputs: dict) -> dict[str, str]:
        return {"answer": f"Mocked answer to: {inputs['input']}"}


def _booking_frame() -> pd.DataFrame:
    """Small, deterministic stand-in for the SQL read inside ``update_insights``."""
    return pd.DataFrame(
        [
            {
                "hotel": "City Hotel",
                "is_canceled": 0,
                "lead_time": 10,
                "arrival_date_year": 2017,
                "arrival_date_month": "July",
                "adr": 100.0,
                "stays_in_week_nights": 2,
                "stays_in_weekend_nights": 1,
                "country": "PRT",
                "revenue": 300.0,
            },
            {
                "hotel": "Resort Hotel",
                "is_canceled": 1,
                "lead_time": 20,
                "arrival_date_year": 2017,
                "arrival_date_month": "August",
                "adr": 200.0,
                "stays_in_week_nights": 1,
                "stays_in_weekend_nights": 1,
                "country": "GBR",
                "revenue": 400.0,
            },
        ]
    )


@pytest.mark.integration
def test_update_insights_and_ask_with_mocked_ollama(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build a real FAISS index from fake embeddings, then ask a question."""
    index_dir = tmp_path / "faiss_index"
    monkeypatch.setattr(settings, "faiss_index_dir", str(index_dir))
    # Restore RAG globals and use an isolated session store for this test.
    monkeypatch.setattr(rag, "vector_store", None)
    monkeypatch.setattr(rag, "qa_chain", None)
    monkeypatch.setattr(rag, "session_store", sessions.SessionStore())
    # The insight rebuild reads bookings with pandas; keep it fully in memory.
    monkeypatch.setattr(
        rag.pd, "read_sql", lambda *args, **kwargs: _booking_frame().copy()
    )

    embedding_calls: list[dict] = []
    llm_calls: list[dict] = []

    def fake_embeddings(**kwargs: object) -> _FakeEmbeddings:
        embedding_calls.append(kwargs)
        return _FakeEmbeddings(**kwargs)

    def fake_llm(**kwargs: object) -> _FakeLLM:
        llm_calls.append(kwargs)
        return _FakeLLM(**kwargs)

    monkeypatch.setattr(rag, "OllamaEmbeddings", fake_embeddings)
    monkeypatch.setattr(rag, "OllamaLLM", fake_llm)
    # LangChain's chain builders expect a full Runnable LLM; stubbing them
    # keeps the test hermetic while still exercising the RAG route itself.
    monkeypatch.setattr(
        rag, "create_history_aware_retriever", lambda llm, retriever, prompt: retriever
    )
    monkeypatch.setattr(
        rag, "create_stuff_documents_chain", lambda llm, prompt: _FakeQAChain()
    )
    monkeypatch.setattr(rag, "create_retrieval_chain", lambda retriever, chain: chain)

    assert rag.is_ready() is False

    rag.update_insights()

    assert rag.is_ready() is True
    assert isinstance(rag.vector_store, FAISS)
    assert (index_dir / "index.faiss").is_file()
    assert (index_dir / "index.pkl").is_file()
    assert embedding_calls[0]["model"] == settings.ollama_embedding_model
    assert llm_calls[0]["model"] == settings.ollama_llm_model

    question = "What was July revenue?"
    response = asyncio.run(rag.answer_question(schemas.AskRequest(question=question)))

    assert set(response.model_dump()) == {
        "answer",
        "session_id",
        "citations",
        "status",
    }
    assert response.answer == f"Mocked answer to: {question}"
    assert response.status == "answered"
    assert response.citations  # FAISS returned metadata-bearing insight documents
    history = rag.session_store.get_history(response.session_id)
    assert [message["role"] for message in history] == ["user", "ai"]
    assert rag.is_ready() is True
