"""Transcript search index upkeep when messages are deleted, edited or replaced."""

import os
import sqlite3

import pytest
from sqlalchemy import text

import core.database as cdb
import core.session_manager as session_manager_module
from core.models import ChatMessage
from tests.helpers.sqlite_db import make_temp_sqlite

# Trigger bodies shipped before the message_id index existed. An older build
# reinstalls them at startup, so they must keep working beside the new index.
LEGACY_TRIGGERS = """
    DROP TRIGGER chat_messages_fts_ad;
    DROP TRIGGER chat_messages_fts_au;
    CREATE TRIGGER chat_messages_fts_ad AFTER DELETE ON chat_messages BEGIN
        DELETE FROM chat_messages_fts WHERE message_id = old.id;
    END;
    CREATE TRIGGER chat_messages_fts_au AFTER UPDATE ON chat_messages BEGIN
        DELETE FROM chat_messages_fts WHERE message_id = old.id;
        INSERT INTO chat_messages_fts(content, message_id, session_id, role)
        VALUES (new.content, new.id, new.session_id, new.role);
    END;
"""


@pytest.fixture
def store(monkeypatch):
    """A SessionManager on a private database with the real migration applied."""
    SessionLocal, engine, tmpfile = make_temp_sqlite(cdb.Base.metadata)
    monkeypatch.setattr(cdb, "DATABASE_URL", f"sqlite:///{tmpfile.name}")
    monkeypatch.setattr(session_manager_module, "SessionLocal", SessionLocal)
    manager = session_manager_module.SessionManager.__new__(session_manager_module.SessionManager)
    manager.sessions = {}
    manager.upload_handler = None
    cdb._migrate_chat_messages_fts()
    try:
        yield manager, SessionLocal, tmpfile.name
    finally:
        engine.dispose()
        tmpfile.close()
        os.unlink(tmpfile.name)


def _seed(SessionLocal, session_id, count):
    db = SessionLocal()
    try:
        db.add(cdb.Session(id=session_id, owner="alice", name=session_id, model="test-model",
                           endpoint_url="http://localhost:11434", archived=False, message_count=count))
        db.flush()
        db.add_all([
            cdb.ChatMessage(id=f"{session_id}-{i:05d}", session_id=session_id,
                            role="user" if i % 2 == 0 else "assistant",
                            content=f"{session_id} body{i}")
            for i in range(count)
        ])
        db.commit()
    finally:
        db.close()


def _assert_index_matches_messages(path):
    conn = sqlite3.connect(path)
    try:
        messages = conn.execute("SELECT id, session_id, role, content FROM chat_messages ORDER BY id").fetchall()
        indexed = conn.execute(
            "SELECT message_id, session_id, role, content FROM chat_messages_fts ORDER BY message_id"
        ).fetchall()
        assert indexed == messages
        conn.execute("INSERT INTO chat_messages_fts(chat_messages_fts) VALUES ('integrity-check')")
    finally:
        conn.close()
    return messages


def _search(path, term):
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute(
            "SELECT message_id FROM chat_messages_fts WHERE chat_messages_fts MATCH ? ORDER BY message_id", (term,)
        )]
    finally:
        conn.close()


@pytest.mark.parametrize("statement", [
    "DELETE FROM chat_messages WHERE id = ?",
    "UPDATE chat_messages SET content = 'edited' WHERE id = ?",
    "UPDATE chat_messages SET metadata = '{}' WHERE id = ?",
])
def test_changing_one_message_does_not_scan_the_whole_index(store, statement):
    """Count SQLite VM steps, which grow with rows visited, instead of timing."""
    _, SessionLocal, path = store
    conn = sqlite3.connect(path)

    def steps(message_id):
        count = 0

        def tick():
            nonlocal count
            count += 1
            return 0

        conn.set_progress_handler(tick, 1)
        conn.execute(statement, (message_id,))
        conn.set_progress_handler(None, 0)
        conn.commit()
        return count

    try:
        _seed(SessionLocal, "small", 20)
        in_small_history = steps("small-00010")
        _seed(SessionLocal, "large", 1000)
        in_large_history = steps("large-00500")
    finally:
        conn.close()
    assert in_large_history < in_small_history * 2


def test_session_operations_keep_search_in_step(store):
    manager, SessionLocal, path = store
    for session_id in ("compacted", "truncated", "deleted", "untouched"):
        _seed(SessionLocal, session_id, 6)

    assert manager.replace_messages("compacted", [
        ChatMessage(role="system", content="summary zanzibar"),
        ChatMessage(role="user", content="latest question"),
    ])
    _assert_index_matches_messages(path)
    assert len(_search(path, "zanzibar")) == 1
    assert _search(path, "compacted") == []

    assert manager.truncate_messages("truncated", 2)
    _assert_index_matches_messages(path)
    assert _search(path, "truncated") == ["truncated-00000", "truncated-00001"]

    assert manager.delete_session("deleted")
    _assert_index_matches_messages(path)
    assert _search(path, "deleted") == []

    db = SessionLocal()
    try:
        db.get(cdb.ChatMessage, "untouched-00003").content = "quokka correction"
        db.get(cdb.ChatMessage, "untouched-00004").meta_data = '{"stopped": true}'
        db.commit()
    finally:
        db.close()
    _assert_index_matches_messages(path)
    assert _search(path, "quokka") == ["untouched-00003"]
    assert len(_search(path, "untouched")) == 5


def test_failed_replacement_rolls_back_messages_and_index_together(store):
    manager, SessionLocal, path = store
    _seed(SessionLocal, "kept", 6)
    before = _assert_index_matches_messages(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TRIGGER reject_poison BEFORE INSERT ON chat_messages WHEN new.content = 'poison' "
        "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
    )
    conn.commit()
    conn.close()

    assert not manager.replace_messages("kept", [
        ChatMessage(role="system", content="summary zanzibar"),
        ChatMessage(role="user", content="poison"),
    ])

    assert _assert_index_matches_messages(path) == before
    assert _search(path, "zanzibar") == []


def test_uncommitted_delete_restores_search_results(store):
    _, SessionLocal, path = store
    _seed(SessionLocal, "kept", 6)
    db = SessionLocal()
    try:
        db.execute(text("DELETE FROM chat_messages WHERE session_id = 'kept'"))
        assert db.execute(text("SELECT COUNT(*) FROM chat_messages_fts")).scalar() == 0
        db.rollback()
    finally:
        db.close()
    _assert_index_matches_messages(path)
    assert len(_search(path, "kept")) == 6


def test_upgrade_downgrade_and_repeat_startup_keep_the_index_correct(store):
    _, SessionLocal, path = store
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP INDEX ix_chat_messages_fts_message_id")
        conn.executescript(LEGACY_TRIGGERS)
        _seed(SessionLocal, "legacy", 6)

        cdb._migrate_chat_messages_fts()  # upgrade an existing database
        conn.execute("DELETE FROM chat_messages WHERE id = 'legacy-00000'")
        conn.commit()
        _assert_index_matches_messages(path)

        conn.executescript(LEGACY_TRIGGERS)  # run the previous build again
        conn.execute("DELETE FROM chat_messages WHERE id = 'legacy-00001'")
        conn.execute("UPDATE chat_messages SET content = 'older build' WHERE id = 'legacy-00002'")
        conn.commit()
        _assert_index_matches_messages(path)

        cdb._migrate_chat_messages_fts()
        cdb._migrate_chat_messages_fts()
        conn.execute("DELETE FROM chat_messages WHERE id = 'legacy-00002'")
        conn.commit()
        assert len(_assert_index_matches_messages(path)) == 3
    finally:
        conn.close()


def test_upkeep_stays_correct_without_the_helper_index(store):
    """The index is only an accelerator, so losing it must never change results."""
    _, SessionLocal, path = store
    _seed(SessionLocal, "plain", 6)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP INDEX ix_chat_messages_fts_message_id")
        conn.execute("DELETE FROM chat_messages WHERE id = 'plain-00000'")
        conn.execute("UPDATE chat_messages SET content = 'quokka' WHERE id = 'plain-00001'")
        conn.commit()
    finally:
        conn.close()
    _assert_index_matches_messages(path)
    assert _search(path, "quokka") == ["plain-00001"]


def test_duplicate_index_rows_for_a_message_are_all_removed(store):
    _, SessionLocal, path = store
    _seed(SessionLocal, "dup", 2)
    conn = sqlite3.connect(path)
    try:
        conn.execute("INSERT INTO chat_messages_fts(content, message_id, session_id, role) "
                     "VALUES ('stale copy', 'dup-00000', 'dup', 'user')")
        conn.execute("DELETE FROM chat_messages WHERE id = 'dup-00000'")
        conn.commit()
    finally:
        conn.close()
    _assert_index_matches_messages(path)


def test_startup_replaces_indexed_inline_media_with_its_text(store):
    _, SessionLocal, path = store
    _seed(SessionLocal, "media", 2)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE chat_messages SET content = ? WHERE id = 'media-00000'",
                     ('[{"type": "text", "text": "quokka photo"}, {"type": "image_url", '
                      '"image_url": {"url": "data:image/png;base64,AAAA"}}]',))
        conn.commit()
        cdb._migrate_chat_messages_fts()
        cdb._migrate_chat_messages_fts()
        rows = conn.execute("SELECT message_id, content FROM chat_messages_fts ORDER BY message_id").fetchall()
    finally:
        conn.close()
    assert [row[0] for row in rows] == ["media-00000", "media-00001"]
    assert "quokka photo" in rows[0][1] and "base64" not in rows[0][1]
    assert _search(path, "quokka") == ["media-00000"]
