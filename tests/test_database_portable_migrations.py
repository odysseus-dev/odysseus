"""Portable upgrade contracts for the S1 PostgreSQL migration corrections."""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

import core.database as database


MIGRATIONS = (
    database._migrate_backfill_document_owner_from_session,
    database._migrate_add_tidy_verdict,
    database._migrate_add_doc_source_email_cols,
    database._migrate_add_calendar_source_email_cols,
    database._migrate_add_email_oauth_columns,
    database._migrate_add_oauth_config,
    database._migrate_add_task_automation_columns,
    database._migrate_add_mcp_tool_columns,
    database._migrate_add_mcp_oauth_tokens_column,
    database._migrate_add_task_v2_columns,
    database._migrate_add_notifications_enabled,
    database._migrate_add_crew_member_id,
    database._migrate_add_assistant_columns,
    database._migrate_backfill_task_folders,
)


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
def test_postgresql_url_preserves_connection_details_and_explicit_driver(driver):
    endpoint = "alice:p%40ss%2Fword@sqlite-db:5432/legacy?sslmode=require"
    expected_driver = "postgresql+psycopg2" if driver == "postgresql" else driver
    assert database._normalize_database_url(f"{driver}://{endpoint}") == (
        f"{expected_driver}://{endpoint}"
    )


def _create_representative_legacy_schema(engine):
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE sessions (
                id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, owner VARCHAR,
                folder VARCHAR
            )
        """))
        conn.execute(text("""
            CREATE TABLE documents (
                id VARCHAR PRIMARY KEY, session_id VARCHAR, owner VARCHAR
            )
        """))
        conn.execute(text("""
            CREATE TABLE calendar_events (uid VARCHAR PRIMARY KEY)
        """))
        conn.execute(text("""
            CREATE TABLE email_accounts (id VARCHAR PRIMARY KEY, name VARCHAR)
        """))
        conn.execute(text("""
            CREATE TABLE mcp_servers (id VARCHAR PRIMARY KEY, name VARCHAR)
        """))
        conn.execute(text("""
            CREATE TABLE crew_members (id VARCHAR PRIMARY KEY, name VARCHAR)
        """))
        conn.execute(text("""
            CREATE TABLE scheduled_tasks (
                id VARCHAR PRIMARY KEY,
                owner VARCHAR,
                name VARCHAR NOT NULL,
                prompt TEXT NOT NULL,
                schedule VARCHAR NOT NULL,
                scheduled_time VARCHAR NOT NULL,
                scheduled_day INTEGER,
                scheduled_date DATETIME,
                next_run DATETIME,
                last_run DATETIME,
                status VARCHAR,
                output_target VARCHAR,
                session_id VARCHAR,
                model VARCHAR,
                endpoint_url VARCHAR,
                run_count INTEGER,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        now = datetime(2026, 1, 1)
        conn.execute(
            text("INSERT INTO sessions (id, name, owner, folder) VALUES "
                 "('s1', '[Task] Legacy', 'alice', NULL), "
                 "('s2', 'Ordinary chat', 'bob', '')")
        )
        conn.execute(text(
            "INSERT INTO documents (id, session_id, owner) VALUES "
            "('d1', 's1', NULL), ('d2', NULL, NULL)"
        ))
        conn.execute(text("INSERT INTO calendar_events (uid) VALUES ('event-1')"))
        conn.execute(text("INSERT INTO email_accounts (id, name) VALUES ('mail-1', 'Legacy')"))
        conn.execute(text("INSERT INTO mcp_servers (id, name) VALUES ('mcp-1', 'Legacy')"))
        conn.execute(text("INSERT INTO crew_members (id, name) VALUES ('crew-1', 'Legacy')"))
        conn.execute(text("""
            INSERT INTO scheduled_tasks (
                id, owner, name, prompt, schedule, scheduled_time, status,
                created_at, updated_at
            ) VALUES (
                'task-1', 'alice', 'Legacy task', 'Do work', 'daily', '12:00',
                'active', :now, :now
            )
        """), {"now": now})


def _run_all_migrations():
    for migration in MIGRATIONS:
        migration()


def test_legacy_schema_upgrade_is_complete_idempotent_and_preserves_data(
    tmp_path, monkeypatch
):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    _create_representative_legacy_schema(engine)
    monkeypatch.setattr(database, "engine", engine)

    _run_all_migrations()
    _run_all_migrations()

    schema = inspect(engine)
    document_columns = {column["name"] for column in schema.get_columns("documents")}
    assert {
        "tidy_verdict", "source_email_uid", "source_email_folder",
        "source_email_account_id", "source_email_message_id",
    }.issubset(document_columns)
    calendar_columns = {column["name"] for column in schema.get_columns("calendar_events")}
    assert {
        "source_email_uid", "source_email_folder", "source_email_account_id",
        "source_email_message_id",
    }.issubset(calendar_columns)
    task_columns = {column["name"]: column for column in schema.get_columns("scheduled_tasks")}
    assert {
        "task_type", "action", "trigger_type", "trigger_event", "trigger_count",
        "trigger_counter", "cron_expression", "then_task_id", "webhook_token",
        "notifications_enabled", "crew_member_id",
    }.issubset(task_columns)
    assert task_columns["prompt"]["nullable"] is True
    assert task_columns["schedule"]["nullable"] is True
    assert task_columns["scheduled_time"]["nullable"] is True

    indexes = {index["name"]: index for index in schema.get_indexes("scheduled_tasks")}
    assert indexes["ix_scheduled_tasks_webhook"]["unique"] == 1
    assert "ix_scheduled_tasks_event" in indexes
    calendar_indexes = {index["name"] for index in schema.get_indexes("calendar_events")}
    assert {
        "ix_calendar_events_source_email_uid",
        "ix_calendar_events_source_email_account_id",
        "ix_calendar_events_source_email_message_id",
    }.issubset(calendar_indexes)

    with engine.begin() as conn:
        assert conn.execute(text("SELECT owner FROM documents WHERE id='d1'")).scalar_one() == "alice"
        assert conn.execute(text("SELECT owner FROM documents WHERE id='d2'")).scalar_one() is None
        assert conn.execute(text("SELECT folder FROM sessions WHERE id='s1'")).scalar_one() == "Tasks"
        assert conn.execute(text("SELECT folder FROM sessions WHERE id='s2'")).scalar_one() == ""
        assert conn.execute(text("SELECT prompt FROM scheduled_tasks WHERE id='task-1'")).scalar_one() == "Do work"
        assert conn.execute(text("SELECT name FROM email_accounts WHERE id='mail-1'")).scalar_one() == "Legacy"
        conn.execute(text(
            "INSERT INTO scheduled_tasks "
            "(id, name, created_at, updated_at, webhook_token) "
            "VALUES ('task-2', 'Second', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'one-token')"
        ))
        conn.execute(text(
            "INSERT INTO crew_members (id, name) VALUES ('crew-2', 'Second')"
        ))
        assert conn.execute(text(
            "SELECT notifications_enabled FROM scheduled_tasks WHERE id='task-2'"
        )).scalar_one() in (True, 1)
        assert conn.execute(text(
            "SELECT is_default_assistant FROM crew_members WHERE id='crew-2'"
        )).scalar_one() in (False, 0)

    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO scheduled_tasks "
                "(id, name, created_at, updated_at, webhook_token) "
                "VALUES ('task-3', 'Duplicate', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'one-token')"
            ))


def test_required_migration_failure_propagates(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'failure.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE scheduled_tasks (id VARCHAR PRIMARY KEY)"))
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(
        database,
        "_migration_add_columns",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("injected failure")),
    )

    with pytest.raises(RuntimeError, match="injected failure"):
        database._migrate_add_task_v2_columns()
