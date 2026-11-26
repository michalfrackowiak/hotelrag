"""Optional, manual smoke tests against a real Ollama server.

These tests are excluded from normal CI by the ``ollama_smoke`` marker and are
skipped unless ``OLLAMA_SMOKE=1`` is set. They require a running Ollama with the
configured models pulled (by default ``nomic-embed-text:latest`` and
``phi4:latest``) and are intended for a developer's local verification:

    OLLAMA_SMOKE=1 pytest -m ollama_smoke

No other test in the suite contacts Ollama.
"""

import os

import pytest

import config


@pytest.fixture(autouse=True)
def require_ollama_opt_in() -> None:
    """Only run real-model checks when the developer explicitly opts in."""
    if os.environ.get("OLLAMA_SMOKE") != "1":
        pytest.skip(
            "Set OLLAMA_SMOKE=1 to run optional real-model Ollama smoke tests",
            allow_module_level=False,
        )


@pytest.mark.ollama_smoke
def test_ollama_embeddings_return_non_empty_vector() -> None:
    """A real embedding model returns a usable, non-empty numeric vector."""
    from langchain_ollama import OllamaEmbeddings

    embeddings = OllamaEmbeddings(
        model=config.settings.ollama_embedding_model,
        base_url=config.settings.ollama_base_url,
    )
    vector = embeddings.embed_query("hotel booking revenue smoke test")

    assert vector
    assert all(isinstance(value, (int, float)) for value in vector)


@pytest.mark.ollama_smoke
def test_ollama_generation_returns_non_empty_answer() -> None:
    """A real LLM returns a non-empty textual answer to a trivial prompt."""
    from langchain_ollama import OllamaLLM

    llm = OllamaLLM(
        model=config.settings.ollama_llm_model,
        base_url=config.settings.ollama_base_url,
    )
    answer = llm.invoke("Reply with the single word: ready")

    assert isinstance(answer, str)
    assert answer.strip()
