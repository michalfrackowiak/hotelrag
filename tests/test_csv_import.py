"""Hermetic tests for the CSV import feature.

No real database or network is used: write helpers are replaced with in-memory
stubs, and uploads are driven through an in-process TestClient mounted with only
the imports router. The shared conftest installs non-secret settings before any
backend module is imported.
"""

import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import imports

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
_GOLDEN_CSV = _FIXTURES / "golden_bookings.csv"
_API = "/api/v1"
_HEADER = (
    "hotel,is_canceled,lead_time,arrival_date_year,arrival_date_month,adr,"
    "stays_in_week_nights,stays_in_weekend_nights,country\n"
)


def _row(
    hotel: str = "City Hotel",
    canceled: int = 0,
    lead: int = 10,
    year: int = 2017,
    month: str = "July",
    adr: float = 100.0,
    week: int = 2,
    weekend: int = 1,
    country: str = "PRT",
) -> str:
    """Build one valid booking CSV line with predictable values."""
    return f"{hotel},{canceled},{lead},{year},{month},{adr},{week},{weekend},{country}\n"


@pytest.fixture(autouse=True)
def reset_import_state() -> Any:
    """Keep the process-local history isolated between tests."""
    imports.import_history.clear()
    yield
    imports.import_history.clear()


@pytest.fixture
def client() -> TestClient:
    """Return a client with only the imports router and inspectable 500s."""
    app = FastAPI()
    app.include_router(imports.router, prefix=_API)
    return TestClient(app, raise_server_exceptions=False)


# --- Column mapping ----------------------------------------------------------


def test_map_columns_aliases_unmapped_and_required() -> None:
    mapping = imports.map_columns(
        [
            "Hotel",
            "Canceled",
            "Lead Days",
            "Year",
            "Month",
            "ADR",
            "Week Nights",
            "Weekend Nights",
            "Country Code",
            "Total Revenue",
            "mystery",
        ]
    )

    assert mapping.mapped == {
        "hotel": "Hotel",
        "is_canceled": "Canceled",
        "lead_time": "Lead Days",
        "arrival_date_year": "Year",
        "arrival_date_month": "Month",
        "adr": "ADR",
        "stays_in_week_nights": "Week Nights",
        "stays_in_weekend_nights": "Weekend Nights",
        "country": "Country Code",
        "revenue": "Total Revenue",
    }
    assert mapping.unmapped == ["mystery"]
    assert mapping.missing_required == []

    partial = imports.map_columns(["hotel", "lead_time"])
    assert partial.missing_required == ["is_canceled"]

    duplicated = imports.map_columns(["hotel", "Hotel", "is_canceled"])
    assert duplicated.unmapped == ["Hotel"]
    assert duplicated.mapped["hotel"] == "hotel"


# --- Validation --------------------------------------------------------------


def test_validate_rows_reports_row_level_errors() -> None:
    text = (
        "hotel,is_canceled,adr,lead_time,stays_in_week_nights\n"
        ",0,100,10,2\n"
        "City Hotel,2,100,10,2\n"
        "City Hotel,0,-5,10,2\n"
        "City Hotel,0,100,-1,2\n"
        "City Hotel,0,100,10,-2\n"
    )

    result = imports.validate_rows(text)

    assert result.rows_read == 5
    assert result.rows_invalid == 5
    assert result.rows_valid == 0
    assert {error.column for error in result.row_errors} == {
        "hotel",
        "is_canceled",
        "adr",
        "lead_time",
        "stays_in_week_nights",
    }
    assert {error.row for error in result.row_errors} == {0, 1, 2, 3, 4}


def test_row_errors_never_echo_input_or_exception_text() -> None:
    secret = "Traceback connection refused password=super-secret"
    text = f"hotel,is_canceled,adr\n{secret},2,-1\n"

    errors = imports.validate_rows(text).row_errors

    assert errors
    assert all(secret not in error.message for error in errors)
    assert all("Traceback" not in error.message for error in errors)


def test_duplicate_detection_skips_later_identical_rows() -> None:
    identical = _row()
    text = _HEADER + identical + identical + _row(hotel="Resort Hotel")

    result = imports.validate_rows(text)

    assert result.rows_read == 3
    assert result.rows_invalid == 0
    assert result.rows_valid == 3
    assert result.rows_duplicate == 1
    assert result.rows_to_insert == 2
    duplicates = [error for error in result.row_errors if error.column == imports.ROW_LEVEL_COLUMN]
    assert len(duplicates) == 1
    assert duplicates[0].row == 1
    assert duplicates[0].message == "Duplicate of row 0"


def test_validate_rows_delegates_revenue_derivation_to_seed() -> None:
    text = (
        "hotel,is_canceled,adr,stays_in_week_nights,stays_in_weekend_nights\n"
        "City Hotel,0,120.50,3,1\n"
    )

    result = imports.validate_rows(text)

    assert result.rows_to_insert == 1
    assert result.insert_records[0]["revenue"] == pytest.approx(482.00)


# --- Dry run -----------------------------------------------------------------


def test_preview_does_no_db_work_and_no_file_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, client: TestClient
) -> None:
    def _explode(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Dry run touched the database")

    monkeypatch.setattr(imports, "_resolve_engine", _explode)
    monkeypatch.setattr(imports, "_insert_records", _explode)
    monkeypatch.setattr(imports, "_delete_ids", _explode)

    validation = imports.validate_rows(_GOLDEN_CSV)
    preview = validation.to_preview()
    assert preview.dry_run is True
    assert preview.rows_read == 12
    assert preview.rows_invalid == 0
    assert preview.rows_to_insert == 12

    with _GOLDEN_CSV.open("rb") as handle:
        response = client.post(
            f"{_API}/imports/preview",
            files={"file": ("golden_bookings.csv", handle, "text/csv")},
        )

    assert response.status_code == 200
    assert response.json()["dry_run"] is True
    assert not list(tmp_path.iterdir())


def test_preview_maps_aliases_and_reports_counts(client: TestClient) -> None:
    text = (
        "Hotel,Canceled,Lead Days,Year,Month,ADR,Week Nights,Weekend Nights,Country\n"
        "City Hotel,0,10,2017,July,100.00,2,1,PRT\n"
    )

    response = client.post(
        f"{_API}/imports/preview",
        files={"file": ("aliases.csv", text.encode("utf-8"), "text/csv")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["mapped_columns"]["is_canceled"] == "Canceled"
    assert body["mapped_columns"]["stays_in_week_nights"] == "Week Nights"
    assert body["missing_required_columns"] == []
    assert body["rows_to_insert"] == 1


# --- Import result and history -----------------------------------------------


def test_import_result_shape_and_history(monkeypatch: pytest.MonkeyPatch) -> None:
    next_id = iter(range(1, 100))

    def _fake_insert(engine: Any, records: list[dict[str, Any]]) -> list[int]:
        return [next(next_id) for _ in records]

    monkeypatch.setattr(imports, "_resolve_engine", lambda engine: object())
    monkeypatch.setattr(imports, "_insert_records", _fake_insert)

    result = imports.execute_import(
        _HEADER + _row(), filename=r"C:\\local\\secret\\bookings.csv", user_id="alice"
    )

    assert set(result.model_dump()) == {
        "import_id",
        "inserted",
        "skipped",
        "duplicates",
        "errors",
    }
    assert result.inserted == 1
    assert result.skipped == 0
    assert result.duplicates == 0
    assert result.errors == []

    entry = imports.import_history.get(result.import_id)
    assert entry is not None
    assert entry.user_id == "alice"
    assert entry.filename == "bookings.csv"
    assert entry.rows_read == 1
    assert entry.rolled_back is False


def test_history_list_is_newest_first(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imports, "_resolve_engine", lambda engine: object())
    monkeypatch.setattr(imports, "_insert_records", lambda engine, records: [1])

    first = imports.execute_import(_HEADER + _row())
    second = imports.execute_import(_HEADER + _row(hotel="Resort Hotel"))

    body = client.get(f"{_API}/imports").json()
    assert [entry["import_id"] for entry in body] == [
        second.import_id,
        first.import_id,
    ]
    single = client.get(f"{_API}/imports/{first.import_id}")
    assert single.status_code == 200
    assert single.json()["user_id"] == imports.ANONYMOUS_USER


# --- Rollback ----------------------------------------------------------------


def test_rollback_is_idempotent_and_only_deletes_recorded_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted_calls: list[list[int]] = []

    def _fake_insert(engine: Any, records: list[dict[str, Any]]) -> list[int]:
        return [11, 12]

    def _fake_delete(engine: Any, ids: list[int]) -> int:
        deleted_calls.append(list(ids))
        return len(ids)

    monkeypatch.setattr(imports, "_resolve_engine", lambda engine: object())
    monkeypatch.setattr(imports, "_insert_records", _fake_insert)
    monkeypatch.setattr(imports, "_delete_ids", _fake_delete)

    result = imports.execute_import(_HEADER + _row() + _row(hotel="Resort Hotel"))

    first = imports.import_history.rollback(result.import_id, user_id="bob")
    assert first.import_id == result.import_id
    assert first.deleted == 2
    assert first.already_rolled_back is False
    assert deleted_calls == [[11, 12]]

    second = imports.import_history.rollback(result.import_id, user_id="bob")
    assert second.deleted == 0
    assert second.already_rolled_back is True
    assert deleted_calls == [[11, 12]]  # no SQL on the second call

    entry = imports.import_history.get(result.import_id)
    assert entry is not None
    assert entry.rolled_back is True
    assert entry.rolled_back_by == "bob"
    assert entry.rolled_back_at is not None


def test_delete_ids_batches_and_uses_bound_parameters() -> None:
    executed: list[Any] = []

    class _Result:
        def __init__(self, count: int) -> None:
            self.rowcount = count

    class _Connection:
        def __enter__(self) -> "_Connection":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, statement: Any, *args: Any) -> _Result:
            executed.append(statement)
            bound = next(iter(statement.compile().params.values()))
            return _Result(len(bound))

    class _Engine:
        def begin(self) -> _Connection:
            return _Connection()

    ids = list(range(imports.MAX_ROLLBACK_BATCH + 3))

    assert imports._delete_ids(_Engine(), ids) == len(ids)
    assert len(executed) == 2
    for statement in executed:
        assert len(statement.compile().params) <= imports.MAX_ROLLBACK_BATCH


def test_delete_ids_counts_actual_rowcount_not_batch_length() -> None:
    """F11: rows already removed by another path must not be counted again."""
    executed: list[Any] = []

    class _Result:
        def __init__(self, count: int) -> None:
            self.rowcount = count

    class _Connection:
        def __enter__(self) -> "_Connection":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, statement: Any, *args: Any) -> _Result:
            executed.append(statement)
            # The batch contains three ids but only one row still exists.
            return _Result(1)

    class _Engine:
        def begin(self) -> _Connection:
            return _Connection()

    assert imports._delete_ids(_Engine(), [10, 11, 12]) == 1
    assert len(executed) == 1


def test_rollback_releases_the_history_lock_across_db_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F11: history reads stay responsive and concurrent rollbacks re-check."""
    monkeypatch.setattr(imports, "_resolve_engine", lambda engine: object())
    monkeypatch.setattr(imports, "_insert_records", lambda engine, records: [11, 12])
    # Main thread joins the barrier too, so both rollbacks are inside I/O
    # before the probe checks that the history lock is free.
    barrier = threading.Barrier(3, timeout=5)
    release = threading.Event()

    def _slow_delete(engine: Any, ids: list[int]) -> int:
        barrier.wait()
        assert release.wait(5), "rollback DB I/O was not released"
        return 2

    monkeypatch.setattr(imports, "_delete_ids", _slow_delete)
    result = imports.execute_import(_HEADER + _row() + _row(hotel="Resort Hotel"))

    outcomes: list[imports.RollbackResult] = []

    def _rollback(user_id: str) -> None:
        outcomes.append(imports.import_history.rollback(result.import_id, user_id=user_id))

    threads = [threading.Thread(target=_rollback, args=(user_id,)) for user_id in ("alice", "bob")]
    for thread in threads:
        thread.start()
    barrier.wait()  # both rollback calls are now inside the fake DB I/O

    # A reader must be able to take the history lock while I/O is in flight.
    probe: list[object] = []

    def _read_history() -> None:
        probe.append(imports.import_history.get(result.import_id))

    reader = threading.Thread(target=_read_history, daemon=True)
    reader.start()
    reader.join(timeout=2)
    assert not reader.is_alive(), "the history lock was held across database I/O"
    assert probe and getattr(probe[0], "rolled_back", None) is False

    release.set()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    confirmed = [item for item in outcomes if not item.already_rolled_back]
    skipped = [item for item in outcomes if item.already_rolled_back]
    assert len(confirmed) == 1
    assert len(skipped) == 1
    assert confirmed[0].deleted == 2
    assert skipped[0].deleted == 0


def test_unknown_import_ids_return_404(client: TestClient) -> None:
    missing = client.get(f"{_API}/imports/does-not-exist")
    assert missing.status_code == 404
    assert missing.json()["detail"] == imports.MSG_NOT_FOUND

    rollback = client.post(f"{_API}/imports/does-not-exist/rollback")
    assert rollback.status_code == 404
    assert rollback.json()["detail"] == imports.MSG_NOT_FOUND


# --- Upload guards and safe errors -------------------------------------------


def test_file_size_guard(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(imports, "MAX_UPLOAD_BYTES", 32)

    response = client.post(
        f"{_API}/imports/preview",
        files={"file": ("big.csv", b"x" * 100, "text/csv")},
    )

    assert response.status_code == 413
    assert response.json()["detail"] == imports.MSG_TOO_LARGE


@pytest.mark.parametrize(
    ("filename", "content", "detail"),
    [
        ("note.txt", b"anything", imports.MSG_NOT_CSV),
        ("empty.csv", b"", imports.MSG_EMPTY_FILE),
        ("bad.csv", b"\xff\xfe", imports.MSG_NOT_UTF8),
        ("alien.csv", b"foo,bar\n1,2\n", imports.MSG_NO_COLUMNS),
    ],
)
def test_invalid_files_return_fixed_safe_messages(
    client: TestClient, filename: str, content: bytes, detail: str
) -> None:
    response = client.post(
        f"{_API}/imports/preview",
        files={"file": (filename, content, "text/csv")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == detail
    assert "Traceback" not in response.text


def test_missing_required_columns_returns_safe_400(client: TestClient) -> None:
    text = (_HEADER + _row()).replace(",is_canceled", ",cancelled_flag")

    response = client.post(
        f"{_API}/imports",
        files={"file": ("missing.csv", text.encode("utf-8"), "text/csv")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == ("CSV is missing required columns: is_canceled")


def test_unexpected_failure_does_not_leak_exception_text(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "SUPER_SECRET_CONNECTION_STRING_12345"

    def _explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(secret)

    monkeypatch.setattr(imports, "validate_rows", _explode)

    response = client.post(
        f"{_API}/imports",
        files={"file": ("bookings.csv", _HEADER.encode("utf-8"), "text/csv")},
    )

    assert response.status_code == 500
    assert response.json()["detail"] == imports.MSG_IMPORT_FAILED
    assert secret not in response.text
    assert "Traceback" not in response.text
