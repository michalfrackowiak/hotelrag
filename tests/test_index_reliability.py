"""Hermetic tests for atomic FAISS index replacement and recovery.

FAISS, embeddings, the LLM and the booking read are replaced by in-process
fakes; no Ollama, database or network access is needed. The fake store writes
``index.faiss``/``index.pkl`` so the real swap, readiness and recovery paths are
exercised.
"""

import shutil
import threading
from collections.abc import Iterator
from pathlib import Path

import pandas as pd
import pytest

import rag
from config import settings


def _booking_frame() -> pd.DataFrame:
    """Small deterministic stand-in for the repository's SQL read."""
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


def _write_index(index_dir: Path, marker: str) -> None:
    """Write a plausible on-disk index with a marker in both files."""
    index_dir.mkdir(parents=True, exist_ok=True)
    (index_dir / "index.faiss").write_text(marker, encoding="utf-8")
    (index_dir / "index.pkl").write_text(f"{marker}-pkl", encoding="utf-8")


class _FakeQAChain:
    """Fixed answer shape; never invokes a model."""

    def invoke(self, inputs: dict) -> dict[str, str]:
        return {"answer": "mocked"}


class _IndexState:
    """Shared recorder for the fake FAISS store used by one test."""

    def __init__(self) -> None:
        self.index_dir: Path | None = None
        self.saves: list[dict] = []
        self.active = 0
        self.max_active = 0
        self.save_hook = None
        self.fail_save = False
        self._counter = 0
        self._guard = threading.Lock()

    def _marker(self) -> str:
        with self._guard:
            self._counter += 1
            return f"index-{self._counter}"

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Patch FAISS and model builders with recorders closing over ``self``."""
        state = self

        class FakeStore:
            def __init__(self, marker: str) -> None:
                self.marker = marker

            def save_local(self, path: str) -> None:
                with state._guard:
                    state.active += 1
                    state.max_active = max(state.max_active, state.active)
                try:
                    if state.save_hook is not None:
                        state.save_hook(path)
                    if state.fail_save:
                        raise RuntimeError("simulated disk failure")
                    target = Path(path)
                    target.mkdir(parents=True, exist_ok=True)
                    (target / "index.faiss").write_text(self.marker, encoding="utf-8")
                    (target / "index.pkl").write_text(
                        f"{self.marker}-pkl", encoding="utf-8"
                    )
                    state.saves.append({"path": target, "marker": self.marker})
                finally:
                    with state._guard:
                        state.active -= 1

            def as_retriever(self) -> object:
                return object()

        class FakeFAISS:
            @classmethod
            def from_texts(cls, texts, embedding, metadatas) -> FakeStore:
                return FakeStore(state._marker())

        monkeypatch.setattr(rag, "FAISS", FakeFAISS)
        monkeypatch.setattr(rag, "OllamaEmbeddings", lambda **kwargs: object())
        monkeypatch.setattr(rag, "OllamaLLM", lambda **kwargs: object())
        monkeypatch.setattr(
            rag, "create_history_aware_retriever", lambda llm, retriever, prompt: retriever
        )
        monkeypatch.setattr(
            rag, "create_stuff_documents_chain", lambda llm, prompt: _FakeQAChain()
        )
        monkeypatch.setattr(rag, "create_retrieval_chain", lambda retriever, chain: chain)

    def leftovers(self) -> list[str]:
        """Temporary/backup directories left in the index parent."""
        parent = self.index_dir.parent
        return [
            path.name
            for path in parent.iterdir()
            if path.name.startswith(".faiss-")
        ]

    def live_marker(self) -> str:
        return (self.index_dir / "index.faiss").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def isolated_index(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_IndexState]:
    """Isolate the index directory, globals and settings for every test."""
    state = _IndexState()
    state.index_dir = tmp_path / "faiss_index"
    monkeypatch.setattr(settings, "faiss_index_dir", str(state.index_dir))
    monkeypatch.setattr(settings, "rag_index_recovery_mode", "rebuild")
    monkeypatch.setattr(settings, "rag_index_lock_timeout_seconds", 5.0)
    monkeypatch.setattr(rag, "vector_store", None)
    monkeypatch.setattr(rag, "qa_chain", None)
    monkeypatch.setattr(
        rag.repository, "fetch_filtered_bookings", lambda active_filters=None: _booking_frame()
    )
    state.install(monkeypatch)
    yield state


def test_rebuild_writes_temp_then_atomically_replaces_live_index(
    isolated_index: _IndexState,
) -> None:
    """Writes happen in a sibling temp dir; the live dir only changes on swap."""
    state = isolated_index
    _write_index(state.index_dir, "old")
    observed: list[str] = []

    def observe(path: str) -> None:
        observed.append(state.live_marker())

    state.save_hook = observe

    assert rag.is_ready() is False  # no in-memory globals yet
    rag.update_insights()

    assert len(state.saves) == 1
    saved_path = state.saves[0]["path"]
    assert saved_path.parent == state.index_dir.parent
    assert saved_path.name.startswith(".faiss-")
    assert saved_path != state.index_dir
    assert observed == ["old"]  # no partial state visible while writing
    assert state.live_marker() == state.saves[0]["marker"]
    assert (state.index_dir / "index.pkl").is_file()
    assert state.leftovers() == []
    assert rag.is_ready() is True


def test_concurrent_rebuilds_are_serialized_by_the_lock(
    isolated_index: _IndexState,
) -> None:
    """Two simultaneous rebuilds never write to the index at the same time."""
    state = isolated_index
    entered = threading.Event()
    release = threading.Event()

    def block_once(path: str) -> None:
        entered.set()
        assert release.wait(timeout=5)

    state.save_hook = block_once
    errors: list[Exception] = []

    def rebuild() -> None:
        try:
            rag.update_insights()
        except Exception as exc:  # pragma: no cover - only on a real failure
            errors.append(exc)

    threads = [threading.Thread(target=rebuild) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert entered.wait(timeout=5)
    assert state.active == 1  # the second caller is still waiting on the lock
    release.set()
    for thread in threads:
        thread.join(timeout=5)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert state.max_active == 1
    assert len(state.saves) == 2
    assert len({save["marker"] for save in state.saves}) == 2
    assert state.leftovers() == []
    assert rag.is_ready() is True


def test_corrupt_index_is_rebuilt_in_default_mode(isolated_index: _IndexState) -> None:
    """A dir missing index.pkl is invalid and is rebuilt from the source."""
    state = isolated_index
    _write_index(state.index_dir, "corrupt")
    (state.index_dir / "index.pkl").unlink()

    assert rag.is_ready() is False
    assert rag.ensure_index_ready() is True

    assert len(state.saves) == 1
    assert state.live_marker() == state.saves[0]["marker"]
    assert (state.index_dir / "index.pkl").is_file()
    assert rag.is_ready() is True
    assert state.leftovers() == []


def test_fail_mode_surfaces_clear_error_for_corrupt_index(
    isolated_index: _IndexState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fail`` mode raises instead of silently leaving an unhealthy service."""
    state = isolated_index
    _write_index(state.index_dir, "corrupt")
    (state.index_dir / "index.pkl").unlink()
    monkeypatch.setattr(settings, "rag_index_recovery_mode", "fail")

    with pytest.raises(RuntimeError, match="RAG_INDEX_RECOVERY_MODE=rebuild"):
        rag.ensure_index_ready()

    assert state.saves == []
    assert rag.vector_store is None and rag.qa_chain is None
    assert rag.is_ready() is False


def test_rebuild_failure_preserves_previous_index_and_globals(
    isolated_index: _IndexState,
) -> None:
    """A failed swap propagates and leaves the old index and globals intact."""
    state = isolated_index
    rag.update_insights()
    old_store, old_chain = rag.vector_store, rag.qa_chain
    old_faiss = state.live_marker()
    old_pkl = (state.index_dir / "index.pkl").read_text(encoding="utf-8")
    state.fail_save = True

    with pytest.raises(RuntimeError, match="simulated disk failure"):
        rag.update_insights()

    assert rag.vector_store is old_store
    assert rag.qa_chain is old_chain
    assert state.live_marker() == old_faiss
    assert (state.index_dir / "index.pkl").read_text(encoding="utf-8") == old_pkl
    assert rag.is_ready() is True
    assert state.leftovers() == []


def test_stale_index_with_live_globals_is_recovered(isolated_index: _IndexState) -> None:
    """Globals pointing at a vanished index are not ready and get rebuilt."""
    state = isolated_index
    rag.update_insights()
    assert rag.is_ready() is True
    shutil.rmtree(state.index_dir)

    assert rag.is_ready() is False  # stale in-memory state
    assert rag.ensure_index_ready() is True

    assert len(state.saves) == 2
    assert state.live_marker() == state.saves[-1]["marker"]
    assert rag.is_ready() is True
