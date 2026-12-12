"""Exercise startup migrations on real SQLite and disposable PostgreSQL schemas."""

import os
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.orm import Session as OrmSession

from core import database


@pytest.fixture(params=("sqlite", "postgresql"))
def migration_engine(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        engine = create_engine(f"sqlite:///{tmp_path / 'app.db'}")
        admin = None
    else:
        dsn = os.environ.get("HV2_TEST_POSTGRES_URL")
        if not dsn:
            pytest.skip("HV2_TEST_POSTGRES_URL must point to an isolated PostgreSQL test database")
        url = make_url(dsn)
        assert url.drivername == "postgresql+psycopg2"
        schema = f"hv2_migrations_{uuid4().hex}"
        admin = create_engine(url)
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        engine = create_engine(url, connect_args={
            "options": f"-c search_path={schema} -c timezone=Pacific/Auckland",
        })

    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "DATABASE_URL", engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(database, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    try:
        yield engine
    finally:
        engine.dispose()
        if admin is not None:
            with admin.begin() as conn:
                conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
            admin.dispose()


def _session(session_id):
    return database.Session(id=session_id, name="[Task] existing", owner="alice",
                            endpoint_url="https://fixture.invalid", model="fixture")


def _assert_clean_startup(caplog):
    warnings = [record.message for record in caplog.records
                if record.name == database.__name__ and record.levelname == "WARNING"]
    assert warnings == []


def test_fresh_database_session_crud_and_utc_defaults(migration_engine, caplog):
    database.init_db()
    before = database.utcnow_naive()
    with migration_engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            assert conn.exec_driver_sql("SHOW TIMEZONE").scalar_one() == "Pacific/Auckland"
        conn.exec_driver_sql("""
            INSERT INTO sessions (id, name, endpoint_url, model, is_incognito)
            VALUES ('server-default', 'fixture', 'https://fixture.invalid', 'fixture', FALSE)
        """)
    with OrmSession(migration_engine) as db:
        server_default = db.get(database.Session, "server-default")
        if migration_engine.dialect.name == "sqlite":
            assert server_default.created_at.utcoffset() == timedelta(0)
        else:
            assert server_default.created_at.tzinfo is None
        assert before.replace(microsecond=0) <= server_default.created_at.replace(tzinfo=None) <= database.utcnow_naive()
        assert server_default.updated_at == server_default.created_at
        db.add(_session("orm"))
        db.commit()
        session = db.get(database.Session, "orm")
        incarnation = session.incarnation
        assert len(incarnation) == 32 and session.created_at.tzinfo is None
        session.name = "renamed"
        db.commit()
        assert (session.name, session.incarnation) == ("renamed", incarnation)
        db.delete(session)
        db.commit()
        assert db.get(database.Session, "orm") is None
        db.add(_session("orm"))
        db.commit()
        assert db.get(database.Session, "orm").incarnation != incarnation
    _assert_clean_startup(caplog)


def test_existing_database_upgrades_preserve_rows_and_apply_backfills(migration_engine, caplog):
    database.init_db()
    with OrmSession(migration_engine) as db:
        db.add(_session("legacy"))
        db.flush()
        db.add(database.ChatMessage(id="first-message", session_id="legacy", role="user", content="fixture",
                                    timestamp=datetime(2024, 1, 2, 3, 4)))
        db.add(database.Document(id="old", session_id="legacy"))
        db.commit()

    with migration_engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_documents_owner")
        conn.exec_driver_sql("DROP INDEX ix_sessions_last_message_at")
        for table, column in (("documents", "owner"), ("sessions", "incarnation"),
                              ("sessions", "last_message_at"), ("sessions", "memory_injection_enabled"),
                              ("sessions", "total_output_tokens"), ("mcp_servers", "oauth_config"),
                              ("scheduled_tasks", "notifications_enabled")):
            conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")

    database.init_db()
    with OrmSession(migration_engine) as db:
        legacy = db.get(database.Session, "legacy")
        assert legacy.incarnation is None and legacy.owner == "alice"
        assert (legacy.folder, legacy.last_message_at) == ("Tasks", datetime(2024, 1, 2, 3, 4))
        assert legacy.memory_injection_enabled is True and legacy.total_output_tokens == 0
        assert db.get(database.Document, "old").owner == "alice"
        legacy.folder = "kept"
        legacy.last_message_at = datetime(2025, 2, 3)
        db.commit()

    database.init_db()
    with OrmSession(migration_engine) as db:
        legacy = db.get(database.Session, "legacy")
        assert (legacy.folder, legacy.last_message_at) == ("kept", datetime(2025, 2, 3))
    assert "oauth_config" in {c["name"] for c in inspect(migration_engine).get_columns("mcp_servers")}
    assert "notifications_enabled" in {c["name"] for c in inspect(migration_engine).get_columns("scheduled_tasks")}
    _assert_clean_startup(caplog)


@pytest.mark.parametrize("migration_engine", ["postgresql"], indirect=True)
def test_postgresql_task_migration_rolls_back_and_preserves_constraints(migration_engine, caplog):
    with migration_engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE TABLE scheduled_tasks (
                id VARCHAR PRIMARY KEY, prompt TEXT NOT NULL, schedule VARCHAR NOT NULL,
                scheduled_time VARCHAR NOT NULL, next_run TIMESTAMP, status VARCHAR,
                request_authority_json TEXT, webhook_token VARCHAR UNIQUE,
                then_task_id VARCHAR REFERENCES scheduled_tasks(id)
            )
        """)
        conn.exec_driver_sql("""
            INSERT INTO scheduled_tasks (id, prompt, schedule, scheduled_time, request_authority_json, webhook_token)
            VALUES ('legacy', 'prompt', 'daily', '08:00', 'authority snapshot', 'legacy-token')
        """)
        conn.exec_driver_sql("CREATE INDEX regression_schedule_idx ON scheduled_tasks (schedule)")

    def fail_second_constraint_change(conn, cursor, statement, parameters, context, executemany):
        if "ALTER COLUMN schedule DROP NOT NULL" in statement:
            statement = "ALTER TABLE scheduled_tasks ALTER COLUMN nonexistent DROP NOT NULL"
        return statement, parameters

    event.listen(migration_engine, "before_cursor_execute", fail_second_constraint_change, retval=True)
    try:
        with pytest.raises(ProgrammingError, match="nonexistent"):
            database._migrate_add_task_automation_columns()
    finally:
        event.remove(migration_engine, "before_cursor_execute", fail_second_constraint_change)
    columns = {column["name"]: column for column in inspect(migration_engine).get_columns("scheduled_tasks")}
    assert "task_type" not in columns and not columns["prompt"]["nullable"]
    assert "task automation migration" in caplog.text
    caplog.clear()

    database._migrate_add_task_automation_columns()
    database._migrate_add_task_automation_columns()
    with migration_engine.begin() as conn:
        assert conn.exec_driver_sql("""
            SELECT request_authority_json, webhook_token, task_type, trigger_type, trigger_counter
            FROM scheduled_tasks WHERE id = 'legacy'
        """).one() == ("authority snapshot", "legacy-token", "llm", "schedule", 0)
        conn.exec_driver_sql("INSERT INTO scheduled_tasks (id, then_task_id) VALUES ('child', 'legacy')")
        assert conn.exec_driver_sql("""
            SELECT prompt, schedule, scheduled_time, then_task_id FROM scheduled_tasks WHERE id = 'child'
        """).one() == (None, None, None, "legacy")
    schema = inspect(migration_engine)
    assert {index["name"] for index in schema.get_indexes("scheduled_tasks")} >= {"regression_schedule_idx"}
    assert schema.get_unique_constraints("scheduled_tasks")[0]["column_names"] == ["webhook_token"]
    assert schema.get_foreign_keys("scheduled_tasks")[0]["constrained_columns"] == ["then_task_id"]
    _assert_clean_startup(caplog)


def _seed_legacy_sqlite_scheduler(engine, mixed):
    if mixed:
        database.Session.__table__.create(engine)
        with OrmSession(engine) as db:
            db.add(_session("task-session"))
            db.commit()
    session_ref = "REFERENCES sessions(id) ON DELETE SET NULL" if mixed else ""
    with engine.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        conn.exec_driver_sql(f"""
            CREATE TABLE scheduled_tasks (
                id VARCHAR PRIMARY KEY, owner VARCHAR, name VARCHAR NOT NULL,
                prompt TEXT NOT NULL, schedule VARCHAR NOT NULL, scheduled_time VARCHAR NOT NULL,
                scheduled_day INTEGER, scheduled_date DATETIME, next_run DATETIME, last_run DATETIME,
                status VARCHAR, output_target VARCHAR, session_id VARCHAR {session_ref}, model VARCHAR,
                endpoint_url VARCHAR, run_count INTEGER, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL
            )
        """)
        conn.exec_driver_sql("""
            INSERT INTO scheduled_tasks VALUES
                ('daily', 'alice', 'daily', 'original prompt', 'daily', '08:00',
                 2, '2024-01-02', '2024-01-03', '2024-01-02', 'paused', 'session',
                 NULL, 'fixture', 'https://fixture.invalid', 7, '2024-01-01', '2024-01-02'),
                ('weekly', 'bob', 'weekly', 'other prompt', 'weekly', '09:00',
                 3, '2024-01-01', '2024-01-04', '2024-01-01', 'active', 'session',
                 NULL, 'other', NULL, 2, '2024-01-01', '2024-01-01')
        """)
        if mixed:
            for column in (
                "request_authority_json TEXT", "webhook_token VARCHAR",
                "then_task_id VARCHAR REFERENCES scheduled_tasks(id) ON DELETE SET NULL",
                "cron_expression VARCHAR", "trigger_counter INTEGER", "crew_member_id TEXT",
                "character_id TEXT", "email_results BOOLEAN", "max_steps INTEGER",
                "notifications_enabled BOOLEAN", "extension BLOB",
            ):
                conn.exec_driver_sql(f"ALTER TABLE scheduled_tasks ADD COLUMN {column}")
            conn.exec_driver_sql("""
                UPDATE scheduled_tasks SET request_authority_json = ?, webhook_token = 'synthetic-token',
                    then_task_id = 'weekly', session_id = 'task-session', cron_expression = '*/10 * * * *',
                    trigger_counter = 3, crew_member_id = 'crew', character_id = 'persona', email_results = 0,
                    max_steps = 9, notifications_enabled = 0, extension = X'0010FF' WHERE id = 'daily'
            """, ('{"fixture":"admitted"}',))
            conn.exec_driver_sql("UPDATE scheduled_tasks SET then_task_id = 'daily' WHERE id = 'weekly'")
            database.TaskRun.__table__.create(conn)
            conn.exec_driver_sql("""
                INSERT INTO task_runs VALUES
                    ('done', 'daily', '2024-01-01', '2024-01-02', 'success', 'result', NULL, 17, '[]', 'fixture'),
                    ('held', 'weekly', '2024-01-03', NULL, 'running', NULL, NULL, NULL, NULL, 'other')
            """)
            conn.exec_driver_sql("CREATE INDEX fixture_active ON scheduled_tasks (last_run) WHERE status = 'active'")
            conn.exec_driver_sql("CREATE TABLE scheduler_probe (task_id TEXT)")
            conn.exec_driver_sql("""
                CREATE TRIGGER fixture_task_update AFTER UPDATE ON scheduled_tasks
                BEGIN INSERT INTO scheduler_probe VALUES (new.id); END
            """)
            conn.exec_driver_sql("CREATE VIEW fixture_runs AS SELECT id FROM task_runs")


def _scheduler_state(engine):
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA integrity_check").scalars().all() == ["ok"]
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        schema = conn.exec_driver_sql("SELECT type, name, sql FROM sqlite_schema ORDER BY name").all()
        rows = {}
        for table in ("scheduled_tasks", "task_runs", "scheduler_probe"):
            if any(kind == "table" and name == table for kind, name, _ in schema):
                rows[table] = [dict(row) for row in conn.exec_driver_sql(f"SELECT * FROM {table} ORDER BY 1").mappings()]
        return schema, rows


@pytest.mark.parametrize("migration_engine", ["sqlite"], indirect=True)
@pytest.mark.parametrize("mixed", [False, True], ids=["original", "mixed"])
def test_sqlite_scheduler_legacy_upgrade_preserves_live_state(migration_engine, mixed):
    _seed_legacy_sqlite_scheduler(migration_engine, mixed)
    before_schema, before = _scheduler_state(migration_engine)

    database.init_db()
    migration_engine.dispose()  # Inspect and exercise the reopened file.
    after_schema, after = _scheduler_state(migration_engine)
    assert [{key: row[key] for key in before["scheduled_tasks"][0]} for row in after["scheduled_tasks"]] == before["scheduled_tasks"]
    assert after["task_runs"] == before.get("task_runs", [])
    if mixed:
        assert after["scheduler_probe"] == before["scheduler_probe"] == []
    for entry in before_schema:
        if entry[0] in {"index", "trigger", "view"}:
            assert entry in after_schema
    database.init_db()
    migration_engine.dispose()
    assert _scheduler_state(migration_engine) == (after_schema, after)

    with OrmSession(migration_engine) as db:
        task = db.get(database.ScheduledTask, "daily")
        assert (task.run_count, task.status, task.task_type) == (7, "paused", "llm")
        assert task.notifications_enabled is (not mixed)
        assert task.email_results is (not mixed)
        if mixed:
            assert task.then_task.id == "weekly"
            assert task.session.id == "task-session"
            assert task.request_authority_json == '{"fixture":"admitted"}'
            assert task.webhook_token == "synthetic-token"
            assert [run.id for run in task.runs] == ["done"]
        task.run_count += 1
        db.add(database.ScheduledTask(id="new-event", name="New event", task_type="action",
                                      trigger_type="event", then_task_id="daily"))
        db.add(database.TaskRun(id="new-run", task_id="daily", status="success"))
        db.commit()
        assert db.get(database.ScheduledTask, "new-event").scheduled_time is None
        assert db.get(database.TaskRun, "new-run").task.id == "daily"

    with migration_engine.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        if mixed:
            assert conn.exec_driver_sql("SELECT * FROM scheduler_probe").all() == [("daily",)]
            assert conn.exec_driver_sql("SELECT id FROM fixture_runs ORDER BY id").scalars().all() == ["done", "held", "new-run"]
            with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
                conn.exec_driver_sql("UPDATE scheduled_tasks SET webhook_token = 'synthetic-token' WHERE id = 'weekly'")
        with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
            conn.exec_driver_sql("UPDATE task_runs SET task_id = 'missing' WHERE id = 'new-run'")
        conn.exec_driver_sql("DELETE FROM scheduled_tasks WHERE id = 'daily'")
        assert conn.exec_driver_sql("SELECT id FROM task_runs").scalars().all() == (["held"] if mixed else [])
        assert conn.exec_driver_sql("SELECT then_task_id FROM scheduled_tasks WHERE id = 'new-event'").scalar_one() is None
    _scheduler_state(migration_engine)


@pytest.mark.parametrize("migration_engine", ["sqlite"], indirect=True)
@pytest.mark.parametrize("operation", ['INSERT INTO main."task_runs"', "ADD COLUMN task_type"])
def test_sqlite_scheduler_copy_or_addition_failure_rolls_back_and_recovers(migration_engine, operation):
    _seed_legacy_sqlite_scheduler(migration_engine, mixed=True)
    before = _scheduler_state(migration_engine)

    def fail_statement(conn, cursor, statement, parameters, context, executemany):
        if operation in statement:
            assert cursor.connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
            assert cursor.connection.in_transaction
            return "SELECT * FROM injected_scheduler_failure", parameters
        return statement, parameters

    event.listen(migration_engine, "before_cursor_execute", fail_statement, retval=True)
    try:
        with pytest.raises(OperationalError, match="injected_scheduler_failure"):
            database.init_db()
    finally:
        event.remove(migration_engine, "before_cursor_execute", fail_statement)
    migration_engine.dispose()
    assert _scheduler_state(migration_engine) == before

    database.init_db()
    migration_engine.dispose()
    _, after = _scheduler_state(migration_engine)
    assert after["task_runs"] == before[1]["task_runs"]
    assert after["scheduled_tasks"][0]["webhook_token"] == "synthetic-token"


@pytest.mark.parametrize("migration_engine", ["sqlite"], indirect=True)
def test_sqlite_scheduler_rejects_unknown_incoming_foreign_key(migration_engine):
    _seed_legacy_sqlite_scheduler(migration_engine, mixed=True)
    with migration_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE extra_history (run_id TEXT REFERENCES task_runs(id) ON DELETE CASCADE)")
        conn.exec_driver_sql("INSERT INTO extra_history VALUES ('done')")
    before = _scheduler_state(migration_engine)
    with pytest.raises(RuntimeError, match="referenced by extra_history"):
        database.init_db()
    assert _scheduler_state(migration_engine) == before
    with migration_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT run_id FROM extra_history").scalar_one() == "done"


@pytest.mark.parametrize("migration_engine", ["sqlite"], indirect=True)
def test_sqlite_scheduler_rejects_old_broken_foreign_key_even_with_no_history(migration_engine):
    with migration_engine.begin() as conn:
        database.Session.__table__.create(conn)
        database.ScheduledTask.__table__.create(conn)
        conn.exec_driver_sql("CREATE TABLE task_runs (task_id TEXT REFERENCES _old_scheduled_tasks(id))")
    before = _scheduler_state(migration_engine)
    with pytest.raises(RuntimeError, match="task_runs references missing table _old_scheduled_tasks"):
        database.init_db()
    assert _scheduler_state(migration_engine) == before
