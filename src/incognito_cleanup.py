"""Cohesive, owner-scoped, concurrency-safe cleanup for explicit incognito sessions.

Security and data-integrity invariants:
1. Incognito state is strictly explicit persisted metadata (`Session.is_incognito`),
   NEVER inferred from display names like `"Nobody"` or `"Incognito"`.
2. Non-startup cleanup is strictly owner-scoped (fail-closed when owner is empty
   and single-user mode is disabled).
3. Active streams (`src.agent_runs.foreground_http_streams`, the registry the chat
   route records foreground streams in), active agent runs
   (`src.agent_runs.is_active`), explicitly protected `active_incognito_id`,
   `is_important` sessions, and recently active sessions are never deleted.
4. All database mutations for a batch execute inside a single transaction under a
   process-local cleanup lock (eliminating nested SQLite write-lock contention),
   with bounded candidate sets and post-commit image file unlinking for
   retry-safe idempotency.
5. Audit logs record only operation counts and modes; no chat content, titles,
   or header credentials are ever logged.
6. Compatible with Harness V2's `session_manager._session_deleted(owner, sid)`
   observer hook when present, and does not introduce a competing account-level
   deletion mechanism (account deletion/username reuse remains Agent D's scope).
"""

from __future__ import annotations

from datetime import timedelta
import logging
from pathlib import Path
import threading
from typing import Any, Collection

from sqlalchemy import delete, func, inspect as sa_inspect

from core.database import (
    BackgroundToolJob as DbBackgroundToolJob,
    ChatMessage as DbChatMessage,
    CrewMember as DbCrewMember,
    Document as DbDocument,
    Memory as DbMemory,
    ScheduledTask as DbScheduledTask,
    Session as DbSession,
    SessionLocal,
    UserTool as DbUserTool,
    utcnow_naive,
)
from src.session_actions import is_session_recently_active
from src.session_image_cleanup import (
    collect_session_image_files_for_cleanup,
    unlink_confined_image_files,
)

logger = logging.getLogger(__name__)

_CLEANUP_LOCK = threading.Lock()
DEFAULT_CLEANUP_BATCH_LIMIT = 50
DEFAULT_GRACE_MINUTES = 10


def is_session_live(
    session_id: str,
    *,
    active_streams: Collection[str] | None = None,
    active_incognito_id: str = "",
) -> bool:
    """Return True if a session has an active stream, active agent run, or explicit hold."""
    if not session_id:
        return False
    if active_incognito_id and session_id == active_incognito_id:
        return True
    if active_streams is not None:
        if session_id in active_streams:
            return True
    else:
        try:
            from src import agent_runs
            if session_id in agent_runs.foreground_http_streams:
                return True
        except Exception:
            pass
    try:
        from src import agent_runs
        if agent_runs.is_active(session_id):
            return True
    except Exception:
        pass
    return False


def delete_session_rows_in_tx(
    db,
    rows: list[Any],
    *,
    delete_images: bool = True,
    require_incognito: bool = False,
) -> tuple[list[tuple[str, str | None]], list[Path]]:
    """Delete pre-selected session rows inside the caller's open DB transaction.

    Returns `(deleted_pairs, files_to_unlink)` where `deleted_pairs` is a list
    of `(session_id, owner)` for rows actually deleted in the DB (safe under
    concurrent delete races) and `files_to_unlink` are confined generated image
    paths to unlink ONLY AFTER `db.commit()` succeeds.
    """
    deleted_pairs: list[tuple[str, str | None]] = []
    files_to_unlink: list[Path] = []
    existing_tables: set[str] | None = None
    try:
        bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
        if bind is not None:
            existing_tables = set(sa_inspect(bind).get_table_names())
    except Exception:
        existing_tables = None

    def _has_table(table_name: str) -> bool:
        return existing_tables is None or table_name in existing_tables

    for row in rows:
        sid = row.id
        row_owner = getattr(row, "owner", None)

        # Conditional delete protects against concurrent races / stale snapshots.
        where_clauses = [DbSession.id == sid]
        if row_owner is None:
            where_clauses.append(DbSession.owner.is_(None))
        else:
            where_clauses.append(DbSession.owner == row_owner)
        if require_incognito:
            where_clauses.append(DbSession.is_incognito == True)

        # Verify row still matches invariants before modifying child records.
        current = db.query(DbSession.id).filter(*where_clauses).first()
        if current is None:
            continue

        if delete_images:
            files_to_unlink.extend(
                collect_session_image_files_for_cleanup(
                    db,
                    sid,
                    expected_owner=row_owner,
                )
            )
        else:
            from src.session_image_cleanup import preserve_session_images
            preserve_session_images(sid, db=db)

        for ref_model in (DbDocument, DbUserTool, DbCrewMember, DbScheduledTask, DbMemory):
            if _has_table(ref_model.__tablename__):
                db.query(ref_model).filter(ref_model.session_id == sid).update(
                    {ref_model.session_id: None}, synchronize_session=False
                )
        if _has_table(DbBackgroundToolJob.__tablename__):
            db.query(DbBackgroundToolJob).filter(
                DbBackgroundToolJob.session_id == sid
            ).delete(synchronize_session=False)
        if _has_table(DbChatMessage.__tablename__):
            db.query(DbChatMessage).filter(DbChatMessage.session_id == sid).delete(
                synchronize_session=False
            )
        res = db.execute(delete(DbSession).where(*where_clauses))
        if getattr(res, "rowcount", 1):
            deleted_pairs.append((sid, row_owner))

    return deleted_pairs, files_to_unlink


def finalize_deleted_sessions(
    deleted_pairs: list[tuple[str, str | None]],
    files_to_unlink: list[Path],
    *,
    session_manager=None,
) -> int:
    """Post-commit cache eviction, Harness V2 observer notice, and image unlinking."""
    if session_manager is not None:
        sessions_map = getattr(session_manager, "sessions", None)
        notify = getattr(session_manager, "_session_deleted", None)
        for sid, owner in deleted_pairs:
            if isinstance(sessions_map, dict):
                sessions_map.pop(sid, None)
            if callable(notify):
                try:
                    notify(owner, sid)
                except Exception:
                    pass
    return unlink_confined_image_files(files_to_unlink)


def purge_incognito_sessions(
    *,
    owner: str | None = None,
    single_user_mode: bool = False,
    startup_mode: bool = False,
    active_incognito_id: str = "",
    session_manager=None,
    session_factory=None,
    limit: int = DEFAULT_CLEANUP_BATCH_LIMIT,
    grace_minutes: int = DEFAULT_GRACE_MINUTES,
    active_streams: Collection[str] | None = None,
    delete_images: bool = True,
    now=None,
) -> dict[str, int]:
    """Purge eligible explicitly-marked incognito sessions safely.

    Returns `{deleted, skipped_active, deleted_images}`.
    """
    result = {"deleted": 0, "skipped_active": 0, "deleted_images": 0}
    if limit < 1:
        return result

    clean_owner = (owner or "").strip() or None
    if not startup_mode and clean_owner is None and not single_user_mode:
        # Fail closed: never sweep across named users when owner context is absent.
        return result

    factory = session_factory if session_factory is not None else SessionLocal
    cleanup_now = now if now is not None else utcnow_naive()
    grace = timedelta(minutes=max(0, int(grace_minutes)))

    with _CLEANUP_LOCK:
        db = factory()
        deleted_pairs: list[tuple[str, str | None]] = []
        files_to_unlink: list[Path] = []
        try:
            q = db.query(DbSession).filter(DbSession.is_incognito == True)
            if not startup_mode:
                if clean_owner is not None:
                    q = q.filter(func.lower(func.trim(DbSession.owner)) == clean_owner.lower())
                else:
                    # Single-user mode only cleans unowned sessions, never named users.
                    q = q.filter(DbSession.owner.is_(None))
            candidates = (
                q.order_by(DbSession.created_at.asc())
                .limit(int(limit))
                .all()
            )

            eligible = []
            for row in candidates:
                if getattr(row, "is_important", False):
                    result["skipped_active"] += 1
                    continue
                if is_session_live(
                    row.id,
                    active_streams=active_streams,
                    active_incognito_id=active_incognito_id,
                ):
                    result["skipped_active"] += 1
                    continue
                if not startup_mode and is_session_recently_active(row, now=cleanup_now, grace=grace):
                    result["skipped_active"] += 1
                    continue
                eligible.append(row)

            if eligible:
                deleted_pairs, files_to_unlink = delete_session_rows_in_tx(
                    db,
                    eligible,
                    delete_images=delete_images,
                    require_incognito=True,
                )
                db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    if deleted_pairs:
        unlinked = finalize_deleted_sessions(
            deleted_pairs,
            files_to_unlink,
            session_manager=session_manager,
        )
        result["deleted"] = len(deleted_pairs)
        result["deleted_images"] = unlinked
        logger.info(
            "incognito_cleanup: mode=%s owner_scoped=%s deleted_sessions=%d skipped_active=%d deleted_images=%d",
            "startup" if startup_mode else "lazy",
            not startup_mode,
            result["deleted"],
            result["skipped_active"],
            result["deleted_images"],
        )

    return result
