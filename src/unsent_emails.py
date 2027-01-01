"""Whether a chat still has an email from the assistant that the user has not sent."""
import logging
import os
import sqlite3
from contextlib import closing

logger = logging.getLogger(__name__)

UNSENT_EMAIL_REASON = (
    "An email in this chat has not been sent yet, and only you can send it. "
    "Commands and scripts ask first until it is sent or deleted."
)


def _held_email(session_id: str) -> bool:
    from src.constants import SCHEDULED_EMAILS_DB

    if not os.path.exists(SCHEDULED_EMAILS_DB):
        return False
    with closing(sqlite3.connect(SCHEDULED_EMAILS_DB, timeout=5)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(scheduled_emails)")}
        return "session_id" in columns and db.execute(
            "SELECT 1 FROM scheduled_emails WHERE session_id = ? AND status = 'agent_draft' LIMIT 1",
            (session_id,)).fetchone() is not None


def _open_draft(session_id: str) -> bool:
    """A draft document that the assistant wrote or changed. Sending or deleting it closes the document."""
    from core.database import Document, DocumentVersion, SessionLocal

    with SessionLocal() as db:
        return db.query(Document.id).join(DocumentVersion).filter(
            Document.session_id == session_id, Document.language == "email",
            Document.is_active.is_(True), DocumentVersion.source == "ai").first() is not None


def chat_has_unsent_email(session_id) -> bool:
    """True while an email waits for the user and "confirm before sending" is on."""
    from src.settings import get_setting

    if not session_id or not get_setting("agent_email_confirm", True):
        return False
    try:
        return _held_email(session_id) or _open_draft(session_id)
    except Exception:
        # A question too many is better than an email that the user did not send.
        logger.warning("Could not look up unsent emails of a chat", exc_info=True)
        return True
