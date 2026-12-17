"""Dormant-by-default and fail-closed policy authority qualification."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import database
from src import database as compat_database, settings
from src.agent_runtime import tool_policy_authority as authority
from tests.test_hv2_native_document_concurrency import (
    DOCUMENT_ARGS,
    DOCUMENT_BODY,
    document_turn,
    native_env,
    output_ids,
    project_session,
    run_turn,
)


@pytest.fixture(autouse=True)
def isolated_settings_cache(monkeypatch):
    monkeypatch.setattr(settings, "_settings_cache", None)


@pytest.fixture
def policy_db(tmp_path):
    path = tmp_path / "policy.sqlite3"
    conn = sqlite3.connect(path, timeout=0.1, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=100")
    try:
        yield path, conn
    finally:
        conn.close()


def _state(conn):
    return conn.execute(
        "SELECT tool_name, is_disabled FROM tool_policy_state ORDER BY tool_name"
    ).fetchall()


def _migration_version(conn):
    return conn.execute(
        "SELECT migration_version FROM system_policy_metadata WHERE id=1"
    ).fetchone()[0]


def test_real_init_db_does_not_initialize_policy_when_flag_is_disabled(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"disabled_tools": ["bash"]}), encoding="utf-8")
    db_path = tmp_path / "app.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 1})
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(settings, "SETTINGS_FILE", settings_path)
    monkeypatch.delenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", raising=False)
    settings._invalidate_caches()
    assert settings.get_setting("disabled_tools") == ["bash"]
    try:
        database.init_db()
        with closing(engine.raw_connection()) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            assert "tool_policy_state" not in tables
            assert "system_policy_metadata" not in tables
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "legacy, expected",
    [
        (None, [("create_document", 0)]),
        ({"disabled_tools": ["bash", "web_search"]}, [
            ("bash", 1), ("create_document", 0), ("web_search", 1),
        ]),
    ],
    ids=["no-legacy-file", "legacy-disabled-tools"],
)
def test_real_init_db_migrates_legacy_when_enabled(tmp_path, monkeypatch, legacy, expected):
    settings_path = tmp_path / "settings.json"
    if legacy is not None:
        settings_path.write_text(json.dumps(legacy), encoding="utf-8")
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.sqlite3'}", connect_args={"timeout": 1})
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(settings, "SETTINGS_FILE", settings_path)
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    try:
        database.init_db()
        with closing(engine.raw_connection()) as conn:
            assert _migration_version(conn) == 1
            assert _state(conn) == expected
        with closing(engine.raw_connection()) as conn:
            authority.disable_tool_in_db(conn, "create_document")
            conn.commit()
        settings_path.write_text('{"disabled_tools": []}', encoding="utf-8")
        engine.dispose()
        database.init_db()
        with closing(engine.raw_connection()) as conn:
            assert _migration_version(conn) == 1
            assert _state(conn) == [(name, 1 if name == "create_document" else state)
                                    for name, state in expected]
            assert authority.get_global_policy_epoch(conn) == 2
    finally:
        engine.dispose()


@pytest.mark.parametrize("enabled", [False, True])
def test_malformed_legacy_settings_only_fail_explicit_migration(tmp_path, monkeypatch, enabled):
    settings_path = tmp_path / "settings.json"
    original = '{"disabled_tools": ['
    settings_path.write_text(original, encoding="utf-8")
    engine = create_engine(f"sqlite:///{tmp_path / 'broken.sqlite3'}")
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(settings, "SETTINGS_FILE", settings_path)
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1" if enabled else "0")
    try:
        if enabled:
            with pytest.raises(authority.ToolPolicyMigrationError):
                database.init_db()
        else:
            database.init_db()
        with closing(engine.raw_connection()) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert not {"tool_policy_state", "system_policy_metadata"} & tables
        assert settings_path.read_text(encoding="utf-8") == original
    finally:
        engine.dispose()


def test_initialize_migration_is_atomic_and_restart_safe(policy_db, tmp_path):
    _, conn = policy_db
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"disabled_tools": ["bash", "web_search"]}), encoding="utf-8")
    assert authority.initialize_tool_policy(conn, settings_path=settings_path)
    conn.commit()
    assert _migration_version(conn) == 1
    assert _state(conn) == [("bash", 1), ("create_document", 0), ("web_search", 1)]
    assert authority.initialize_tool_policy(conn, settings_path=settings_path) is False
    assert _state(conn) == [("bash", 1), ("create_document", 0), ("web_search", 1)]


def test_failed_migration_rolls_back_schema_and_migration_marker(policy_db, tmp_path):
    _, conn = policy_db
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("[]", encoding="utf-8")
    with pytest.raises(authority.ToolPolicyMigrationError):
        authority.initialize_tool_policy(conn, settings_path=settings_path)
    assert conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN "
        "('tool_policy_state','system_policy_metadata')"
    ).fetchone()[0] == 0
    conn.rollback()
    # A valid retry succeeds, demonstrating that the failed attempt left no marker.
    settings_path.write_text(json.dumps({"disabled_tools": ["bash"]}), encoding="utf-8")
    assert authority.initialize_tool_policy(conn, settings_path=settings_path)
    conn.commit()
    assert _state(conn) == [("bash", 1), ("create_document", 0)]


def test_concurrent_initialization_performs_one_legacy_migration(tmp_path):
    db_path = tmp_path / "concurrent.sqlite3"
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"disabled_tools": ["bash", "web_search"]}), encoding="utf-8")
    start = Barrier(2)

    def initialize():
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            start.wait(timeout=5)
            result = authority.initialize_tool_policy(conn, settings_path=settings_path)
            conn.commit()
            return result
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: initialize(), range(2)))
    assert sorted(results) == [False, True]
    with closing(sqlite3.connect(db_path)) as conn:
        assert _migration_version(conn) == 1
        assert _state(conn) == [("bash", 1), ("create_document", 0), ("web_search", 1)]


def test_held_policy_without_initialized_authority_never_enters_native_producer(
    native_env, monkeypatch
):
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    environment, _ = native_env
    _, _, store, _, _ = environment
    project_session(environment, "s1", "alice", "alpha")
    holder, _ = document_turn(native_env, "dormant-policy", arguments=json.dumps({
        **json.loads(DOCUMENT_ARGS), "content": DOCUMENT_BODY,
    }))
    starts = []
    monkeypatch.setattr("src.agent_runtime.document_creation.commit_document_creation",
                        lambda prepared: starts.append(prepared))
    with store.inspect_snapshot() as raw:
        tables = {row[0] for row in raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        assert "tool_policy_state" not in tables
        assert "system_policy_metadata" not in tables
    result = run_turn(holder)
    assert starts == []
    assert output_ids(result) == []
    with store.inspect_snapshot() as raw:
        assert raw.execute("SELECT COUNT(*) FROM b2_document_creations").fetchone()[0] == 0


@pytest.mark.parametrize("failure", ["unavailable", "locked", "missing", "corrupt"])
def test_active_disabled_tools_setting_fails_closed_on_authority_failure(
    tmp_path, monkeypatch, failure
):
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"disabled_tools": ["tampered"]}), encoding="utf-8")
    monkeypatch.setattr(settings, "SETTINGS_FILE", settings_path)
    db_path = tmp_path / "active.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 0.05})
    monkeypatch.setattr(compat_database, "SessionLocal", sessionmaker(bind=engine))
    raw = None
    try:
        if failure == "unavailable":
            def unavailable():
                raise OSError("secret path")
            monkeypatch.setattr(compat_database, "SessionLocal", unavailable)
        elif failure != "missing":
            authority.initialize_tool_policy(engine, settings_path=settings_path)
            if failure == "locked":
                # WAL allows readers under a writer reservation. Exercise a real
                # blocked policy read with a rollback-journal exclusive lock.
                with closing(engine.raw_connection()) as reader:
                    assert reader.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
                    reader.execute("PRAGMA busy_timeout=50")
                raw = sqlite3.connect(db_path, timeout=0.05)
                raw.execute("BEGIN EXCLUSIVE")
            else:
                raw = sqlite3.connect(db_path, timeout=0.05)
                raw.execute("UPDATE tool_policy_state SET is_disabled = 2 WHERE tool_name = 'create_document'")
                raw.commit()
        with pytest.raises(authority.ToolPolicyError) as caught:
            settings.get_setting("disabled_tools", [])
        assert "tampered" not in str(caught.value)
        assert "secret path" not in str(caught.value)
    finally:
        if raw is not None:
            raw.rollback()
            raw.close()
        engine.dispose()


def test_active_setting_reads_authoritative_sqlite_and_ignores_stale_json(tmp_path, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"disabled_tools": ["forged"], "theme": "dark"}), encoding="utf-8")
    monkeypatch.setattr(settings, "SETTINGS_FILE", settings_path)
    engine = create_engine(f"sqlite:///{tmp_path / 'authority.sqlite3'}")
    monkeypatch.setattr(compat_database, "SessionLocal", sessionmaker(bind=engine))
    raw = engine.raw_connection()
    try:
        authority.initialize_tool_policy(raw, settings_path=settings_path)
        authority.set_disabled_tools_in_db(raw, ["bash"])
        raw.commit()
    finally:
        raw.close()
    settings._invalidate_caches()
    assert settings.get_setting("disabled_tools", []) == ["bash"]
    assert settings.get_setting("theme") == "dark"
    assert json.loads(settings_path.read_text(encoding="utf-8"))["disabled_tools"] == ["forged"]
    engine.dispose()
