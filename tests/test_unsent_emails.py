"""A chat has an unsent email until the user sends or deletes it, or turns confirmation off."""
import sqlite3
import uuid

import pytest

import mcp_servers.email_server as email_server
import src.constants as constants
import src.settings as settings
from core.database import Document, DocumentVersion, SessionLocal
from core.database import Session as StoredSession
from src.unsent_emails import chat_has_unsent_email


@pytest.fixture
def chat(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "SCHEDULED_EMAILS_DB", str(tmp_path / "scheduled.db"))
    stored = settings.get_setting
    monkeypatch.setattr(settings, "get_setting", lambda key, *args, **options: (
        True if key == "agent_email_confirm" else stored(key, *args, **options)))
    identifier = "chat-" + uuid.uuid4().hex
    with SessionLocal() as db:
        db.add(StoredSession(id=identifier, name="Chat", endpoint_url="http://model.invalid", model="Ajax"))
        db.commit()
    return identifier


def _hold(chat):
    token = email_server._CURRENT_SESSION_ID.set(chat)
    try:
        held = email_server._stash_agent_draft(to="anna@example.invalid", subject="Lunch", body="Noon works.")
    finally:
        email_server._CURRENT_SESSION_ID.reset(token)
    assert held["success"], held
    return held["pending_id"]


def _draft(chat, source="ai", language="email"):
    identifier = uuid.uuid4().hex
    with SessionLocal() as db:
        db.add(Document(id=identifier, session_id=chat, title="Lunch", language=language, current_content="x"))
        db.add(DocumentVersion(id=uuid.uuid4().hex, document_id=identifier, version_number=1, content="x", source=source))
        db.commit()
    return identifier


@pytest.mark.parametrize("status", ["pending", "sent", "cancelled"])
def test_a_held_email_counts_until_the_user_decides(chat, status):
    assert not chat_has_unsent_email(chat)
    pending = _hold(chat)
    assert chat_has_unsent_email(chat) and not chat_has_unsent_email("another chat")
    with sqlite3.connect(constants.SCHEDULED_EMAILS_DB) as db:
        db.execute("UPDATE scheduled_emails SET status = ? WHERE id = ?", (status, pending))
    assert not chat_has_unsent_email(chat)


def test_a_draft_counts_until_it_is_closed(chat):
    _draft(chat, source="user")
    _draft(chat, language="markdown")
    assert not chat_has_unsent_email(chat)
    draft = _draft(chat)
    assert chat_has_unsent_email(chat)
    with SessionLocal() as db:
        db.get(Document, draft).is_active = False
        db.commit()
    assert not chat_has_unsent_email(chat)


def test_nothing_counts_without_confirmation(chat, monkeypatch):
    _hold(chat)
    monkeypatch.setattr(settings, "get_setting", lambda key, *args, **options: False)
    assert not chat_has_unsent_email(chat)


def test_an_older_table_gets_the_chat_column(chat):
    with sqlite3.connect(constants.SCHEDULED_EMAILS_DB) as db:
        db.execute("""CREATE TABLE scheduled_emails (id TEXT PRIMARY KEY, to_addr TEXT, cc TEXT, bcc TEXT, subject TEXT,
            body TEXT, in_reply_to TEXT, references_hdr TEXT, attachments TEXT, send_at TEXT, created_at TEXT,
            status TEXT, error TEXT, owner TEXT, account_id TEXT, odysseus_kind TEXT)""")
    assert not chat_has_unsent_email(chat)
    _hold(chat)
    assert chat_has_unsent_email(chat)
