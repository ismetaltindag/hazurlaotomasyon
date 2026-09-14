"""Verify migration on an isolated database with existing supplier data."""
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.config import settings


def test_supplier_debt_migration_roundtrip(tmp_path, monkeypatch):
    database = tmp_path / "migration.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{database}")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.attributes["configure_logger"] = False
    command.upgrade(config, "d6529a704e18")
    engine = create_engine(f"sqlite:///{database}")
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO suppliers (id, name, normalized_name, transaction_count) VALUES (999, 'Existing', 'existing', 0)"))
    command.upgrade(config, "head")
    assert "supplier_debts" in inspect(engine).get_table_names()
    columns = {c["name"] for c in inspect(engine).get_columns("supplier_debts")}
    assert {"supplier_id", "amount", "incurred_on", "note", "entered_by_id"} <= columns
    command.downgrade(config, "d6529a704e18")
    assert "supplier_debts" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM suppliers WHERE id=999")).scalar() == "Existing"
    command.upgrade(config, "head")
    assert "supplier_debts" in inspect(engine).get_table_names()
    engine.dispose()
