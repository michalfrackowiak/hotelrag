"""Database-free checks for the SQL aggregates, pagination and index work.

Statements are only compiled here: no PostgreSQL connection, Alembic run or
custom marker is needed. The migration is loaded with a stubbed ``alembic.op``
so upgrade/downgrade can be inspected without installing or running Alembic.
"""

import ast
import importlib.util
import sys
import types
from pathlib import Path

import models
import pandas as pd
import pytest
import sqlalchemy as sa

import metrics
import repository
import schemas

_ROOT = Path(__file__).resolve().parent.parent
_MIGRATION_PATH = _ROOT / "migrations" / "versions" / "0002_performance_indexes.py"
_MIGRATION_0004_PATH = _ROOT / "migrations" / "versions" / "0004_tenant_scope.py"
_MODELS_PATH = _ROOT / "backend" / "models.py"

# Stable names pinned by both the migration and the model; a rename must be a
# deliberate update here too.
_NEW_INDEXES = (
    "ix_hotel_bookings_hotel_year_month",
    "ix_hotel_bookings_country_year",
    "ix_hotel_bookings_canceled_year",
)

_ALL_FILTERS = schemas.AnalyticsFilters(
    hotel="City Hotel",
    country="GBR",
    arrival_date_year=2015,
    is_canceled=1,
    month_from=2,
    month_to=8,
)


def _bind_present(sql: str, name: str) -> bool:
    """Accept either the generic ``:name`` or pyformat ``%(name)s`` rendering."""
    return f":{name}" in sql or f"%({name})s" in sql


@pytest.mark.parametrize(
    ("builder", "metric_function"),
    [
        (repository.build_revenue_by_period_select, metrics.revenue_by_period),
        (
            repository.build_cancellation_rate_by_period_select,
            metrics.cancellation_rate_by_period,
        ),
        (repository.build_country_aggregate_select, metrics.bookings_by_country),
        (repository.build_lead_time_by_period_select, metrics.lead_time_by_period),
        (repository.build_adr_by_hotel_select, metrics.adr_by_hotel),
        (repository.build_stay_by_hotel_select, metrics.stay_by_hotel),
        (repository.build_monthly_bookings_select, metrics.monthly_bookings),
    ],
)
def test_sql_aggregates_match_metric_columns_and_bind_filters(
    builder, metric_function, golden_df: pd.DataFrame
) -> None:
    """Every SQL aggregate groups, sorts, binds values and mirrors its twin."""
    statement = builder(_ALL_FILTERS)
    sql = str(statement)
    literal = str(statement.compile(compile_kwargs={"literal_binds": True}))

    assert "GROUP BY" in literal.upper()
    assert "ORDER BY" in literal.upper()
    assert list(statement.selected_columns.keys()) == list(metric_function(golden_df).columns)

    compiled = statement.compile()
    for name, value in (
        ("p_hotel", "City Hotel"),
        ("p_country", "GBR"),
        ("p_arrival_date_year", 2015),
        ("p_is_canceled", 1),
        ("p_month_from", 2),
        ("p_month_to", 8),
    ):
        assert compiled.params[name] == value
        assert _bind_present(sql, name)
    # Filter values appear only as bind parameters, never in the SQL text.
    assert "City Hotel" not in sql
    assert "GBR" not in sql


@pytest.mark.parametrize(
    "builder",
    [
        repository.build_revenue_by_period_select,
        repository.build_cancellation_rate_by_period_select,
        repository.build_lead_time_by_period_select,
    ],
)
def test_period_aggregates_order_by_year_then_month_number(builder) -> None:
    """Period builders sort by calendar order, not month-name alphabetically."""
    literal = str(builder().compile(compile_kwargs={"literal_binds": True})).upper()
    assert "ARRIVAL_DATE_YEAR" in literal
    assert "ARRIVAL_DATE_MONTH" in literal
    assert "CASE" in literal  # month name -> 1..12, with the January fallback


def test_country_aggregate_limits_and_adr_uses_sql_statistics() -> None:
    """Top-N stays bounded; ADR quartiles/std are computed in PostgreSQL."""
    country_sql = str(
        repository.build_country_aggregate_select(top_n=5).compile(
            compile_kwargs={"literal_binds": True}
        )
    ).upper()
    assert "LIMIT 5" in country_sql

    adr_sql = str(
        repository.build_adr_by_hotel_select().compile(compile_kwargs={"literal_binds": True})
    ).upper()
    for fragment in ("STDDEV_SAMP", "PERCENTILE_CONT", "WITHIN GROUP"):
        assert fragment in adr_sql


def test_sample_select_applies_both_limit_and_offset() -> None:
    """A page is bounded and deterministic, with a filtered bind parameter."""
    statement = repository.build_sample_select(
        schemas.AnalyticsFilters(country="PRT"), limit=25, offset=50
    )
    literal = str(statement.compile(compile_kwargs={"literal_binds": True})).upper()
    assert "LIMIT 25" in literal
    assert "OFFSET 50" in literal
    assert "ORDER BY" in literal
    assert _bind_present(str(statement), "p_country")

    default_literal = str(
        repository.build_sample_select().compile(compile_kwargs={"literal_binds": True})
    ).upper()
    assert "LIMIT 100" in default_literal
    assert "OFFSET 0" in default_literal


@pytest.mark.parametrize(
    ("limit", "offset"),
    [
        (0, 0),
        (-1, 0),
        (repository._MAX_SAMPLE_LIMIT + 1, 0),
        (10, -1),
        (10, repository._MAX_SAMPLE_OFFSET + 1),
        (True, 0),
        (10, False),
        (1.5, 0),
        (10, 1.5),
    ],
)
def test_pagination_rejects_out_of_bounds_or_non_integer_values(
    limit: object, offset: object
) -> None:
    """Invalid page arguments fail before any SQL is emitted."""
    with pytest.raises(ValueError):
        repository.build_sample_select(limit=limit, offset=offset)  # type: ignore[arg-type]


def test_fetch_sample_rows_passes_the_validated_page_to_read_sql(
    monkeypatch: pytest.MonkeyPatch, golden_df: pd.DataFrame
) -> None:
    """The public fetch helper forwards limit/offset through the builder."""
    captured: dict[str, object] = {}

    def fake_read_sql(statement, con):
        """Capture the compiled statement; ``con`` is intentionally unused."""
        captured["statement"] = statement
        return golden_df.copy()

    monkeypatch.setattr(repository.pd, "read_sql", fake_read_sql)
    result = repository.fetch_sample_rows(limit=3, offset=7)
    assert len(result) == len(golden_df)

    statement = captured["statement"]
    literal = str(
        statement.compile(compile_kwargs={"literal_binds": True})  # type: ignore[union-attr]
    ).upper()
    assert "LIMIT 3" in literal
    assert "OFFSET 7" in literal

    with pytest.raises(ValueError):
        repository.fetch_sample_rows(limit=0)


def test_count_select_shares_filters_and_count_executes_a_scalar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COUNT(*) carries the same binds and returns an int total for clients."""
    statement = repository.build_count_select(_ALL_FILTERS)
    sql = str(statement)
    literal = str(statement.compile(compile_kwargs={"literal_binds": True})).upper()
    assert "COUNT(" in literal
    assert "WHERE" in literal
    assert _bind_present(sql, "p_hotel")
    assert "City Hotel" not in sql

    captured: dict[str, object] = {}

    class _Result:
        def scalar_one(self) -> int:
            return 42

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def execute(self, executed_statement):
            captured["statement"] = executed_statement
            return _Result()

    monkeypatch.setattr(repository.engine, "connect", lambda: _Connection())
    assert repository.count_filtered_rows(_ALL_FILTERS) == 42
    assert "COUNT(" in str(captured["statement"]).upper()


class _RecordingOp:
    """Minimal ``alembic.op`` stand-in recording index DDL during migration calls."""

    def __init__(self) -> None:
        self.created: list[tuple[str, str, tuple[str, ...]]] = []
        self.dropped: list[tuple[str, str]] = []
        self.added: list[tuple[str, str]] = []
        self.removed: list[str] = []

    def create_index(
        self, name: str, table_name: str, columns: list[str], unique: bool = False
    ) -> None:
        self.created.append((name, table_name, tuple(columns)))

    def drop_index(self, name: str, table_name: str | None = None) -> None:
        self.dropped.append((name, table_name or ""))

    def add_column(self, table_name: str, column: sa.Column) -> None:
        self.added.append((table_name, column.name))

    def drop_column(self, table_name: str, name: str) -> None:
        self.removed.append(name)


def _load_migration(monkeypatch: pytest.MonkeyPatch, path: Path = _MIGRATION_PATH):
    """Import a migration with a stub alembic module, never a real DB."""
    fake_alembic = types.ModuleType("alembic")
    fake_alembic.op = _RecordingOp()
    monkeypatch.setitem(sys.modules, "alembic", fake_alembic)

    spec = importlib.util.spec_from_file_location("migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, fake_alembic.op


def test_migration_0002_upgrade_and_downgrade_are_inverses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0002 follows 0001 and adds/removes only the three documented indexes."""
    module, op = _load_migration(monkeypatch)
    assert module.revision == "0002"
    assert module.down_revision == "0001"

    module.upgrade()
    created_names = [name for name, _table, _columns in op.created]
    assert created_names == list(_NEW_INDEXES)
    assert len(set(created_names)) == len(_NEW_INDEXES)
    for _name, table, columns in op.created:
        assert table == "hotel_bookings"
        assert columns and all(isinstance(column, str) for column in columns)

    module.downgrade()
    assert [name for name, _table in op.dropped] == list(reversed(created_names))
    assert all(table == "hotel_bookings" for _name, table in op.dropped)


def test_models_declare_the_migration_index_names() -> None:
    """Model and migration stay in sync without importing SQLAlchemy."""
    tree = ast.parse(_MODELS_PATH.read_text(encoding="utf-8"))
    declared = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Index"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }
    assert set(_NEW_INDEXES) <= declared
    assert len(_NEW_INDEXES) == len(set(_NEW_INDEXES))


def test_bounded_booking_read_always_applies_a_validated_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F8: row-level reads get LIMIT/OFFSET; aggregate reads keep their shape."""
    statement = repository.build_booking_select(_ALL_FILTERS, limit=7, offset=3)
    literal = str(statement.compile(compile_kwargs={"literal_binds": True})).upper()
    assert "LIMIT 7" in literal
    assert "OFFSET 3" in literal
    assert "ORDER BY" in literal
    assert list(statement.selected_columns.keys()) == list(repository.ANALYTICAL_COLUMNS)
    assert _bind_present(str(statement), "p_hotel")

    # Existing aggregate/index source reads remain unbounded by default.
    aggregate_literal = str(
        repository.build_booking_select().compile(compile_kwargs={"literal_binds": True})
    ).upper()
    assert "LIMIT" not in aggregate_literal

    captured: dict[str, object] = {}

    def fake_read_sql(built, con):
        """Capture the statement produced by the bounded public helper."""
        captured["statement"] = built
        return pd.DataFrame({"hotel": ["City Hotel"]})

    monkeypatch.setattr(repository.pd, "read_sql", fake_read_sql)
    result = repository.fetch_filtered_bookings_page(limit=10, offset=5)
    assert len(result) == 1

    page_literal = str(
        captured["statement"].compile(  # type: ignore[union-attr]
            compile_kwargs={"literal_binds": True}
        )
    ).upper()
    assert "LIMIT 10" in page_literal
    assert "OFFSET 5" in page_literal
    with pytest.raises(ValueError):
        repository.fetch_filtered_bookings_page(limit=0)


def test_model_matches_migration_0004_tenant_scope_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F22: Base.metadata declares the provisional 0004 columns and index."""
    migration, op = _load_migration(monkeypatch, _MIGRATION_0004_PATH)
    assert migration.revision == "0004"
    assert migration.down_revision == "0003"

    table = models.HotelBooking.__table__
    for name, server_default in migration.SCOPE_COLUMNS:
        column = table.c[name]
        assert isinstance(column.type, sa.String)
        assert column.nullable is True
        assert column.server_default is not None
        assert column.server_default.arg == server_default

    index = next(item for item in table.indexes if item.name == migration.INDEX_NAME)
    assert [column.name for column in index.columns] == list(migration.INDEX_COLUMNS)
    assert index.unique is False

    migration.upgrade()
    assert op.added == [("hotel_bookings", name) for name, _ in migration.SCOPE_COLUMNS]
    assert op.created == [(migration.INDEX_NAME, "hotel_bookings", tuple(migration.INDEX_COLUMNS))]
    migration.downgrade()
    assert op.dropped == [(migration.INDEX_NAME, "hotel_bookings")]
    assert op.removed == [name for name, _ in reversed(migration.SCOPE_COLUMNS)]
