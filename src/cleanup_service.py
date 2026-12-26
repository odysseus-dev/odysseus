# src/cleanup_service.py
import logging
from datetime import datetime, timedelta, timezone
from typing import Tuple, Dict, Any, Optional

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    """Naive UTC for this module's DB-bound timestamps.

    Mirrors the naive DateTime columns these values are compared against,
    without the deprecated stdlib UTC-now call (removed in Python 3.14).
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CleanupConfig:
    """Configuration constants for cleanup operations."""
    ARCHIVE_AFTER_DAYS = 7
    DELETE_AFTER_DAYS = 14
    MIN_MESSAGES_TO_KEEP = 20
    PRESERVE_RECENT_COUNT = 10
    PROTECTED_KEYWORDS = ['important', 'remember', 'save this', 'keep', 'bookmark']
    ESTIMATED_MESSAGE_SIZE_BYTES = 512


def _apply_owner_filter(query, DbSession, owner: Optional[str]):
    """Apply owner filtering to a session query.

    SECURITY: strict — the previous OR predicate let one user's cleanup
    archive/delete every null-owner session, including ones that hadn't
    been migrated. Now: only rows owned by this user.
    """
    if owner is None:
        return query
    return query.filter(DbSession.owner == owner)


def _message_count_subquery(db, DbSession, DbChatMessage):
    """Count durable rows instead of trusting the derived session counter."""
    from sqlalchemy import func
    return db.query(func.count(DbChatMessage.id)).filter(
        DbChatMessage.session_id == DbSession.id
    ).correlate(DbSession).scalar_subquery()


def _recent_session_ids(db, DbSession, owner: Optional[str]) -> set:
    """Fetch the bounded set of recently created session IDs to preserve."""
    recent_q = db.query(DbSession.id).order_by(DbSession.created_at.desc())
    recent_q = _apply_owner_filter(recent_q, DbSession, owner)
    return {row[0] for row in recent_q.limit(CleanupConfig.PRESERVE_RECENT_COUNT).all()}


def _supports_delete_returning(db) -> bool:
    """Check if the current database backend and runtime version support DELETE ... RETURNING."""
    dialect = getattr(db.get_bind(), "dialect", None)
    if dialect is None:
        return False
    if dialect.name == "postgresql":
        return True
    if dialect.name == "sqlite":
        # SQLite added RETURNING support in 3.35.0 (March 2021).
        version = getattr(dialect, "server_version_info", None)
        if version is not None:
            return version >= (3, 35, 0)
        try:
            import sqlite3
            return sqlite3.sqlite_version_info >= (3, 35, 0)
        except Exception:
            return False
    return getattr(dialect, "delete_returning", False)


def delete_all_session_rows(db, session_model, session_manager):
    """Delete session rows and return exact pairs for the caller's post-commit listener."""
    if getattr(session_manager, "_on_session_deleted", None) is None or not _supports_delete_returning(db):
        db.query(session_model).delete()
        return ()
    from sqlalchemy import delete

    return db.execute(delete(session_model).returning(session_model.id, session_model.owner)).all()


def delete_selected_session_row(db, row, session_manager, notices):
    """Stage an existing row delete and capture its actual identity when subscribed."""
    if getattr(session_manager, "_on_session_deleted", None) is None or not _supports_delete_returning(db):
        db.delete(row)
        return True
    from sqlalchemy import delete

    model = type(row)
    deleted = db.execute(delete(model).where(
        model.id == row.id, model.owner == row.owner, model.created_at == row.created_at,
    ).returning(model.id, model.owner)).one_or_none()
    if deleted is None:
        return False
    notices.append(deleted)
    return True


async def archive_inactive_sessions(session_manager, owner: Optional[str] = None) -> int:
    """
    Archive sessions that haven't been accessed in the configured number of days.

    Args:
        session_manager: The session manager instance
        owner: If set, only archive this user's sessions

    Returns:
        Number of sessions archived
    """
    cutoff_date = _utcnow() - timedelta(days=CleanupConfig.ARCHIVE_AFTER_DAYS)
    archived_count = 0

    from src.database import SessionLocal, Session as DbSession
    db = SessionLocal()
    try:
        q = db.query(DbSession).filter(
            DbSession.last_accessed < cutoff_date,
            DbSession.archived == False
        )
        q = _apply_owner_filter(q, DbSession, owner)
        sessions_to_archive = q.all()

        for session in sessions_to_archive:
            session.archived = True
            session.updated_at = _utcnow()
            archived_count += 1

        if archived_count > 0:
            db.commit()
            logger.info(f"Archived {archived_count} inactive sessions")

    except Exception as e:
        logger.error(f"Error archiving sessions: {e}")
        db.rollback()
    finally:
        db.close()

    return archived_count

async def cleanup_old_sessions(session_manager, owner: Optional[str] = None) -> Tuple[int, float]:
    """
    Delete old sessions based on specific criteria.

    Args:
        session_manager: The session manager instance
        owner: If set, only clean up this user's sessions

    Returns:
        Tuple of (number of sessions deleted, space freed in MB)
    """
    cutoff_date = _utcnow() - timedelta(days=CleanupConfig.DELETE_AFTER_DAYS)
    deleted_count = 0
    space_freed = 0

    from src.database import SessionLocal, Session as DbSession, ChatMessage as DbChatMessage
    db = SessionLocal()
    try:
        recent_session_ids = _recent_session_ids(db, DbSession, owner)

        base_query = db.query(DbSession).filter(
            DbSession.archived == True,
            DbSession.last_accessed < cutoff_date,
            DbSession.is_important == False,
        )
        base_query = _apply_owner_filter(base_query, DbSession, owner)
        actual_count = _message_count_subquery(db, DbSession, DbChatMessage)
        candidate_sessions = base_query.add_columns(actual_count).all()
        sessions_to_delete = []
        message_counts = {}
        preserved_count = 0

        for session, message_count in candidate_sessions:
            if session.id in recent_session_ids:
                preserved_count += 1
                continue

            if message_count >= CleanupConfig.MIN_MESSAGES_TO_KEEP:
                preserved_count += 1
                continue

            session_name_lower = session.name.lower() if session.name else ""
            if any(keyword in session_name_lower for keyword in CleanupConfig.PROTECTED_KEYWORDS):
                preserved_count += 1
                continue

            sessions_to_delete.append(session)
            message_counts[session.id] = message_count

        session_ids = [session.id for session in sessions_to_delete]
        if session_ids:
            # Recheck the real count in the DELETE statement itself. A message
            # arriving after candidate selection must retain the protection.
            # Using RETURNING accurately identifies rows deleted by this cleanup,
            # avoiding misattributing space freed if another transaction independently
            # deleted a candidate row.
            from sqlalchemy import delete
            stmt = delete(DbSession).filter(
                DbSession.id.in_(session_ids),
                DbSession.archived == True,
                DbSession.last_accessed < cutoff_date,
                DbSession.is_important == False,
                actual_count < CleanupConfig.MIN_MESSAGES_TO_KEEP,
            )
            stmt = _apply_owner_filter(stmt, DbSession, owner)
            deleted_rows = ()
            if _supports_delete_returning(db):
                deleted_rows = db.execute(stmt.returning(DbSession.id, DbSession.owner)).all()
                deleted_ids = {row[0] for row in deleted_rows}
                deleted_count = len(deleted_ids)
                surviving_ids = {row[0] for row in db.query(DbSession.id).filter(
                    DbSession.id.in_(session_ids)
                ).all()}
                unaccounted_ids = set(session_ids) - surviving_ids - deleted_ids
                space_freed = sum(message_counts[sid] for sid in deleted_ids) * CleanupConfig.ESTIMATED_MESSAGE_SIZE_BYTES
            else:
                # Portable fallback for legacy SQLite (< 3.35.0) which lacks RETURNING syntax.
                res = db.execute(stmt)
                deleted_count = res.rowcount or 0
                surviving_ids = {row[0] for row in db.query(DbSession.id).filter(
                    DbSession.id.in_(session_ids)
                ).all()}
                deleted_ids = set(session_ids) - surviving_ids
                unaccounted_ids = set()
                if deleted_count == 0:
                    space_freed = 0
                elif len(deleted_ids) <= deleted_count:
                    space_freed = sum(message_counts[sid] for sid in deleted_ids) * CleanupConfig.ESTIMATED_MESSAGE_SIZE_BYTES
                else:
                    space_freed = sum(message_counts[sid] for sid in sorted(deleted_ids)[:deleted_count]) * CleanupConfig.ESTIMATED_MESSAGE_SIZE_BYTES
            db.commit()

            cache_evict_ids = deleted_ids | unaccounted_ids
            for session_id in cache_evict_ids:
                if session_id in session_manager.sessions:
                    del session_manager.sessions[session_id]
            if getattr(session_manager, "_on_session_deleted", None) is not None:
                for session_id, deleted_owner in deleted_rows:
                    session_manager._session_deleted(deleted_owner, session_id)

        if deleted_count > 0:
            space_freed_mb = space_freed / (1024 * 1024)
            logger.info(f"Deleted {deleted_count} old sessions, freeing approximately {space_freed_mb:.2f} MB")
            return deleted_count, space_freed_mb

    except Exception as e:
        logger.error(f"Error cleaning up old sessions: {e}")
        db.rollback()
    finally:
        db.close()

    return deleted_count, 0.0

async def get_cleanup_preview(owner: Optional[str] = None) -> Dict[str, Any]:
    """
    Get a preview of what would be cleaned up without making changes.

    Args:
        owner: If set, only preview this user's sessions

    Returns:
        Dictionary containing preview information
    """
    cutoff_archive = _utcnow() - timedelta(days=CleanupConfig.ARCHIVE_AFTER_DAYS)
    cutoff_delete = _utcnow() - timedelta(days=CleanupConfig.DELETE_AFTER_DAYS)

    sessions_to_archive = []
    sessions_to_delete = []
    estimated_space_freed = 0
    preserved_sessions = []

    from src.database import SessionLocal, Session as DbSession, ChatMessage as DbChatMessage
    db = SessionLocal()
    try:
        archive_q = db.query(DbSession).filter(
            DbSession.last_accessed < cutoff_archive,
            DbSession.archived == False
        )
        archive_q = _apply_owner_filter(archive_q, DbSession, owner)
        actual_count = _message_count_subquery(db, DbSession, DbChatMessage)
        archive_candidates = archive_q.add_columns(actual_count).all()

        for session, message_count in archive_candidates:
            sessions_to_archive.append({
                "id": session.id,
                "name": session.name,
                "last_accessed": session.last_accessed.isoformat() if session.last_accessed else "Unknown",
                "message_count": message_count
            })

        recent_session_ids = _recent_session_ids(db, DbSession, owner)

        base_query = db.query(DbSession).filter(
            DbSession.archived == True,
            DbSession.last_accessed < cutoff_delete,
            DbSession.is_important == False,
        )
        base_query = _apply_owner_filter(base_query, DbSession, owner)

        candidate_sessions = base_query.add_columns(actual_count).all()

        for session, message_count in candidate_sessions:
            if session.id in recent_session_ids:
                preserved_sessions.append({
                    "id": session.id,
                    "name": session.name,
                    "reason": f"part of last {CleanupConfig.PRESERVE_RECENT_COUNT} sessions",
                    "last_accessed": session.last_accessed.isoformat() if session.last_accessed else "Unknown",
                    "message_count": message_count
                })
                continue

            if message_count >= CleanupConfig.MIN_MESSAGES_TO_KEEP:
                preserved_sessions.append({
                    "id": session.id,
                    "name": session.name,
                    "reason": f"has {CleanupConfig.MIN_MESSAGES_TO_KEEP}+ messages",
                    "last_accessed": session.last_accessed.isoformat() if session.last_accessed else "Unknown",
                    "message_count": message_count
                })
                continue

            session_name_lower = session.name.lower() if session.name else ""
            matching_keywords = [keyword for keyword in CleanupConfig.PROTECTED_KEYWORDS if keyword in session_name_lower]
            if matching_keywords:
                preserved_sessions.append({
                    "id": session.id,
                    "name": session.name,
                    "reason": f"contains keyword: {matching_keywords[0]}",
                    "last_accessed": session.last_accessed.isoformat() if session.last_accessed else "Unknown",
                    "message_count": message_count
                })
                continue

            session_space = message_count * CleanupConfig.ESTIMATED_MESSAGE_SIZE_BYTES
            estimated_space_freed += session_space

            sessions_to_delete.append({
                "id": session.id,
                "name": session.name,
                "last_accessed": session.last_accessed.isoformat() if session.last_accessed else "Unknown",
                "message_count": message_count,
                "estimated_size_kb": round(session_space / 1024, 2)
            })

    except Exception as e:
        logger.error(f"Error generating cleanup preview: {e}")
    finally:
        db.close()

    return {
        "sessions_to_archive": sessions_to_archive,
        "sessions_to_delete": sessions_to_delete,
        "preserved_sessions": preserved_sessions,
        "estimated_space_freed_mb": round(estimated_space_freed / (1024 * 1024), 2)
    }

async def cleanup_sessions(session_manager, owner: Optional[str] = None) -> Tuple[int, int, float]:
    """
    Perform complete cleanup operations with error recovery.

    Args:
        session_manager: The session manager instance
        owner: If set, only clean up this user's sessions

    Returns:
        Tuple of (archived_count, deleted_count, space_freed_mb)
    """
    archived_count = 0
    deleted_count = 0
    space_freed_mb = 0.0

    try:
        archived_count = await archive_inactive_sessions(session_manager, owner=owner)
    except Exception as e:
        logger.error(f"Archive operation failed: {e}")

    try:
        deleted_count, space_freed_mb = await cleanup_old_sessions(session_manager, owner=owner)
    except Exception as e:
        logger.error(f"Delete operation failed: {e}")

    return archived_count, deleted_count, space_freed_mb
