"""Database diagnostics using the caller's session, models and configured URL."""

import os


def session_counts(db, session_model, message_model, memory_model) -> dict[str, int]:
    """Count all sessions, including legacy NULL archive flags only in the total."""
    return {
        "total_sessions": db.query(session_model).count(),
        "active_sessions": db.query(session_model).filter(session_model.archived == False).count(),
        "archived_sessions": db.query(session_model).filter(session_model.archived == True).count(),
        "total_messages": db.query(message_model).count(),
        "total_memories": db.query(memory_model).count(),
    }


def database_size_mb(database_url: str) -> float:
    """Report the main SQLite file size alone, excluding journal and WAL files."""
    if "sqlite" not in database_url:
        return 0.0

    db_path = database_url.replace("sqlite:///", "")
    if not os.path.isabs(db_path):
        db_path = os.path.abspath(db_path)
    if not os.path.exists(db_path):
        return 0.0
    return round(os.path.getsize(db_path) / (1024 * 1024), 2)
