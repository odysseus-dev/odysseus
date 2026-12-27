"""The scheduler migration fails closed on a dialect it cannot migrate."""
import logging

import pytest
from sqlalchemy import create_engine, inspect

import core.database as database


@pytest.fixture
def unsupported_engine(tmp_path, monkeypatch):
    # SQLite underneath, reported as a dialect with no nullable migration path,
    # so the generic (non-SQLite, non-PostgreSQL) branch runs for real.
    engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE TABLE scheduled_tasks (
                id VARCHAR PRIMARY KEY, prompt TEXT NOT NULL, schedule VARCHAR NOT NULL,
                scheduled_time VARCHAR NOT NULL
            )
        """)
    monkeypatch.setattr(engine.dialect, "name", "unsupported")
    monkeypatch.setattr(database, "engine", engine)
    yield engine
    engine.dispose()


def test_legacy_required_columns_on_an_unsupported_dialect_stop_startup(unsupported_engine, caplog):
    with caplog.at_level(logging.WARNING, logger=database.__name__):
        with pytest.raises(RuntimeError, match="unsupported for database dialect unsupported"):
            database._migrate_add_task_automation_columns()
    assert "task automation migration" in caplog.text
    columns = {column["name"]: column for column in inspect(unsupported_engine).get_columns("scheduled_tasks")}
    assert not columns["prompt"]["nullable"]


def test_a_failure_on_an_unsupported_dialect_is_not_swallowed(unsupported_engine, monkeypatch):
    def refuse(_conn):
        raise RuntimeError("index creation refused")

    with unsupported_engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE scheduled_tasks")
        conn.exec_driver_sql("CREATE TABLE scheduled_tasks (id VARCHAR PRIMARY KEY, prompt TEXT, schedule VARCHAR)")
    monkeypatch.setattr(database, "_ensure_scheduler_indexes", refuse)
    with pytest.raises(RuntimeError, match="index creation refused"):
        database._migrate_add_task_automation_columns()
