"""Exercise the real Alembic migration chain against a disposable PostgreSQL DB.

``Base.metadata.create_all`` is not a migration test: it bypasses every revision
in ``migrations/versions``. This module runs the actual Alembic CLI, inserts a
row through the resulting schema, then downgrades back to base and asserts the
schema is gone.

It needs ``TEST_DATABASE_URL`` pointing at a disposable database (CI provides
one), and the login must be allowed to create/drop a second disposable database
on the same server so the drill cannot disturb the other integration tests.
Connection details are never included in assertion messages.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL, make_url

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ALEMBIC_INI = _REPO_ROOT / "alembic.ini"
_DB_SUFFIX = "_alembic_drill"
_FAIL_PREFIX = (
    "Alembic {command} failed against the disposable migration database "
    "(output redacted; credentials omitted)"
)


def _configured_url() -> URL:
    raw = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw:
        pytest.skip("TEST_DATABASE_URL is not set; skipping the Alembic up/down drill")
    return make_url(raw)


def _quoted_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _redact(output: str, password: str | None) -> str:
    """Keep subprocess output useful without ever echoing the database password."""
    return output.replace(password, "***") if password else output


def _alembic_env(url: URL) -> dict[str, str]:
    """Point ``backend.config.settings.database_url`` at the disposable DB.

    ``migrations/env.py`` reads discrete DATABASE_* settings (not a raw URL),
    so derive them from the parsed test URL instead of exporting a credential
    in a command-line argument or a file.
    """
    env = os.environ.copy()
    # Backend modules are imported flat (`from data_protection import ...`), so
    # the subprocess needs backend/ on PYTHONPATH just like the pytest process.
    pythonpath = [str(_REPO_ROOT / "backend"), str(_REPO_ROOT)]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    env.update(
        {
            "DATABASE_HOST": url.host or "localhost",
            "DATABASE_PORT": str(url.port or 5432),
            "DATABASE_NAME": url.database or "",
            "DATABASE_USER": url.username or "",
            "DATABASE_PASSWORD": url.password or "",
            "RAG_ENABLED": "false",
        }
    )
    return env


def _run_alembic(command: str, target: str, env: dict[str, str], password: str | None) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(_ALEMBIC_INI), command, target],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert result.returncode == 0, (
        _FAIL_PREFIX.format(command=f"{command} {target}")
        + f"\nstdout: {_redact(result.stdout, password)}"
        + f"\nstderr: {_redact(result.stderr, password)}"
    )


@pytest.mark.integration
def test_alembic_upgrade_insert_and_downgrade() -> None:
    """The committed revisions create a usable schema and reverse cleanly."""
    url = _configured_url()
    assert url.get_backend_name() == "postgresql", "this drill targets PostgreSQL only"
    assert url.database, "TEST_DATABASE_URL must name a disposable database"

    # Keep the drill in its own database so create_all/drop_all fixtures in the
    # other integration tests never see our temporary tables or alembic_version.
    drill_name = f"{url.database}{_DB_SUFFIX}"
    admin = create_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 5},
    )
    # A configured database must fail, never skip, if it is unreachable. Fail
    # outside the except block: a chained driver error would echo the DSN with
    # its password in the test report.
    connection_failed = False
    try:
        with admin.connect():
            pass
    except Exception:
        connection_failed = True
    if connection_failed:
        admin.dispose()
        pytest.fail(
            "TEST_DATABASE_URL is set but the migration drill database is "
            "unreachable or invalid (connection details omitted)"
        )

    try:
        with admin.begin() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {_quoted_identifier(drill_name)}"))
            connection.execute(text(f"CREATE DATABASE {_quoted_identifier(drill_name)}"))

        target = url.set(database=drill_name)
        env = _alembic_env(target)
        _run_alembic("upgrade", "head", env, url.password)

        engine = create_engine(target, connect_args={"connect_timeout": 5})
        try:
            inspector = inspect(engine)
            assert "hotel_bookings" in inspector.get_table_names()
            columns = {column["name"] for column in inspector.get_columns("hotel_bookings")}
            # 0001 creates the table; 0003 adds global-filter columns and 0004
            # adds tenant schema prep. A no-op revision must fail this drill.
            assert {"id", "hotel", "is_canceled"} <= columns
            assert {"market_segment", "dataset_version"} <= columns, "revision 0003 was not applied"
            assert {"tenant_id", "property_id"} <= columns, "revision 0004 was not applied"

            # A row inserted through the migrated schema must satisfy its real
            # CHECK constraints, proving the table was created by Alembic.
            with engine.begin() as connection:
                connection.execute(
                    text("INSERT INTO hotel_bookings (hotel, is_canceled) VALUES ('City Hotel', 0)")
                )
                count = connection.execute(text("SELECT COUNT(*) FROM hotel_bookings")).scalar_one()
            assert count == 1

            _run_alembic("downgrade", "base", env, url.password)

            inspector = inspect(engine)
            assert "hotel_bookings" not in inspector.get_table_names()
            with engine.connect() as connection:
                revision = connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one_or_none()
            assert revision is None, "downgrade base left a revision stamped"
        finally:
            engine.dispose()
    finally:
        # Terminate any lingering session so DROP DATABASE cannot be blocked.
        with admin.begin() as connection:
            connection.execute(
                text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :db"),
                {"db": drill_name},
            )
            connection.execute(text(f"DROP DATABASE IF EXISTS {_quoted_identifier(drill_name)}"))
        admin.dispose()
