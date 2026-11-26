"""Hermetic tests for the background-job foundation.

No database, broker, network service or environment variable is used. Time is
supplied by an injected clock so backoff windows are deterministic.
"""

import json
import threading

import pytest

import jobs


class FakeClock:
    """Deterministic epoch clock."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _raise_secret(payload: dict) -> dict:
    """Handler that fails with sensitive text which must never be stored."""
    raise RuntimeError("API_KEY=supersecret-token")


# --- Idempotency --------------------------------------------------------------


def test_enqueue_deduplicates_only_non_terminal_jobs() -> None:
    clock = FakeClock()
    queue = jobs.JobQueue(clock=clock)

    first = queue.enqueue(jobs.JobKind.IMPORT, {"file": "a.csv"}, "import-a")
    duplicate = queue.enqueue("import", {"file": "b.csv"}, "import-a")

    assert duplicate.id == first.id
    assert len(queue.list()) == 1
    # The first payload wins; a duplicate does not overwrite live work.
    assert queue.get(first.id).payload == {"file": "a.csv"}

    claimed_first = queue.claim(now=clock.now)[0]
    assert claimed_first.id == first.id
    queue.succeed(first.id, {"inserted": 1})
    after_success = queue.enqueue("import", {}, "import-a")
    assert after_success.id != first.id

    dead_queue = jobs.JobQueue(clock=clock)
    dead = dead_queue.enqueue("index", {}, "index-key", max_attempts=1)
    claimed = dead_queue.claim(now=clock.now)[0]
    dead_queue.fail(claimed.id, jobs.ERROR_HANDLER_FAILED, now=clock.now)
    assert dead_queue.get(dead.id).status is jobs.JobStatus.DEAD_LETTER

    after_dead_letter = dead_queue.enqueue("index", {}, "index-key")
    assert after_dead_letter.id != dead.id


# --- Claim and completion -----------------------------------------------------


def test_claim_and_succeed_respect_due_time_and_bound_results() -> None:
    clock = FakeClock()
    queue = jobs.JobQueue(clock=clock)

    future = queue.enqueue(
        "report", {"format": "html"}, "report-future", run_after=clock.now + 10
    )
    due = queue.enqueue("report", {"format": "csv"}, "report-due")

    claimed = queue.claim(now=clock.now)
    assert len(claimed) == 1
    assert claimed[0].id == due.id
    assert claimed[0].status is jobs.JobStatus.RUNNING
    assert claimed[0].attempts == 1

    later = queue.claim(now=clock.now + 10)
    assert len(later) == 1
    assert later[0].id == future.id

    done = queue.succeed(
        future.id,
        {"rows": 4, "blob": "x" * 400, "bad_key": {1: "not JSON-safe"}},
    )
    assert done.status is jobs.JobStatus.SUCCEEDED
    assert done.result["rows"] == 4
    assert len(done.result["blob"]) == jobs.MAX_RESULT_STRING_LENGTH
    assert queue.claim(now=clock.now + 100) == []


# --- Retry, backoff and dead letters -----------------------------------------


def test_fail_applies_exponential_backoff_then_dead_letters() -> None:
    clock = FakeClock()
    queue = jobs.JobQueue(clock=clock, max_backoff_seconds=60.0)
    job = queue.enqueue("notification", {}, "notify", max_attempts=3)

    first = queue.claim(now=clock.now)[0]
    assert first.attempts == 1
    failed = queue.fail(first.id, ConnectionError("connection refused"), now=clock.now)
    assert failed.status is jobs.JobStatus.FAILED
    assert failed.error == jobs.ERROR_UNAVAILABLE
    assert failed.run_after == clock.now + 2

    assert queue.claim(now=clock.now + 1) == []
    second = queue.claim(now=clock.now + 2)[0]
    assert second.attempts == 2
    second_failure = queue.fail(second.id, TimeoutError("timed out"), now=clock.now + 2)
    assert second_failure.error == jobs.ERROR_TIMEOUT
    assert second_failure.run_after == clock.now + 2 + 4

    third = queue.claim(now=clock.now + 6)[0]
    dead = queue.fail(third.id, "boom", now=clock.now + 6)
    assert dead.status is jobs.JobStatus.DEAD_LETTER
    assert dead.error == jobs.ERROR_HANDLER_FAILED
    assert queue.claim(now=clock.now + 1000) == []
    assert job.id == dead.id


def test_retry_dead_letter_is_an_explicit_admin_action() -> None:
    clock = FakeClock()
    queue = jobs.JobQueue(clock=clock)
    job = queue.enqueue("import", {}, "retry-key", max_attempts=1)
    claimed = queue.claim(now=clock.now)[0]
    queue.fail(claimed.id, jobs.ERROR_INVALID_PAYLOAD, now=clock.now)

    assert queue.retry_dead_letter("unknown-id") is None
    retried = queue.retry_dead_letter(job.id, now=clock.now)
    assert retried is not None
    assert retried.status is jobs.JobStatus.QUEUED
    assert retried.attempts == 0
    assert retried.error == ""
    assert queue.retry_dead_letter(job.id) is None  # no longer dead

    replayed = queue.claim(now=clock.now)
    assert len(replayed) == 1
    assert replayed[0].id == job.id


# --- Bounds -------------------------------------------------------------------


def test_bounded_queue_evicts_oldest_terminal_jobs() -> None:
    clock = FakeClock()
    queue = jobs.JobQueue(max_size=3, clock=clock)
    first = queue.enqueue("import", {}, "a")
    second = queue.enqueue("import", {}, "b")
    third = queue.enqueue("import", {}, "c")
    claimed = queue.claim(now=clock.now, limit=3)
    assert {job.id for job in claimed} == {first.id, second.id, third.id}
    queue.succeed(third.id, {})
    queue.succeed(first.id, {})

    fourth = queue.enqueue("import", {}, "d")
    remaining = {job.id for job in queue.list()}
    assert remaining == {second.id, third.id, fourth.id}
    assert first.id not in remaining

    full = jobs.JobQueue(max_size=1, clock=clock)
    full.enqueue("index", {}, "x")
    with pytest.raises(jobs.JobQueueFullError):
        full.enqueue("index", {}, "y")


# --- Runner -------------------------------------------------------------------


def test_runner_processes_a_job_and_stops_cleanly() -> None:
    clock = FakeClock()
    queue = jobs.JobQueue(clock=clock)
    queue.enqueue("report", {"n": 3}, "report-runner")

    handled = threading.Event()
    seen: list[dict] = []

    def handler(payload: dict) -> dict:
        seen.append(payload)
        handled.set()
        return {"rows": payload["n"]}

    runner = jobs.JobRunner(queue, poll_interval=0.01, join_timeout=1.0, clock=clock)
    runner.register("report", handler)
    runner.start()
    assert runner.is_running
    assert handled.wait(2.0)
    runner.stop()

    assert not runner.is_running
    assert seen == [{"n": 3}]
    stored = queue.list()[0]
    assert stored.status is jobs.JobStatus.SUCCEEDED
    assert stored.result == {"rows": 3}


def test_runner_dead_letters_unregistered_kind() -> None:
    clock = FakeClock()
    queue = jobs.JobQueue(clock=clock)
    queue.enqueue("notification", {}, "unhandled", max_attempts=1)
    runner = jobs.JobRunner(queue, clock=clock)

    assert runner.run_once(now=clock.now) == 1
    stored = queue.list()[0]
    assert stored.status is jobs.JobStatus.DEAD_LETTER
    assert stored.error == jobs.ERROR_NO_HANDLER


# --- Persistence and safety ---------------------------------------------------


def test_persistence_round_trip_and_corrupt_file_recovery(tmp_path) -> None:
    path = tmp_path / "jobs.json"
    clock = FakeClock()
    queue = jobs.JobQueue(persistence_path=path, clock=clock)
    job = queue.enqueue("import", {"file": "x.csv"}, "persist-key")
    claimed = queue.claim(now=clock.now)[0]
    queue.succeed(claimed.id, {"inserted": 7})

    assert path.is_file()
    assert sorted(item.name for item in tmp_path.iterdir()) == ["jobs.json"]

    reloaded = jobs.JobQueue(persistence_path=path, clock=clock)
    restored = reloaded.get(job.id)
    assert restored is not None
    assert restored.status is jobs.JobStatus.SUCCEEDED
    assert restored.payload == {"file": "x.csv"}
    assert restored.result == {"inserted": 7}

    path.write_text("not json", encoding="utf-8")
    recovered = jobs.JobQueue(persistence_path=path, clock=clock)
    assert recovered.list() == []
    recovered.enqueue("index", {}, "after-corruption")
    assert len(recovered.list()) == 1


def test_errors_are_sanitized_and_never_leak_secrets(tmp_path) -> None:
    path = tmp_path / "jobs.json"
    clock = FakeClock()
    queue = jobs.JobQueue(persistence_path=path, clock=clock)
    job = queue.enqueue("import", {}, "secret-job")
    claimed = queue.claim(now=clock.now)[0]

    queue.fail(claimed.id, "DATABASE_PASSWORD=hunter2", now=clock.now)
    stored = queue.get(job.id)
    assert stored.error in jobs.SAFE_ERRORS
    assert stored.error == jobs.ERROR_HANDLER_FAILED
    assert "hunter2" not in path.read_text(encoding="utf-8")

    runner_queue = jobs.JobQueue(clock=clock)
    runner_queue.enqueue("report", {}, "secret-report")
    runner = jobs.JobRunner(runner_queue, clock=clock)
    runner.register("report", _raise_secret)
    runner.run_once(now=clock.now)

    failed = runner_queue.list()[0]
    assert failed.error == jobs.ERROR_HANDLER_FAILED
    serialized = json.dumps([item.to_dict() for item in runner_queue.list()])
    assert "supersecret-token" not in serialized

    assert jobs.sanitize_error(TimeoutError("secret")) == jobs.ERROR_TIMEOUT
    assert jobs.sanitize_error(ValueError("secret")) == jobs.ERROR_INVALID_PAYLOAD
    assert jobs.sanitize_error("not an allowlisted category") == jobs.ERROR_HANDLER_FAILED
