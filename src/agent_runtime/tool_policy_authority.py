"""Authoritative SQLite-backed tool policy state and revocation fencing.

Implements the single authoritative source of truth for qualified native tool
policy, administrative policy epochs, and transactional Gate08 producer-start
fencing.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Optional

from src.agent_runtime.runtime_hooks import ToolAuthorizationRevokedError

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%fZ")


class ToolPolicyError(Exception):
    """Base error for tool policy authority violations."""


class ToolPolicyMigrationError(ToolPolicyError):
    """Raised when cutover migration from legacy settings fails closed."""


@dataclass(frozen=True)
class ToolPolicyRecord:
    tool_name: str
    is_disabled: bool
    policy_epoch: int
    global_policy_epoch: int
    disabled_at: Optional[str] = None
    disabled_by: Optional[str] = None
    updated_at: Optional[str] = None


_DDL = (
    """CREATE TABLE main.tool_policy_state (
        tool_name VARCHAR(128) PRIMARY KEY,
        is_disabled INTEGER NOT NULL DEFAULT 0,
        policy_epoch INTEGER NOT NULL DEFAULT 1,
        disabled_at DATETIME,
        disabled_by VARCHAR(128),
        updated_at DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )""",
    """CREATE TABLE main.system_policy_metadata (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        global_policy_epoch INTEGER NOT NULL DEFAULT 1,
        migration_version INTEGER NOT NULL DEFAULT 0,
        updated_at DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )""",
    """INSERT INTO main.system_policy_metadata (id, global_policy_epoch, migration_version)
       VALUES (1, 1, 0)""",
)


def _get_raw_connection(conn: Any) -> Any:
    """Unwrap SQLAlchemy Connection or session down to driver connection if needed."""
    if hasattr(conn, "driver_connection"):
        return conn.driver_connection
    if hasattr(conn, "connection"):
        inner = conn.connection
        if hasattr(inner, "driver_connection"):
            return inner.driver_connection
        return inner
    return conn


def _policy_rows(raw: sqlite3.Connection, *, migrating: bool = False):
    """Read and validate one consistent policy snapshot without repairs or defaults."""
    try:
        rows = raw.execute("""
            SELECT metadata.global_policy_epoch, metadata.migration_version,
                   policy.tool_name, policy.is_disabled, policy.policy_epoch,
                   policy.disabled_at, policy.disabled_by, policy.updated_at
            FROM main.system_policy_metadata AS metadata
            LEFT JOIN main.tool_policy_state AS policy ON 1 = 1
            WHERE metadata.id = 1 ORDER BY policy.tool_name
        """).fetchall()
    except sqlite3.Error:
        raise ToolPolicyError("Authoritative tool policy is unavailable") from None
    if not rows:
        raise ToolPolicyError("Authoritative tool policy metadata is unavailable")
    epoch, version = rows[0][:2]
    if type(epoch) is not int or epoch < 1 or type(version) is not int:
        raise ToolPolicyError("Invalid authoritative tool policy metadata")
    if migrating and version == 0 and epoch == 1 and len(rows) == 1 and rows[0][2] is None:
        return epoch, version, {}
    if version != 1:
        raise ToolPolicyError("Authoritative tool policy migration is incomplete or unsupported")

    records = {}
    for _, _, name, disabled, tool_epoch, at, actor, updated in rows:
        if (not isinstance(name, str) or not name or name in records
                or type(disabled) is not int or disabled not in (0, 1)
                or type(tool_epoch) is not int or not 1 <= tool_epoch <= epoch):
            raise ToolPolicyError("Invalid authoritative tool policy record")
        records[name] = ToolPolicyRecord(name, bool(disabled), tool_epoch, epoch, at, actor, updated)
    if "create_document" not in records:
        raise ToolPolicyError("Qualified native tool policy record is unavailable")
    return epoch, version, records


def get_global_policy_epoch(conn: Any) -> int:
    """Read the committed administrative epoch, or fail closed."""
    epoch, _, _ = _policy_rows(_get_raw_connection(conn))
    return epoch


def get_tool_policy_record(conn: Any, tool_name: str) -> ToolPolicyRecord:
    """Read policy in the caller's snapshot. Only legacy names are sparse."""
    epoch, _, records = _policy_rows(_get_raw_connection(conn))
    return records.get(tool_name, ToolPolicyRecord(tool_name, False, 1, epoch))


def list_disabled_tools_in_db(conn: Any) -> list[str]:
    """Return the disabled list from completed SQLite authority only."""
    if hasattr(conn, "raw_connection"):
        with closing(conn.raw_connection()) as raw_conn:
            return list_disabled_tools_in_db(raw_conn)
    _, _, records = _policy_rows(_get_raw_connection(conn))
    return [name for name, record in records.items() if record.is_disabled]


def disable_tool_in_db(conn: Any, tool_name: str, *, disabled_by: str = "admin") -> int:
    """Administratively disable a tool, advancing the policy epoch atomically."""
    if hasattr(conn, "raw_connection"):
        with closing(conn.raw_connection()) as raw_conn:
            res = disable_tool_in_db(raw_conn, tool_name, disabled_by=disabled_by)
            raw_conn.commit()
            return res
    raw = _get_raw_connection(conn)
    if not raw.in_transaction:
        raw.execute("BEGIN IMMEDIATE")
    _policy_rows(raw)
    now = _now_iso()
    raw.execute(
        """UPDATE main.system_policy_metadata
           SET global_policy_epoch = global_policy_epoch + 1, updated_at = ?
           WHERE id = 1""",
        (now,),
    )
    new_epoch = get_global_policy_epoch(raw)
    raw.execute(
        """INSERT INTO main.tool_policy_state (tool_name, is_disabled, policy_epoch, disabled_at, disabled_by, updated_at)
           VALUES (?, 1, ?, ?, ?, ?)
           ON CONFLICT(tool_name) DO UPDATE SET
               is_disabled = 1,
               policy_epoch = excluded.policy_epoch,
               disabled_at = excluded.disabled_at,
               disabled_by = excluded.disabled_by,
               updated_at = excluded.updated_at""",
        (tool_name, new_epoch, now, disabled_by, now),
    )
    return new_epoch


def enable_tool_in_db(conn: Any, tool_name: str, *, enabled_by: str = "admin") -> int:
    """Administratively re-enable a tool, advancing the policy epoch atomically."""
    if hasattr(conn, "raw_connection"):
        with closing(conn.raw_connection()) as raw_conn:
            res = enable_tool_in_db(raw_conn, tool_name, enabled_by=enabled_by)
            raw_conn.commit()
            return res
    raw = _get_raw_connection(conn)
    if not raw.in_transaction:
        raw.execute("BEGIN IMMEDIATE")
    _policy_rows(raw)
    now = _now_iso()
    raw.execute(
        """UPDATE main.system_policy_metadata
           SET global_policy_epoch = global_policy_epoch + 1, updated_at = ?
           WHERE id = 1""",
        (now,),
    )
    new_epoch = get_global_policy_epoch(raw)
    raw.execute(
        """INSERT INTO main.tool_policy_state (tool_name, is_disabled, policy_epoch, disabled_at, disabled_by, updated_at)
           VALUES (?, 0, ?, NULL, ?, ?)
           ON CONFLICT(tool_name) DO UPDATE SET
               is_disabled = 0,
               policy_epoch = excluded.policy_epoch,
               disabled_at = NULL,
               disabled_by = excluded.disabled_by,
               updated_at = excluded.updated_at""",
        (tool_name, new_epoch, enabled_by, now),
    )
    return new_epoch


def set_tool_policy_state(
    conn: Any,
    tool_name: str,
    *,
    disabled: bool,
    updated_by: str = "admin",
) -> int:
    """Convenience helper to set tool policy state."""
    if disabled:
        return disable_tool_in_db(conn, tool_name, disabled_by=updated_by)
    return enable_tool_in_db(conn, tool_name, enabled_by=updated_by)


disable_tool_in_authority = disable_tool_in_db
enable_tool_in_authority = enable_tool_in_db
list_disabled_tools_from_authority = list_disabled_tools_in_db


def set_disabled_tools_in_db(
    conn: Any,
    disabled_tools: Iterable[str],
    *,
    disabled_by: str = "admin",
) -> int:
    """Atomic batch update of disabled tools list, advancing epoch monotonically."""
    raw = _get_raw_connection(conn)
    if not raw.in_transaction:
        raw.execute("BEGIN IMMEDIATE")
    _policy_rows(raw)
    now = _now_iso()
    target_disabled = set(disabled_tools)

    raw.execute(
        """UPDATE main.system_policy_metadata
           SET global_policy_epoch = global_policy_epoch + 1, updated_at = ?
           WHERE id = 1""",
        (now,),
    )
    new_epoch = get_global_policy_epoch(raw)

    cursor = raw.execute("SELECT tool_name, is_disabled FROM main.tool_policy_state")
    existing = {row[0]: bool(row[1]) for row in cursor.fetchall()}

    for tool_name, was_disabled in existing.items():
        if was_disabled and tool_name not in target_disabled:
            raw.execute(
                """UPDATE main.tool_policy_state
                   SET is_disabled = 0, policy_epoch = ?, disabled_at = NULL, disabled_by = ?, updated_at = ?
                   WHERE tool_name = ?""",
                (new_epoch, disabled_by, now, tool_name),
            )

    for tool_name in target_disabled:
        raw.execute(
            """INSERT INTO main.tool_policy_state (tool_name, is_disabled, policy_epoch, disabled_at, disabled_by, updated_at)
               VALUES (?, 1, ?, ?, ?, ?)
               ON CONFLICT(tool_name) DO UPDATE SET
                   is_disabled = 1,
                   policy_epoch = excluded.policy_epoch,
                   disabled_at = excluded.disabled_at,
                   disabled_by = excluded.disabled_by,
                   updated_at = excluded.updated_at""",
            (tool_name, new_epoch, now, disabled_by, now),
        )

    return new_epoch


def check_tool_authorization_fence(
    conn: Any,
    tool_name: str,
    *,
    expected_epoch: Optional[int] = None,
    expected_version: Optional[int] = None,
    expected_revision: str | None = None,
) -> ToolPolicyRecord:
    """Evaluate the definitive Gate08 administrative revocation fence inside SQLite.

    Must be invoked while holding the active SQLite transaction write boundary
    (BEGIN IMMEDIATE) immediately before staging protected native writes.
    """
    try:
        record = get_tool_policy_record(conn, tool_name)
    except ToolPolicyError:
        raise ToolAuthorizationRevokedError(
            tool_name, expected_epoch, None, reason="authoritative tool policy is unavailable",
        ) from None
    if record.is_disabled:
        raise ToolAuthorizationRevokedError(
            tool_name=tool_name,
            expected_epoch=expected_epoch or record.policy_epoch,
            current_epoch=record.global_policy_epoch,
            reason="administratively disabled in authoritative SQLite policy",
        )
    if expected_epoch is not None and expected_epoch != record.global_policy_epoch:
        raise ToolAuthorizationRevokedError(
            tool_name=tool_name,
            expected_epoch=expected_epoch,
            current_epoch=record.global_policy_epoch,
            reason="policy epoch invalidated by administrative mutation",
        )
    if expected_version is not None or expected_revision is not None:
        from src.tool_capabilities import qualified_native_capability
        qualified = qualified_native_capability(tool_name)
        if (qualified is None
                or (expected_version is not None and qualified.execution_version != expected_version)
                or (expected_revision is not None and qualified.material_revision != expected_revision)):
            raise ToolAuthorizationRevokedError(
                tool_name=tool_name,
                expected_epoch=expected_epoch or record.global_policy_epoch,
                current_epoch=record.global_policy_epoch,
                reason=f"material execution version mismatch (expected {expected_version}, got {getattr(qualified, 'execution_version', None)})",
            )
    return record


def _settings_document(path: Path) -> dict:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ToolPolicyMigrationError("Unable to read legacy tool policy settings") from None
    if not isinstance(settings, dict):
        raise ToolPolicyMigrationError("Legacy settings must be a JSON object")
    return settings


def initialize_tool_policy(conn: Any, *, settings_path: Path | str | None = None) -> bool:
    """Initialize and migrate once in a single owned SQLite writer transaction."""
    if hasattr(conn, "raw_connection"):
        try:
            with closing(conn.raw_connection()) as raw_conn:
                return initialize_tool_policy(raw_conn, settings_path=settings_path)
        except ToolPolicyError:
            raise
        except Exception:
            raise ToolPolicyMigrationError("Unable to initialize authoritative tool policy") from None
    from src.settings import SETTINGS_FILE

    raw = _get_raw_connection(conn)
    if raw.in_transaction:
        raise ToolPolicyMigrationError("Tool policy initialization requires an idle connection")
    try:
        raw.execute("BEGIN IMMEDIATE")
        tables = raw.execute("""
            SELECT name FROM main.sqlite_master WHERE type = 'table'
                AND name IN ('tool_policy_state', 'system_policy_metadata')
        """).fetchall()
        if not tables:
            for statement in _DDL:
                raw.execute(statement)
        elif len(tables) != 2:
            raise ToolPolicyMigrationError("Tool policy schema is incomplete")

        _, version, _ = _policy_rows(raw, migrating=True)
        if version == 1:
            raw.commit()
            return False
        disabled_tools = _settings_document(Path(settings_path if settings_path is not None else SETTINGS_FILE)).get(
            "disabled_tools", [],
        )
        if not isinstance(disabled_tools, list) or any(
            not isinstance(name, str) or not name for name in disabled_tools
        ):
            raise ToolPolicyMigrationError("Legacy disabled_tools must be a list of tool names")
        disabled_names = set(disabled_tools)
        for name in sorted(disabled_names | {"create_document"}):
            disabled = name in disabled_names
            now = _now_iso() if disabled else None
            raw.execute("""
                INSERT INTO main.tool_policy_state (tool_name, is_disabled, policy_epoch, disabled_at, disabled_by)
                VALUES (?, ?, 1, ?, ?)
            """, (name, int(disabled), now, "legacy_settings_migration" if disabled else None))
        raw.execute("""
            UPDATE main.system_policy_metadata SET migration_version = 1, updated_at = ? WHERE id = 1
        """, (_now_iso(),))
        _policy_rows(raw)
        raw.commit()
        return True
    except BaseException as exc:
        if raw.in_transaction:
            raw.rollback()
        if isinstance(exc, sqlite3.Error):
            raise ToolPolicyMigrationError("Unable to initialize authoritative tool policy") from None
        raise


def migrate_tool_policy_from_settings(conn: Any, settings_path: Path | str | None = None) -> bool:
    return initialize_tool_policy(conn, settings_path=settings_path)


def project_tool_policy_to_settings(
    source: Any,
    settings_path: Optional[Path | str] = None,
) -> None:
    """Downstream non-authoritative projection of disabled tools back to settings.json."""
    if hasattr(source, "raw_connection"):
        try:
            with closing(source.raw_connection()) as conn:
                project_tool_policy_to_settings(conn, settings_path)
        except Exception:
            logger.warning("Downstream tool policy projection to settings.json failed")
        return

    from src.settings import SETTINGS_FILE, _invalidate_caches
    from core.atomic_io import atomic_write_json

    path = Path(settings_path if settings_path is not None else SETTINGS_FILE)
    raw = _get_raw_connection(source)
    if raw.in_transaction:
        logger.warning("Downstream tool policy projection requires an idle connection")
        return
    try:
        raw.execute("BEGIN IMMEDIATE")
        settings = _settings_document(path)
        settings["disabled_tools"] = list_disabled_tools_in_db(raw)
        atomic_write_json(str(path), settings)
        _invalidate_caches()
    except (ToolPolicyError, OSError, sqlite3.Error, ValueError):
        logger.warning("Downstream tool policy projection to settings.json failed")
    finally:
        if raw.in_transaction:
            raw.rollback()
