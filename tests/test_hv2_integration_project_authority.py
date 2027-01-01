"""Comprehensive tests for authoritative project membership and session binding."""
import json
import sqlite3
import pytest

from core.models import ChatMessage, Session
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.canonical_history import validate_raw_history
from src.agent_runtime.durability.contracts import Conflict as DurabilityConflict
from src.agent_runtime.durability.sources import resolve_source, read_source_reference
from src.agent_runtime.project_authority import (
    ensure_project_tables,
    create_project,
    add_project_member,
    revoke_project_member,
    bind_session_project,
    verify_project_membership,
    session_project_id,
    ProjectBinding,
    Conflict,
)


@pytest.fixture
def project_db():
    conn = sqlite3.connect(":memory:")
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
        session_id TEXT REFERENCES sessions(id),
        role TEXT,
        content TEXT,
        metadata TEXT
    )""")
    ensure_project_tables(conn)
    yield conn
    conn.close()


def test_project_creation_and_membership(project_db):
    binding = create_project(project_db, "proj-1", "alice", "Test Project")
    assert binding.project_id == "proj-1"
    assert binding.owner == "alice"
    assert binding.user_id == "alice"
    assert binding.role == "owner"

    verified = verify_project_membership(project_db, "alice", "proj-1")
    assert verified.owner == "alice"

    # Add member Bob
    add_project_member(project_db, "proj-1", "bob", role="member")
    bob_binding = verify_project_membership(project_db, "bob", "proj-1")
    assert bob_binding.user_id == "bob"
    assert bob_binding.role == "member"

    # Non-member Eve
    with pytest.raises(Conflict, match="User is not a member"):
        verify_project_membership(project_db, "eve", "proj-1")


def test_revocation_blocks_verification(project_db):
    create_project(project_db, "proj-alpha", "alice", "Alpha Project")
    add_project_member(project_db, "proj-alpha", "bob", role="member")

    # Bob is active
    assert verify_project_membership(project_db, "bob", "proj-alpha").user_id == "bob"

    # Revoke Bob
    revoke_project_member(project_db, "proj-alpha", "bob")
    with pytest.raises(Conflict, match="Project membership has been revoked"):
        verify_project_membership(project_db, "bob", "proj-alpha")

    # Re-adding Bob restores membership
    add_project_member(project_db, "proj-alpha", "bob", role="collaborator")
    restored = verify_project_membership(project_db, "bob", "proj-alpha")
    assert restored.role == "collaborator"


def test_session_project_binding_and_isolation(project_db):
    create_project(project_db, "proj-1", "alice", "Project 1")
    create_project(project_db, "proj-2", "alice", "Project 2")

    project_db.execute("INSERT INTO sessions VALUES ('sess-1', 'S1', 'http://test', 'm', 'alice')")
    project_db.execute("INSERT INTO sessions VALUES ('sess-2', 'S2', 'http://test', 'm', 'alice')")

    bind_session_project(project_db, "sess-1", "proj-1", "alice")
    assert session_project_id(project_db, "sess-1") == "proj-1"

    # Verify session association
    binding = verify_project_membership(project_db, "alice", "proj-1", session_id="sess-1")
    assert binding.session_id == "sess-1"

    # Cross-project: sess-1 is not associated with proj-2
    with pytest.raises(Conflict, match="Session is bound to a different project"):
        verify_project_membership(project_db, "alice", "proj-2", session_id="sess-1")

    # Re-binding sess-1 to proj-2 fails
    with pytest.raises(Conflict, match="Session already bound to a different project"):
        bind_session_project(project_db, "sess-1", "proj-2", "alice")


def test_d13_source_resolution_with_authoritative_project(project_db):
    create_project(project_db, "proj-x", "alice", "Project X")
    add_project_member(project_db, "proj-x", "bob", role="member")

    project_db.execute("INSERT INTO sessions VALUES ('s-10', 'Session 10', 'http://test', 'm', 'alice')")
    bind_session_project(project_db, "s-10", "proj-x", "alice")

    metadata = json.dumps({"project_id": "proj-x"})
    project_db.execute(
        "INSERT INTO chat_messages VALUES ('msg-1', 's-10', 'user', 'Project content', ?)",
        (metadata,),
    )

    # Authorized: Alice with matching project_id
    auth_alice = RequestAuthority.empty(owner="alice", session_id="s-10", project_id="proj-x")
    resolved = resolve_source(project_db, auth_alice, "msg-1")
    assert resolved.body == "Project content"
    assert resolved.reference.owner == "alice"

    # Unauthorized: Bob has project membership but s-10 owner is Alice, so session mismatch
    auth_bob = RequestAuthority.empty(owner="bob", session_id="s-10", project_id="proj-x")
    with pytest.raises(DurabilityConflict, match="Source unavailable or owner/session mismatch"):
        resolve_source(project_db, auth_bob, "msg-1")

    # Unauthorized: Alice without project_id in authority
    auth_alice_no_proj = RequestAuthority.empty(owner="alice", session_id="s-10")
    with pytest.raises(DurabilityConflict, match="Persisted project source has no authoritative membership binding"):
        resolve_source(project_db, auth_alice_no_proj, "msg-1")

    # Unauthorized: Mismatched project_id
    auth_alice_wrong_proj = RequestAuthority.empty(owner="alice", session_id="s-10", project_id="proj-other")
    with pytest.raises(DurabilityConflict, match="Persisted project source has no authoritative membership binding"):
        resolve_source(project_db, auth_alice_wrong_proj, "msg-1")

    # Revocation: If Alice's membership is revoked, resolution fails
    revoke_project_member(project_db, "proj-x", "alice")
    with pytest.raises(DurabilityConflict, match="Project membership has been revoked"):
        resolve_source(project_db, auth_alice, "msg-1")


def test_canonical_history_authoritative_project_validation():
    # 1. Authority without project refuses client-supplied project_id
    unauth = RequestAuthority.empty(owner="alice", session_id="s1")
    with pytest.raises(ValueError, match="History project scope has no trusted invocation binding"):
        validate_raw_history([{"role": "user", "content": "hi"}], project_id="proj-1", authority=unauth)

    # 2. Authority with matching project allows project_id
    auth = RequestAuthority.empty(owner="alice", session_id="s1", project_id="proj-1")
    validated = validate_raw_history(
        [{"role": "user", "content": "hi", "metadata": {"project_id": "proj-1"}}],
        project_id="proj-1",
        authority=auth,
    )
    assert len(validated) == 1
    assert validated[0]["content"] == "hi"

    # 3. Mismatched message project_id is rejected
    with pytest.raises(ValueError, match="History project scope has no trusted invocation binding"):
        validate_raw_history(
            [{"role": "user", "content": "hi", "metadata": {"project_id": "proj-2"}}],
            project_id="proj-1",
            authority=auth,
        )

    # 4. History session with matching project_id is accepted
    sess = Session(id="s1", name="S1", endpoint_url="u", model="m", owner="alice", project_id="proj-1")
    validated_sess = validate_raw_history(
        [{"role": "user", "content": "hi"}],
        history_session=sess,
        project_id="proj-1",
        authority=auth,
    )
    assert len(validated_sess) >= 1

    # 5. History session with mismatched project_id is rejected
    sess_bad = Session(id="s1", name="S1", endpoint_url="u", model="m", owner="alice", project_id="proj-2")
    with pytest.raises(ValueError, match="History project scope has no trusted invocation binding"):
        validate_raw_history(
            [{"role": "user", "content": "hi"}],
            history_session=sess_bad,
            project_id="proj-1",
            authority=auth,
        )


def test_f01_schema_compatibility_with_sqlalchemy_tables():
    """F-01: Verify write paths and schema compatibility against SQLAlchemy Base tables."""
    from core.database import Base, Project, ProjectMember, SessionProject
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    mem_engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=mem_engine)

    # 1. Raw SQL write functions must succeed on SQLAlchemy-created tables
    with mem_engine.begin() as conn:
        binding = create_project(conn, "p-sa-1", "alice", "SQLAlchemy Test Project")
        assert binding.project_id == "p-sa-1"
        assert binding.revision == 1

        add_project_member(conn, "p-sa-1", "bob", role="editor")

    # 2. Verify ORM read access
    SessionMaker = sessionmaker(bind=mem_engine)
    session = SessionMaker()
    try:
        proj = session.query(Project).filter_by(id="p-sa-1").first()
        assert proj is not None
        assert proj.name == "SQLAlchemy Test Project"
        assert proj.owner == "alice"
        assert proj.created_at is not None
        assert proj.updated_at is not None

        bob = session.query(ProjectMember).filter_by(project_id="p-sa-1", user_id="bob").first()
        assert bob is not None
        assert bob.role == "editor"
        assert bob.created_at is not None
        assert bob.updated_at is not None
    finally:
        session.close()


def test_f02_readonly_connection_does_not_execute_ddl(tmp_path):
    """F-02: verify_project_membership and session_project_id must not execute DDL."""
    db_file = tmp_path / "readonly_test.db"
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA foreign_keys = ON")
    ensure_project_tables(conn)
    create_project(conn, "p-ro", "alice", "Readonly Test Project")
    conn.commit()
    conn.close()

    # Open read-only connection
    ro_conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        # Queries must succeed without attempting DDL write
        binding = verify_project_membership(ro_conn, "alice", "p-ro")
        assert binding.project_id == "p-ro"
        assert session_project_id(ro_conn, "nonexistent-sess") is None
    finally:
        ro_conn.close()

    # Absent schema must fail closed without attempting DDL
    empty_db = tmp_path / "empty.db"
    empty_db.touch()
    empty_conn = sqlite3.connect(f"file:{empty_db}?mode=ro", uri=True)
    try:
        with pytest.raises(Conflict, match="Unknown project or missing membership binding"):
            verify_project_membership(empty_conn, "alice", "p-ro")
        assert session_project_id(empty_conn, "any-sess") is None
    finally:
        empty_conn.close()


def test_f03_session_deletion_cascades_session_projects():
    """F-03: session_projects foreign key cascades on session deletion."""
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, name TEXT, owner TEXT)")
    ensure_project_tables(conn)

    create_project(conn, "proj-alpha", "alice", "Alpha Project")
    create_project(conn, "proj-beta", "bob", "Beta Project")

    # Alice creates session-1 and binds to proj-alpha
    conn.execute("INSERT INTO sessions (id, name, owner) VALUES (?,?,?)", ("session-1", "Alice Chat", "alice"))
    bind_session_project(conn, "session-1", "proj-alpha", "alice")
    assert session_project_id(conn, "session-1") == "proj-alpha"

    # Alice deletes session-1 from sessions
    conn.execute("DELETE FROM sessions WHERE id = ?", ("session-1",))
    conn.commit()

    # Row must be cascaded and deleted from session_projects
    orphaned = conn.execute("SELECT * FROM session_projects WHERE session_id = ?", ("session-1",)).fetchone()
    assert orphaned is None

    # Bob creates a new session with the recycled ID and binds to proj-beta
    conn.execute("INSERT INTO sessions (id, name, owner) VALUES (?,?,?)", ("session-1", "Bob Chat", "bob"))
    bind_session_project(conn, "session-1", "proj-beta", "bob")
    assert session_project_id(conn, "session-1") == "proj-beta"
    conn.close()


def test_f04_source_resolution_without_metadata_enforces_bound_project(project_db):
    """F-04: resolve_source must enforce project checks even when message metadata omits project_id."""
    create_project(project_db, "proj-sec", "alice", "Secure Project")
    project_db.execute("INSERT INTO sessions VALUES ('s-sec', 'Secure', 'http://test', 'm', 'alice')")
    bind_session_project(project_db, "s-sec", "proj-sec", "alice")

    # Message WITHOUT project_id in metadata
    project_db.execute(
        "INSERT INTO chat_messages VALUES ('msg-unmarked', 's-sec', 'user', 'Confidential project data', ?)",
        (json.dumps({"trusted": True}),),
    )

    # Caller with NO project authority must be denied access
    auth_unscoped = RequestAuthority.empty(owner="alice", session_id="s-sec", project_id=None)
    with pytest.raises(DurabilityConflict, match="Persisted project source has no authoritative membership binding"):
        resolve_source(project_db, auth_unscoped, "msg-unmarked")

    # Caller with correct project authority is granted access
    auth_scoped = RequestAuthority.empty(owner="alice", session_id="s-sec", project_id="proj-sec")
    resolved = resolve_source(project_db, auth_scoped, "msg-unmarked")
    assert resolved.body == "Confidential project data"

    # Revoking membership denies access even with project_id in authority
    revoke_project_member(project_db, "proj-sec", "alice")
    with pytest.raises(DurabilityConflict, match="Project membership has been revoked"):
        resolve_source(project_db, auth_scoped, "msg-unmarked")


def test_f06_projects_revision_advancement(project_db):
    """F-06: projects.revision advances monotonically on mutations."""
    binding = create_project(project_db, "p-rev", "alice", "Revision Test")
    assert binding.revision == 1

    add_project_member(project_db, "p-rev", "bob", role="member")
    (rev1,) = project_db.execute("SELECT revision FROM projects WHERE id=?", ("p-rev",)).fetchone()
    assert rev1 == 2

    revoke_project_member(project_db, "p-rev", "bob")
    (rev2,) = project_db.execute("SELECT revision FROM projects WHERE id=?", ("p-rev",)).fetchone()
    assert rev2 == 3

    project_db.execute("INSERT INTO sessions VALUES ('s-rev', 'Rev Sess', 'http://test', 'm', 'alice')")
    bind_session_project(project_db, "s-rev", "p-rev", "alice")
    (rev3,) = project_db.execute("SELECT revision FROM projects WHERE id=?", ("p-rev",)).fetchone()
    assert rev3 == 4

    verified = verify_project_membership(project_db, "alice", "p-rev", session_id="s-rev")
    assert verified.revision == 4


def test_legacy_session_project_schema_upgrade_preserves_live_bindings(tmp_path):
    db_path = tmp_path / "legacy-projects.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
        CREATE TABLE sessions(id TEXT PRIMARY KEY, owner TEXT);
        CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, owner TEXT, revision INTEGER,
                              created_at TEXT, updated_at TEXT);
        CREATE TABLE session_projects(session_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            assigned_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO sessions VALUES ('live', 'alice');
        INSERT INTO projects VALUES ('p', 'P', 'alice', 1, 'old', 'old');
        INSERT INTO session_projects VALUES ('live', 'p', 'alice', 'old', 'old');
        INSERT INTO session_projects VALUES ('orphan', 'p', 'alice', 'old', 'old');
    """)
    ensure_project_tables(conn)
    ensure_project_tables(conn)
    assert session_project_id(conn, "live") == "p"
    assert session_project_id(conn, "orphan") is None
    assert any(row[2] == "sessions" and row[3] == "session_id" and row[6] == "CASCADE"
               for row in conn.execute("PRAGMA foreign_key_list(session_projects)"))
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.execute("DELETE FROM sessions WHERE id='live'")
    assert session_project_id(conn, "live") is None
    conn.close()


def test_project_and_session_timestamp_ddl_compiles_for_postgresql():
    from sqlalchemy.schema import CreateTable
    from sqlalchemy.dialects import postgresql
    from core.database import Project, Session as DbSession

    for model in (Project, DbSession):
        ddl = str(CreateTable(model.__table__).compile(dialect=postgresql.dialect()))
        assert "CURRENT_TIMESTAMP AT TIME ZONE 'UTC'" in ddl
        assert "strftime" not in ddl
