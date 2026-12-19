"""Milestone 3 Adversarial Integration Test Suite.

Verifies:
1. Session ownership and incarnation fencing across deletion/recreation.
2. Message incarnation and body replacement fencing.
3. Owner renaming and session mutation detection.
4. Dynamic project membership revocation during execution.
5. Reassignment prevention between projects.
6. Database restore fencing via incarnation rotation.
7. Obsolete deletion notification isolation.
8. Message identifier reuse detection.
9. Cached history projection security after ownership change.
10. Source resolution enforcement for project-bound sessions missing metadata.
11. Concurrent execution isolation with distinct authority.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import pytest

from core.models import ChatMessage, Session
from src.agent_runtime.authority import ExactOperation, RequestAuthority, request_authority_for_http
from src.agent_runtime.canonical_history import validate_raw_history
from src.agent_runtime.document_creation import (
    commit_document_creation,
    prepare_document_creation,
)
from src.agent_runtime.durability.contracts import Conflict as DurabilityConflict
from src.agent_runtime.durability.history_identity import (
    install as install_history_identity,
    rotate_restored_sessions,
    session_incarnation,
)
from src.agent_runtime.durability.migrations import migrate
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.sources import read_source_reference, resolve_source
from src.agent_runtime.owned_resources import admit_owned_operation, bind_owned_operation
from src.agent_runtime.project_authority import (
    Conflict as ProjectConflict,
    add_project_member,
    bind_session_project,
    create_project,
    ensure_project_tables,
    revoke_project_member,
    session_project_id,
    verify_project_membership,
)
from src.agent_runtime.remote_resources import bind_backend_for_operation, bind_backend_operation
from src.agent_runtime.resources import ResourceIdentityError
from tests.helpers.database import isolated_session_database


@pytest.fixture
def m3_db_path(tmp_path):
    path = tmp_path / "m3_test.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("""CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        name TEXT,
        endpoint_url TEXT,
        model TEXT,
        owner TEXT
    )""")
    conn.execute("""CREATE TABLE chat_messages (
        id TEXT PRIMARY KEY,
        session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
        role TEXT,
        content TEXT,
        metadata TEXT
    )""")
    conn.execute("""CREATE TABLE documents (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
        title TEXT NOT NULL,
        language TEXT NOT NULL,
        current_content TEXT NOT NULL,
        version_count INTEGER NOT NULL DEFAULT 1
    )""")
    conn.execute("""CREATE TABLE document_versions (
        id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        version_number INTEGER NOT NULL,
        content TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'ai'
    )""")
    migrate(conn)
    ensure_project_tables(conn)
    conn.commit()
    conn.close()
    return path


# 1. Delete and recreate a session with the same identifier
def test_adv_delete_and_recreate_session_with_same_id(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    # Alice creates s1
    conn.execute("INSERT INTO sessions VALUES ('s1', 'Alice Session', 'http://test', 'm', 'alice')")
    conn.commit()
    inc1 = session_incarnation(conn, "alice", "s1")
    assert inc1 is not None

    # Alice deletes s1
    conn.execute("DELETE FROM sessions WHERE id = 's1'")
    conn.commit()
    assert session_incarnation(conn, "alice", "s1") is None

    # Bob creates s1 with the same ID
    conn.execute("INSERT INTO sessions VALUES ('s1', 'Bob Session', 'http://test', 'm', 'bob')")
    conn.commit()
    inc2 = session_incarnation(conn, "bob", "s1")
    assert inc2 is not None
    assert inc1 != inc2

    # Querying Alice for s1 returns None
    assert session_incarnation(conn, "alice", "s1") is None
    conn.close()


# 2. Replace a session with identical content
def test_adv_replace_session_with_identical_content(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    conn.execute("INSERT INTO sessions VALUES ('s1', 'Session', 'http://test', 'm', 'alice')")
    conn.commit()
    inc1 = session_incarnation(conn, "alice", "s1")
    assert inc1 is not None

    # Replace session with identical attributes
    conn.execute("INSERT OR REPLACE INTO sessions VALUES ('s1', 'Session', 'http://test', 'm', 'alice')")
    conn.commit()

    inc2 = session_incarnation(conn, "alice", "s1")
    assert inc2 is not None
    assert inc1 != inc2
    conn.close()


# 3. Rename an owner during execution
def test_adv_rename_owner_during_execution(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    conn.execute("INSERT INTO sessions VALUES ('s1', 'Session', 'http://test', 'm', 'alice')")
    conn.execute("INSERT INTO chat_messages VALUES ('m1', 's1', 'user', 'Important instruction', '{\"trusted\": true}')")
    conn.commit()

    auth_alice = RequestAuthority.empty(owner="alice", session_id="s1")
    src = resolve_source(conn, auth_alice, "m1")
    assert src.reference.owner == "alice"

    # Owner renamed to charlie
    conn.execute("UPDATE sessions SET owner = 'charlie' WHERE id = 's1'")
    conn.commit()

    # Alice's authority now fails closed immediately
    with pytest.raises(DurabilityConflict, match="Source unavailable or owner/session mismatch"):
        resolve_source(conn, auth_alice, "m1")

    # Prior source reference is no longer valid for Alice
    with pytest.raises(DurabilityConflict):
        resolve_source(conn, auth_alice, "m1", expected=src.reference)
    conn.close()


# 4. Revoke project membership during execution
def test_adv_revoke_project_membership_during_execution(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    create_project(conn, "proj-live", "alice", "Live Project")
    add_project_member(conn, "proj-live", "bob", role="member")
    conn.execute("INSERT INTO sessions VALUES ('s-live', 'Sess', 'http://test', 'm', 'bob')")
    bind_session_project(conn, "s-live", "proj-live", "alice")
    conn.execute("INSERT INTO chat_messages VALUES ('m-live', 's-live', 'user', 'Secret', '{\"trusted\": true}')")
    conn.commit()

    auth_bob = RequestAuthority.empty(owner="bob", session_id="s-live", project_id="proj-live")
    # Verified before revocation
    resolved = resolve_source(conn, auth_bob, "m-live")
    assert resolved.body == "Secret"

    # Revocation happens mid-execution
    revoke_project_member(conn, "proj-live", "bob")
    conn.commit()

    # Bob's next access is rejected
    with pytest.raises(DurabilityConflict, match="Project membership has been revoked"):
        resolve_source(conn, auth_bob, "m-live")
    conn.close()


def test_project_source_reference_rejected_after_external_revocation(m3_db_path):
    with closing(sqlite3.connect(m3_db_path)) as writer:
        writer.execute("PRAGMA foreign_keys = ON")
        create_project(writer, "proj-external", "alice", "External Project")
        writer.execute("INSERT INTO sessions VALUES ('s-external', 'Session', 'http://test', 'm', 'alice')")
        bind_session_project(writer, "s-external", "proj-external", "alice")
        writer.execute("""INSERT INTO chat_messages VALUES
            ('m-external', 's-external', 'user', 'Secret', '{"trusted": true}')""")
        writer.commit()

    authority = RequestAuthority.empty(owner="alice", session_id="s-external", project_id="proj-external")
    with closing(sqlite3.connect(m3_db_path)) as reader:
        reference = read_source_reference(reader, authority, "m-external")
    with closing(sqlite3.connect(m3_db_path)) as writer:
        revoke_project_member(writer, "proj-external", "alice")
        writer.commit()
    with closing(sqlite3.connect(m3_db_path)) as reader:
        with pytest.raises(DurabilityConflict, match="Project membership has been revoked"):
            resolve_source(reader, authority, "m-external", expected=reference)


# 5. Reassign a session between projects is rejected
def test_adv_reassign_session_between_projects_rejected(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    create_project(conn, "proj-a", "alice", "Project A")
    create_project(conn, "proj-b", "alice", "Project B")
    conn.execute("INSERT INTO sessions VALUES ('s-bound', 'Bound', 'http://test', 'm', 'alice')")
    bind_session_project(conn, "s-bound", "proj-a", "alice")
    conn.commit()

    assert session_project_id(conn, "s-bound") == "proj-a"

    # Attempt to reassign s-bound to proj-b
    with pytest.raises(ProjectConflict, match="Session already bound to a different project"):
        bind_session_project(conn, "s-bound", "proj-b", "alice")

    # Binding remains intact to proj-a
    assert session_project_id(conn, "s-bound") == "proj-a"
    conn.close()


# 6. Restore an older database snapshot fences incarnations
def test_adv_restore_older_database_snapshot_fences_incarnations(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    conn.execute("INSERT INTO sessions VALUES ('s-snap', 'Snapshot', 'http://test', 'm', 'alice')")
    conn.commit()

    inc_before = session_incarnation(conn, "alice", "s-snap")
    assert inc_before is not None

    # Simulate database restore: rotate_restored_sessions is invoked
    rotate_restored_sessions(conn)
    conn.commit()

    inc_after = session_incarnation(conn, "alice", "s-snap")
    assert inc_after is not None
    assert inc_before != inc_after
    conn.close()


# 7. Obsolete deletion notification ignored by successor
def test_adv_obsolete_deletion_notification_ignored_by_successor(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    conn.execute("INSERT INTO sessions VALUES ('s-reused', 'Session 1', 'http://test', 'm', 'alice')")
    conn.commit()
    inc1 = session_incarnation(conn, "alice", "s-reused")

    # Session deleted and recreated
    conn.execute("DELETE FROM sessions WHERE id = 's-reused'")
    conn.commit()

    conn.execute("INSERT INTO sessions VALUES ('s-reused', 'Session 2', 'http://test', 'm', 'alice')")
    conn.commit()
    inc2 = session_incarnation(conn, "alice", "s-reused")
    assert inc1 != inc2

    # An obsolete deletion notification referencing inc1 must not match the current incarnation
    assert session_incarnation(conn, "alice", "s-reused") != inc1
    assert session_incarnation(conn, "alice", "s-reused") == inc2
    conn.close()


# 8. Message identifier reuse detection
def test_adv_reuse_message_id_bumps_incarnation(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    conn.execute("INSERT INTO sessions VALUES ('s1', 'Session', 'http://test', 'm', 'alice')")
    conn.execute("INSERT INTO chat_messages VALUES ('msg-reuse', 's1', 'user', 'Prompt 1', '{\"trusted\": true}')")
    conn.commit()

    (inc1,) = conn.execute("SELECT incarnation FROM b2_message_incarnations WHERE message_id = 'msg-reuse'").fetchone()

    # Delete message and insert again with same ID
    conn.execute("DELETE FROM chat_messages WHERE id = 'msg-reuse'")
    conn.execute("INSERT INTO chat_messages VALUES ('msg-reuse', 's1', 'user', 'Prompt 2', '{\"trusted\": true}')")
    conn.commit()

    (inc2,) = conn.execute("SELECT incarnation FROM b2_message_incarnations WHERE message_id = 'msg-reuse'").fetchone()
    assert inc1 != inc2
    conn.close()


# 9. Cached history projection after ownership changes
def test_adv_access_cached_history_after_ownership_change():
    # User alice has authority for s1
    auth_alice = RequestAuthority.empty(owner="alice", session_id="s1")

    # History session belongs to bob
    history_sess_bob = Session(id="s1", name="S1", endpoint_url="u", model="m", owner="bob")

    with pytest.raises(ValueError, match="History session owner mismatch or missing caller authority"):
        validate_raw_history(
            [{"role": "user", "content": "hi"}],
            history_session=history_sess_bob,
            authority=auth_alice,
        )


# 10. Read project-scoped source without project metadata rejected
def test_adv_read_project_scoped_source_without_metadata_rejected(m3_db_path):
    conn = sqlite3.connect(m3_db_path)
    conn.execute("PRAGMA foreign_keys = ON")

    create_project(conn, "proj-secret", "alice", "Secret Project")
    conn.execute("INSERT INTO sessions VALUES ('s-secret', 'Secret', 'http://test', 'm', 'alice')")
    bind_session_project(conn, "s-secret", "proj-secret", "alice")

    # Message does NOT carry project metadata
    conn.execute("INSERT INTO chat_messages VALUES ('m-conf', 's-secret', 'user', 'Top secret', '{\"trusted\": true}')")
    conn.commit()

    # Unscoped authority cannot read it
    auth_unscoped = RequestAuthority.empty(owner="alice", session_id="s-secret", project_id=None)
    with pytest.raises(DurabilityConflict, match="Persisted project source has no authoritative membership binding"):
        resolve_source(conn, auth_unscoped, "m-conf")

    # Scoped authority can read it
    auth_scoped = RequestAuthority.empty(owner="alice", session_id="s-secret", project_id="proj-secret")
    resolved = resolve_source(conn, auth_scoped, "m-conf")
    assert resolved.body == "Top secret"
    conn.close()


# 11. Concurrent execution isolation with distinct authority
def test_adv_concurrent_sessions_distinct_authority_isolation(m3_db_path):
    def worker(session_id: str, owner: str, project_id: str | None, message: str):
        conn = sqlite3.connect(m3_db_path, timeout=10.0)
        conn.execute("PRAGMA foreign_keys = ON")
        auth = RequestAuthority.empty(owner=owner, session_id=session_id, project_id=project_id)
        msg_id = f"msg-{session_id}"

        # Write message
        meta = json.dumps({"trusted": True, "project_id": project_id} if project_id else {"trusted": True})
        with conn:
            conn.execute("INSERT INTO chat_messages VALUES (?, ?, 'user', ?, ?)", (msg_id, session_id, message, meta))

        # Resolve message
        resolved = resolve_source(conn, auth, msg_id)
        assert resolved.body == message
        assert resolved.reference.owner == owner
        conn.close()
        return True

    # Setup 2 sessions
    init_conn = sqlite3.connect(m3_db_path)
    init_conn.execute("PRAGMA foreign_keys = ON")
    create_project(init_conn, "p-conc", "user1", "Concurrent Project")
    init_conn.execute("INSERT INTO sessions VALUES ('s-conc-1', 'S1', 'u', 'm', 'user1')")
    init_conn.execute("INSERT INTO sessions VALUES ('s-conc-2', 'S2', 'u', 'm', 'user2')")
    bind_session_project(init_conn, "s-conc-1", "p-conc", "user1")
    init_conn.commit()
    init_conn.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(worker, "s-conc-1", "user1", "p-conc", "Hello from user 1")
        f2 = executor.submit(worker, "s-conc-2", "user2", None, "Hello from user 2")
        assert f1.result() is True
        assert f2.result() is True
