"""SQLite-owned identity for opted-in session and message occurrences."""
from __future__ import annotations

import json


DDL = (
    """CREATE TABLE b2_session_incarnations (
        session_id TEXT PRIMARY KEY NOT NULL, incarnation TEXT NOT NULL CHECK(length(incarnation)=32))""",
    """CREATE TABLE b2_message_incarnations (
        message_id TEXT PRIMARY KEY NOT NULL, incarnation TEXT NOT NULL CHECK(length(incarnation)=32))""",
)

_SESSION_TRIGGERS = (
    """CREATE TRIGGER b2_session_incarnation_insert AFTER INSERT ON sessions
        BEGIN
            DELETE FROM b2_session_incarnations WHERE session_id=NEW.id;
            INSERT INTO b2_session_incarnations VALUES (NEW.id,lower(hex(randomblob(16))));
        END""",
    """CREATE TRIGGER b2_session_incarnation_update AFTER UPDATE OF id, owner ON sessions
        WHEN OLD.id IS NOT NEW.id OR OLD.owner IS NOT NEW.owner
        BEGIN
            DELETE FROM b2_session_incarnations WHERE session_id IN (OLD.id,NEW.id);
            INSERT INTO b2_session_incarnations VALUES (NEW.id,lower(hex(randomblob(16))));
        END""",
    """CREATE TRIGGER b2_session_incarnation_delete AFTER DELETE ON sessions
        BEGIN DELETE FROM b2_session_incarnations WHERE session_id=OLD.id; END""",
)

_MESSAGE_TRIGGERS = (
    """CREATE TRIGGER b2_message_incarnation_insert AFTER INSERT ON chat_messages
        BEGIN
            DELETE FROM b2_message_incarnations WHERE message_id=NEW.id;
            INSERT INTO b2_message_incarnations VALUES (NEW.id,lower(hex(randomblob(16))));
        END""",
    """CREATE TRIGGER b2_message_incarnation_update AFTER UPDATE OF id, session_id, role, content, metadata ON chat_messages
        WHEN OLD.id IS NOT NEW.id OR OLD.session_id IS NOT NEW.session_id OR OLD.role IS NOT NEW.role
            OR OLD.content IS NOT NEW.content OR OLD.metadata IS NOT NEW.metadata
        BEGIN
            DELETE FROM b2_message_incarnations WHERE message_id IN (OLD.id,NEW.id);
            INSERT INTO b2_message_incarnations VALUES (NEW.id,lower(hex(randomblob(16))));
        END""",
    """CREATE TRIGGER b2_message_incarnation_delete AFTER DELETE ON chat_messages
        BEGIN DELETE FROM b2_message_incarnations WHERE message_id=OLD.id; END""",
)


SCHEMA = (*DDL, *_SESSION_TRIGGERS, *_MESSAGE_TRIGGERS)


def has_table(connection, name):
    return connection.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?",
                              (name,)).fetchone() is not None


def application_triggers(connection):
    return (_SESSION_TRIGGERS if has_table(connection, "sessions") else ()) + (
        _MESSAGE_TRIGGERS if has_table(connection, "chat_messages") else ())


def install(connection):
    for statement in (*DDL, *application_triggers(connection)):
        connection.execute(statement)
    if has_table(connection, "sessions"):
        connection.execute("""INSERT INTO b2_session_incarnations
            SELECT id,lower(hex(randomblob(16))) FROM main.sessions""")
    if has_table(connection, "chat_messages"):
        connection.execute("""INSERT INTO b2_message_incarnations
            SELECT id,lower(hex(randomblob(16))) FROM main.chat_messages""")


def session_incarnation(connection, owner, session_id):
    if not has_table(connection, "b2_session_incarnations") or not has_table(connection, "sessions"):
        return None
    row = connection.execute("""SELECT i.incarnation FROM main.b2_session_incarnations i
        JOIN main.sessions s ON s.id=i.session_id WHERE s.id=? AND s.owner=?""", (session_id, owner)).fetchone()
    return row[0] if row is not None else None


def matches_attempt_session(connection, owner, session_id, envelope):
    if not has_table(connection, "b2_session_incarnations") or not has_table(connection, "sessions"):
        return True
    try:
        expected = json.loads(envelope)["session_incarnation"]
    except (ValueError, TypeError, KeyError):
        return False
    return isinstance(expected, str) and session_incarnation(connection, owner, session_id) == expected


def rotate_restored_sessions(connection):
    """Invalidate source and execution bindings before restored rows are published."""
    if has_table(connection, "b2_session_incarnations"):
        from .migrations import verify_schema

        verify_schema(connection, require_current=False)
        connection.execute("UPDATE main.b2_session_incarnations SET incarnation=lower(hex(randomblob(16)))")
