"""Authoritative project membership and session binding.

Enforces trusted project membership validation, session-to-project association,
membership revision, and cross-project isolation. Never infers project authority
from model output or client-supplied labels.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import sqlite3
from typing import Any
from uuid import uuid4


class ProjectAuthorityError(Exception):
    """Base error for project authority violations."""
    pass


class Conflict(ProjectAuthorityError):
    """Conflict error for project membership and authority."""
    pass


@dataclass(frozen=True)
class ProjectBinding:
    """Authoritative project binding verified against database state."""
    project_id: str
    owner: str
    user_id: str
    role: str
    revision: int
    session_id: str | None = None


_DDL = (
    """CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        owner TEXT NOT NULL CHECK(length(owner)>0),
        revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )""",
    """CREATE TABLE IF NOT EXISTS project_members (
        id TEXT PRIMARY KEY NOT NULL,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL CHECK(length(user_id)>0),
        role TEXT NOT NULL DEFAULT 'member',
        is_revoked INTEGER NOT NULL DEFAULT 0 CHECK(is_revoked IN (0,1)),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        UNIQUE(project_id, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS session_projects (
        session_id TEXT PRIMARY KEY NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        assigned_by TEXT NOT NULL CHECK(length(assigned_by)>0),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )""",
    """CREATE INDEX IF NOT EXISTS ix_project_members_user ON project_members(user_id)""",
    """CREATE INDEX IF NOT EXISTS ix_session_projects_project ON session_projects(project_id)""",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _get_connection(conn: Any) -> sqlite3.Connection:
    if hasattr(conn, "driver_connection"):
        return conn.driver_connection
    if hasattr(conn, "raw_connection"):
        raw = conn.raw_connection()
        return getattr(raw, "driver_connection", raw)
    if hasattr(conn, "connection") and hasattr(conn.connection, "cursor"):
        return getattr(conn, "driver_connection", conn.connection)
    return conn


def ensure_project_tables(conn: Any) -> None:
    """Create project tables and upgrade legacy session bindings atomically."""
    raw = _get_connection(conn)
    for statement in _DDL:
        raw.execute(statement)
    session_fk = raw.execute("PRAGMA foreign_key_list(session_projects)").fetchall()
    if any(row[2] == "sessions" and row[3] == "session_id"
           and row[4] == "id" and row[6].upper() == "CASCADE" for row in session_fk):
        return
    columns = {row[1] for row in raw.execute("PRAGMA table_info(session_projects)")}
    if columns != {"session_id", "project_id", "assigned_by", "created_at", "updated_at"}:
        raise Conflict("Legacy session-project schema requires manual inspection")
    raw.execute("SAVEPOINT session_project_fk_upgrade")
    try:
        raw.execute(_DDL[2].replace("IF NOT EXISTS ", "").replace(
            "session_projects", "session_projects_upgrade", 1))
        # A binding to a deleted session cannot be assigned to a later
        # incarnation with the same ID. Preserve only current references.
        raw.execute("""INSERT INTO session_projects_upgrade
            SELECT sp.session_id,sp.project_id,sp.assigned_by,sp.created_at,sp.updated_at
            FROM session_projects sp JOIN sessions s ON s.id=sp.session_id
            JOIN projects p ON p.id=sp.project_id""")
        raw.execute("DROP TABLE session_projects")
        raw.execute("ALTER TABLE session_projects_upgrade RENAME TO session_projects")
        raw.execute(_DDL[4])
        if raw.execute("PRAGMA foreign_key_check(session_projects)").fetchone():
            raise Conflict("Upgraded session-project bindings violate foreign keys")
        raw.execute("RELEASE SAVEPOINT session_project_fk_upgrade")
    except BaseException:
        raw.execute("ROLLBACK TO SAVEPOINT session_project_fk_upgrade")
        raw.execute("RELEASE SAVEPOINT session_project_fk_upgrade")
        raise


def create_project(conn: Any, project_id: str, owner: str, name: str) -> ProjectBinding:
    """Create a new project and add the owner as an active member."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("Invalid project_id")
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("Invalid owner")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Invalid project name")
    project_id = project_id.strip()
    owner = owner.strip().casefold()
    raw = _get_connection(conn)
    ensure_project_tables(raw)
    now = _now_iso()
    raw.execute(
        """INSERT INTO projects(id, name, owner, revision, created_at, updated_at)
           VALUES (?, ?, ?, 1, ?, ?)""",
        (project_id, name.strip(), owner, now, now),
    )
    raw.execute(
        """INSERT INTO project_members(id, project_id, user_id, role, is_revoked, created_at, updated_at)
           VALUES (?, ?, ?, 'owner', 0, ?, ?)""",
        (uuid4().hex, project_id, owner, now, now),
    )
    return ProjectBinding(project_id=project_id, owner=owner, user_id=owner, role="owner", revision=1)


def add_project_member(conn: Any, project_id: str, user_id: str, role: str = "member") -> None:
    """Add or re-activate a member in an existing project."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("Invalid project_id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("Invalid user_id")
    project_id = project_id.strip()
    user_id = user_id.strip().casefold()
    raw = _get_connection(conn)
    ensure_project_tables(raw)
    proj = raw.execute("SELECT id FROM projects WHERE id=?", (project_id,)).fetchone()
    if proj is None:
        raise Conflict("Unknown project")
    now = _now_iso()
    existing = raw.execute(
        "SELECT id FROM project_members WHERE project_id=? AND user_id=?",
        (project_id, user_id),
    ).fetchone()
    if existing:
        raw.execute(
            """UPDATE project_members SET role=?, is_revoked=0, updated_at=?
               WHERE project_id=? AND user_id=?""",
            (role, now, project_id, user_id),
        )
    else:
        raw.execute(
            """INSERT INTO project_members(id, project_id, user_id, role, is_revoked, created_at, updated_at)
               VALUES (?, ?, ?, ?, 0, ?, ?)""",
            (uuid4().hex, project_id, user_id, role, now, now),
        )
    raw.execute(
        "UPDATE projects SET revision = revision + 1, updated_at = ? WHERE id = ?",
        (now, project_id),
    )


def revoke_project_member(conn: Any, project_id: str, user_id: str) -> None:
    """Revoke a member's access to a project."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("Invalid project_id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("Invalid user_id")
    project_id = project_id.strip()
    user_id = user_id.strip().casefold()
    raw = _get_connection(conn)
    ensure_project_tables(raw)
    now = _now_iso()
    raw.execute(
        """UPDATE project_members SET is_revoked=1, updated_at=?
           WHERE project_id=? AND user_id=?""",
        (now, project_id, user_id),
    )
    raw.execute(
        "UPDATE projects SET revision = revision + 1, updated_at = ? WHERE id = ?",
        (now, project_id),
    )


def bind_session_project(conn: Any, session_id: str, project_id: str, assigned_by: str) -> None:
    """Associate a session with a project."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("Invalid session_id")
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("Invalid project_id")
    if not isinstance(assigned_by, str) or not assigned_by.strip():
        raise ValueError("Invalid assigned_by")
    session_id = session_id.strip()
    project_id = project_id.strip()
    assigned_by = assigned_by.strip().casefold()
    raw = _get_connection(conn)
    ensure_project_tables(raw)
    proj = raw.execute("SELECT id FROM projects WHERE id=?", (project_id,)).fetchone()
    if proj is None:
        raise Conflict("Unknown project")
    existing = raw.execute(
        "SELECT project_id FROM session_projects WHERE session_id=?",
        (session_id,),
    ).fetchone()
    if existing:
        if existing[0] != project_id:
            raise Conflict("Session already bound to a different project")
    else:
        now = _now_iso()
        raw.execute(
            """INSERT INTO session_projects(session_id, project_id, assigned_by, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (session_id, project_id, assigned_by, now, now),
        )
        raw.execute(
            "UPDATE projects SET revision = revision + 1, updated_at = ? WHERE id = ?",
            (now, project_id),
        )


def session_project_id(conn: Any, session_id: str) -> str | None:
    """Return the bound project_id for a session, or None."""
    if not session_id:
        return None
    raw = _get_connection(conn)
    try:
        row = raw.execute("SELECT project_id FROM session_projects WHERE session_id=?", (session_id,)).fetchone()
        return row[0] if row is not None else None
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return None
        raise


def verify_project_membership(
    conn: Any,
    user_id: str,
    project_id: str,
    session_id: str | None = None,
) -> ProjectBinding:
    """Verify authoritative project membership and session association.

    Fails closed if the project does not exist, if the user is not an active
    member or was revoked, or if the session is not associated with this project.
    Never executes DDL or schema migrations on query paths.
    """
    if not isinstance(user_id, str) or not user_id.strip():
        raise Conflict("Project membership requires valid user identity")
    if not isinstance(project_id, str) or not project_id.strip():
        raise Conflict("Project membership requires valid project identity")
    user_id = user_id.strip().casefold()
    project_id = project_id.strip()
    raw = _get_connection(conn)

    try:
        proj = raw.execute("SELECT id, owner, revision FROM projects WHERE id=?", (project_id,)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            raise Conflict("Unknown project or missing membership binding") from e
        raise

    if proj is None:
        raise Conflict("Unknown project or missing membership binding")
    p_id, p_owner, revision = proj

    try:
        member = raw.execute(
            "SELECT role, is_revoked FROM project_members WHERE project_id=? AND user_id=?",
            (project_id, user_id),
        ).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            raise Conflict("User is not a member of the project") from e
        raise

    if member is None:
        raise Conflict("User is not a member of the project")
    role, is_revoked = member
    if is_revoked:
        raise Conflict("Project membership has been revoked")

    if session_id is not None:
        try:
            sp = raw.execute(
                "SELECT project_id FROM session_projects WHERE session_id=?",
                (session_id,),
            ).fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e).lower():
                raise Conflict("Session is not associated with project") from e
            raise

        if sp is None:
            raise Conflict("Session is not associated with project")
        if sp[0] != project_id:
            raise Conflict("Session is bound to a different project")

    return ProjectBinding(
        project_id=project_id,
        owner=p_owner,
        user_id=user_id,
        role=role,
        revision=revision,
        session_id=session_id,
    )
