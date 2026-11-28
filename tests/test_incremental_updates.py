"""Hermetic tests for notification debouncing and incremental insight updates.

FAISS, embeddings, the LLM, the QA chain and the booking read are in-process
fakes; no Ollama, database, network access or custom pytest marker is needed.
The fake store exposes a document store and writes real index files so the
atomic swap, readiness check and failure paths are exercised too.
"""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

import data_gen
import rag
from config import settings


def _booking_frame(
    july_revenue: float = 300.0,
    august_revenue: float = 400.0,
    city_adr: float = 100.0,
    resort_adr: float = 200.0,
) -> pd.DataFrame:
    """Two periods/hotels: changing one must not change the other's insight.

    The periods use different years so a full year + month identity matches
    only one of them.
    """
    return pd.DataFrame(
        [
            {
                "hotel": "City Hotel",
                "is_canceled": 0,
                "lead_time": 10,
                "arrival_date_year": 2017,
                "arrival_date_month": "July",
                "adr": city_adr,
                "stays_in_week_nights": 2,
                "stays_in_weekend_nights": 1,
                "country": "PRT",
                "revenue": july_revenue,
            },
            {
                "hotel": "Resort Hotel",
                "is_canceled": 1,
                "lead_time": 20,
                "arrival_date_year": 2016,
                "arrival_date_month": "August",
                "adr": resort_adr,
                "stays_in_week_nights": 1,
                "stays_in_weekend_nights": 1,
                "country": "GBR",
                "revenue": august_revenue,
            },
        ]
    )


class _FakeDocument:
    """Minimal stand-in for a LangChain Document."""

    def __init__(self, text: str, metadata: dict) -> None:
        self.page_content = text
        self.metadata = metadata


class _FakeDocStore:
    def __init__(self, docs: dict[str, _FakeDocument]) -> None:
        self.docs = docs


class _IndexState:
    """Recorder shared by the fake store installed for one test."""

    def __init__(self, index_dir: Path) -> None:
        self.index_dir = index_dir
        self.saves: list[dict] = []
        self.fail_save = False
        self.holder: dict[str, pd.DataFrame] = {}
        self._counter = 0
        self._guard = threading.Lock()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        state = self

        class FakeStore:
            def __init__(self, texts: list[str], metadatas: list[dict]) -> None:
                with state._guard:
                    state._counter += 1
                    self.marker = f"index-{state._counter}"
                self.docstore = _FakeDocStore(
                    {
                        str(index): _FakeDocument(text, dict(metadata))
                        for index, (text, metadata) in enumerate(
                            zip(texts, metadatas, strict=False)
                        )
                    }
                )

            def save_local(self, path: str) -> None:
                if state.fail_save:
                    raise RuntimeError("simulated disk failure")
                target = Path(path)
                target.mkdir(parents=True, exist_ok=True)
                (target / "index.faiss").write_text(self.marker, encoding="utf-8")
                (target / "index.pkl").write_text(f"{self.marker}-pkl", encoding="utf-8")
                state.saves.append(
                    {
                        "path": target,
                        "marker": self.marker,
                        "texts": [doc.page_content for doc in self.docstore.docs.values()],
                    }
                )

            def as_retriever(self) -> object:
                return object()

        class FakeFAISS:
            @classmethod
            def from_texts(cls, texts, embedding, metadatas) -> FakeStore:
                return FakeStore(list(texts), [dict(item) for item in metadatas])

        monkeypatch.setattr(rag, "FAISS", FakeFAISS)
        monkeypatch.setattr(rag, "OllamaEmbeddings", lambda **kwargs: object())
        monkeypatch.setattr(rag, "OllamaLLM", lambda **kwargs: object())
        monkeypatch.setattr(
            rag,
            "create_history_aware_retriever",
            lambda llm, retriever, prompt: retriever,
        )
        monkeypatch.setattr(rag, "create_stuff_documents_chain", lambda llm, prompt: object())
        monkeypatch.setattr(rag, "create_retrieval_chain", lambda retriever, chain: object())
        monkeypatch.setattr(
            rag.repository,
            "fetch_filtered_bookings",
            lambda active_filters=None: state.holder["df"].copy(),
        )


@pytest.fixture
def index_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolate the index directory, globals, settings and all fake services."""
    state = _IndexState(tmp_path / "faiss_index")
    state.holder["df"] = _booking_frame()
    monkeypatch.setattr(settings, "faiss_index_dir", str(state.index_dir))
    monkeypatch.setattr(settings, "rag_incremental_updates", True)
    monkeypatch.setattr(settings, "rag_rebuild_debounce_seconds", 0.0)
    monkeypatch.setattr(settings, "rag_index_recovery_mode", "rebuild")
    monkeypatch.setattr(settings, "rag_index_lock_timeout_seconds", 5.0)
    monkeypatch.setattr(rag, "vector_store", None)
    monkeypatch.setattr(rag, "qa_chain", None)
    state.install(monkeypatch)
    yield state


def _live_texts() -> list[str]:
    return [doc.page_content for doc in rag.vector_store.docstore.docs.values()]


def _revenue(texts: list[str], month: str, value: float, year: int = 2017) -> bool:
    needle = f"Date: {month}1 {year} - Total revenue is {value:.2f}."
    return needle in texts


def test_parse_changed_keys_ignores_bare_ids_and_unsupported_fields() -> None:
    """JSON dimension fields are parsed; a bare booking id yields no keys."""
    keys = rag._parse_changed_keys(
        [
            json.dumps(
                {
                    "arrival_date_year": "2017",
                    "arrival_date_month": "jul",
                    "hotel": "City Hotel",
                    "country": "PRT",
                    "is_canceled": 1,
                    "booking_id": 7,
                }
            ),
            "42",
        ]
    )

    assert keys == {
        "arrival_date_year": {"2017"},
        "arrival_date_month": {"July"},
        "hotel": {"City Hotel"},
        "country": {"PRT"},
        "is_canceled": {"1"},
    }


def test_debouncer_coalesces_rapid_notifications_into_one_flush() -> None:
    """A burst of payloads produces one flush containing all of them."""
    debouncer = data_gen.NotificationDebouncer(debounce_seconds=0.5)
    for index in range(5):
        debouncer.add(f"payload-{index}", now=index * 0.1)

    assert debouncer.flush_due(now=0.4) is None
    assert debouncer.flush_due(now=1.0) == [f"payload-{index}" for index in range(5)]
    assert debouncer.flush_due(now=2.0) is None  # never flush the same batch twice


def test_debouncer_flushes_only_after_the_quiet_period() -> None:
    """Each arrival restarts the window; expiry then flushes once."""
    debouncer = data_gen.NotificationDebouncer(debounce_seconds=1.0)
    debouncer.add("first", now=10.0)

    assert debouncer.seconds_until_flush(now=10.25) == 0.75
    assert debouncer.flush_due(now=10.25) is None
    debouncer.add("second", now=10.5)  # resets the quiet period
    assert debouncer.flush_due(now=11.0) is None
    assert debouncer.flush_due(now=11.5) == ["first", "second"]


def test_debouncer_flush_pending_drains_a_partial_batch() -> None:
    """Shutdown drains notifications that have not yet reached the window end."""
    debouncer = data_gen.NotificationDebouncer(debounce_seconds=10.0)
    assert debouncer.flush_pending() is None
    debouncer.add("late", now=0.0)
    assert debouncer.flush_due(now=0.1) is None
    assert debouncer.flush_pending() == ["late"]
    assert debouncer.flush_pending() is None


def test_listener_survives_a_transient_poll_failure_and_reconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F10: one failing poll must not kill the listener thread permanently."""
    data_gen._notification_stop_event.clear()
    monkeypatch.setattr(
        data_gen, "notification_listener_state", data_gen.NotificationListenerState()
    )
    monkeypatch.setattr(settings, "rag_rebuild_debounce_seconds", 0.0)

    connections: list[Any] = []

    class _FakeListenerConnection:
        def __init__(self, index: int) -> None:
            self.index = index
            self.notifies: list[object] = []
            self.polls = 0
            self.closed = False

        def poll(self) -> None:
            self.polls += 1
            if self.index == 0:
                raise ConnectionError("simulated transient poll failure")
            if self.index == 1 and self.polls == 1:
                self.notifies.append(SimpleNamespace(payload='{"hotel": "City Hotel"}'))

        def close(self) -> None:
            self.closed = True

    cursor = SimpleNamespace(
        execute=lambda _statement: None,
        close=lambda: None,
    )

    def fake_connect(listener_id: str):
        connection = _FakeListenerConnection(len(connections))
        connections.append(connection)
        return connection, cursor

    backoffs: list[float] = []
    select_calls = 0

    def fake_select(read, write, errors, timeout):
        nonlocal select_calls
        select_calls += 1
        if select_calls >= 3:
            data_gen._notification_stop_event.set()
        return ([connections[-1]], [], [])

    applied: list[list[str]] = []

    monkeypatch.setattr(data_gen, "_connect_notification_listener", fake_connect)
    monkeypatch.setattr(data_gen, "_listener_select", fake_select)
    monkeypatch.setattr(
        data_gen,
        "_listener_sleep",
        lambda seconds: backoffs.append(seconds) or True,
    )
    monkeypatch.setattr(data_gen, "apply_notification_batch", applied.append)

    data_gen.listen_to_notifications()

    assert len(connections) == 2  # failed connection replaced by a fresh one
    assert connections[0].closed is True
    # One recovery poll delivers the notification; one final poll runs after
    # the stop event was observed by the next select.
    assert connections[1].polls == 2
    assert backoffs == [data_gen._LISTENER_BACKOFF_BASE_SECONDS]
    assert all(0 < value <= data_gen._LISTENER_BACKOFF_MAX_SECONDS for value in backoffs)
    assert applied == [['{"hotel": "City Hotel"}']]

    state = data_gen.get_notification_listener_state()
    assert state["status"] == "stopped"
    assert state["connected"] is False
    assert state["total_failures"] == 1
    assert state["reconnects"] == 1
    assert state["notifications"] == 1
    assert "simulated transient poll failure" in str(state["last_error"])
    data_gen._notification_stop_event.clear()


def test_listener_backoff_is_bounded() -> None:
    """Repeated failures grow the delay but never exceed the ceiling."""
    delays = [data_gen._listener_backoff_seconds(count) for count in range(1, 40)]
    assert delays[0] == data_gen._LISTENER_BACKOFF_BASE_SECONDS
    assert delays == sorted(delays)
    assert delays[-1] == data_gen._LISTENER_BACKOFF_MAX_SECONDS


def test_incremental_mode_passes_the_whole_batch_to_update_insights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listener triggers one incremental call per flushed batch."""
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(settings, "rag_incremental_updates", True)
    monkeypatch.setattr(
        rag, "update_insights", lambda *args, **kwargs: calls.append((args, kwargs))
    )

    data_gen.apply_notification_batch(["42", '{"hotel": "City Hotel"}'])

    assert calls == [((), {"changed_payloads": ["42", '{"hotel": "City Hotel"}']})]


def test_incremental_disabled_flushes_one_full_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without incremental mode a batch becomes one unfiltered full rebuild."""
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(settings, "rag_incremental_updates", False)
    monkeypatch.setattr(
        rag, "update_insights", lambda *args, **kwargs: calls.append((args, kwargs))
    )

    data_gen.apply_notification_batch(["42", "43"])

    assert calls == [((), {})]  # update_insights() with no arguments


def test_incremental_update_recomputes_only_documents_matching_the_key(
    index_state: _IndexState,
) -> None:
    """A July-only notification leaves the August aggregate untouched."""
    state = index_state
    rag.update_insights()
    old_store = rag.vector_store
    old_count = len(_live_texts())

    # Both periods change in the database, but only July 2017 is announced. A
    # full year + month identity allows the incremental merge and keeps the
    # different-year August period out of the affected set.
    state.holder["df"] = _booking_frame(july_revenue=999.0, august_revenue=888.0)
    rag.update_insights(
        changed_payloads=[json.dumps({"arrival_date_year": 2017, "arrival_date_month": "July"})]
    )

    texts = _live_texts()
    assert len(state.saves) == 2  # one full build, one incremental merge
    assert rag.vector_store is not old_store
    assert rag.is_ready() is True
    assert _revenue(texts, "Jul", 999.0)
    assert not _revenue(texts, "Jul", 300.0)
    assert _revenue(texts, "Aug", 400.0, year=2016)  # kept from previous index
    assert not _revenue(texts, "Aug", 888.0, year=2016)
    assert len(texts) == old_count  # merge replaces documents, never drops them


def test_country_only_key_rebuilds_and_adds_new_country_documents(
    index_state: _IndexState,
) -> None:
    """A partial country key rebuilds fully, so a new country is indexed."""
    state = index_state
    rag.update_insights()
    old_count = len(_live_texts())

    frame = _booking_frame()
    frame = pd.concat([frame, frame.iloc[[0]].assign(country="ESP")], ignore_index=True)
    state.holder["df"] = frame
    rag.update_insights(changed_payloads=[json.dumps({"country": "ESP"})])

    texts = _live_texts()
    assert "Country ESP had 1 bookings." in texts
    assert "Country PRT had 1 bookings." in texts  # unaffected, still present
    assert len(texts) == old_count + 1


def test_partial_keys_trigger_a_full_rebuild(
    index_state: _IndexState,
) -> None:
    """A hotel-only key cannot identify period aggregates, so nothing is kept."""
    state = index_state
    rag.update_insights()
    state.holder["df"] = _booking_frame(city_adr=150.0, resort_adr=250.0)

    rag.update_insights(changed_keys={"hotel": ["City Hotel"]})

    texts = _live_texts()
    assert "Hotel type City Hotel has ADR mean 150.00." in texts
    assert "Hotel type Resort Hotel has ADR mean 250.00." in texts  # full rebuild
    assert len(state.saves) == 2  # initial build plus one full save, no merge


def test_full_period_identity_still_uses_the_incremental_merge_path(
    index_state: _IndexState,
) -> None:
    """A complete year + month + hotel payload merges only matching documents."""
    state = index_state
    rag.update_insights()
    state.holder["df"] = _booking_frame(city_adr=150.0, resort_adr=250.0)

    rag.update_insights(
        changed_payloads=[
            json.dumps(
                {
                    "arrival_date_year": 2017,
                    "arrival_date_month": "July",
                    "hotel": "City Hotel",
                }
            )
        ]
    )

    texts = _live_texts()
    assert "Hotel type City Hotel has ADR mean 150.00." in texts
    assert "Hotel type Resort Hotel has ADR mean 200.00." in texts  # kept stale
    assert len(state.saves) == 2


@pytest.mark.parametrize(
    "payloads",
    [
        None,
        [],
        [""],
        ["42"],  # bare booking id: no insight dimension can be derived
        [json.dumps({"booking_id": 42})],
    ],
)
def test_keyless_payloads_fall_back_to_a_full_rebuild(
    index_state: _IndexState, payloads: list[str] | None
) -> None:
    """Unknown or empty notifications rebuild every aggregate."""
    state = index_state
    rag.update_insights()
    state.holder["df"] = _booking_frame(august_revenue=888.0)

    rag.update_insights(changed_payloads=payloads)

    assert _revenue(_live_texts(), "Aug", 888.0, year=2016)
    assert len(state.saves) == 2


def test_incremental_disabled_in_rag_uses_a_full_rebuild(
    index_state: _IndexState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disabling incremental mode in settings ignores recognized keys."""
    state = index_state
    rag.update_insights()
    monkeypatch.setattr(settings, "rag_incremental_updates", False)
    state.holder["df"] = _booking_frame(august_revenue=888.0)

    rag.update_insights(changed_payloads=[json.dumps({"arrival_date_month": "July"})])

    assert _revenue(_live_texts(), "Aug", 888.0, year=2016)
    assert len(state.saves) == 2


def test_incremental_failure_preserves_previous_index_and_globals(
    index_state: _IndexState,
) -> None:
    """A failed merge propagates and leaves the old index fully in service."""
    state = index_state
    rag.update_insights()
    old_store, old_chain = rag.vector_store, rag.qa_chain
    old_marker = (state.index_dir / "index.faiss").read_text(encoding="utf-8")
    old_texts = list(state.saves[-1]["texts"])

    state.fail_save = True
    state.holder["df"] = _booking_frame(july_revenue=999.0)
    with pytest.raises(RuntimeError, match="simulated disk failure"):
        rag.update_insights(
            changed_payloads=[json.dumps({"arrival_date_year": 2017, "arrival_date_month": "July"})]
        )

    assert rag.vector_store is old_store
    assert rag.qa_chain is old_chain
    assert (state.index_dir / "index.faiss").read_text(encoding="utf-8") == old_marker
    assert state.saves[-1]["texts"] == old_texts
    assert rag.is_ready() is True


def test_changed_payloads_without_an_existing_index_trigger_a_full_rebuild(
    index_state: _IndexState,
) -> None:
    """Even a full period identity rebuilds when no live index exists yet."""
    state = index_state
    assert rag.vector_store is None and rag.qa_chain is None

    rag.update_insights(
        changed_payloads=[json.dumps({"arrival_date_year": 2017, "arrival_date_month": "July"})]
    )

    assert len(state.saves) == 1  # one full rebuild, no merge possible
    assert rag.is_ready() is True
    assert _revenue(_live_texts(), "Jul", 300.0)
