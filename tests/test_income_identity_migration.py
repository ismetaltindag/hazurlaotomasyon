"""The Z identity migration preserves legacy income data."""
import importlib.util
from pathlib import Path
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.exc import IntegrityError


def test_identity_migration_roundtrip_and_unique_constraint(tmp_path):
    path = Path(__file__).parents[1] / "migrations/versions/20260916_f17b42d8a901_z_report_identity.py"
    spec = importlib.util.spec_from_file_location("identity_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(f"sqlite:///{tmp_path/'migration.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE daily_incomes (id INTEGER PRIMARY KEY, gross_total NUMERIC, z_number VARCHAR(32))"))
        conn.execute(text("INSERT INTO daily_incomes VALUES (1, 123.45, '0042')"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        row = conn.execute(text("SELECT gross_total, z_number, register_id, approved_identity FROM daily_incomes")).one()
        assert tuple(row) == (123.45, "0042", None, None)
        conn.execute(text("INSERT INTO daily_incomes (id, gross_total, approved_identity) VALUES (2, 200, 'claim')"))
        with pytest.raises(IntegrityError):
            with conn.begin_nested():
                conn.execute(text("INSERT INTO daily_incomes (id, approved_identity) VALUES (3, 'claim')"))
        # Legacy unknown identities can coexist until corrected by a manager.
        conn.execute(text("INSERT INTO daily_incomes (id) VALUES (4)"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        assert {c["name"] for c in inspect(conn).get_columns("daily_incomes")} == {"id", "gross_total", "z_number"}
        assert conn.execute(text("SELECT gross_total FROM daily_incomes WHERE id=1")).scalar_one() == 123.45
    engine.dispose()
