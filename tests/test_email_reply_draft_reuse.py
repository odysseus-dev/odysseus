"""Reply to an email should reopen its existing draft document."""

import os
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
from core.database import Document
from routes.email import email_routes

ROOT = Path(__file__).resolve().parents[1]


def _content(uid, folder, body, in_reply_to="<orig@example.com>"):
    return (
        "To: alice@example.com\n"
        "Subject: Re: Hello\n"
        f"In-Reply-To: {in_reply_to}\n"
        f"References: {in_reply_to}\n"
        + (f"X-Source-UID: {uid}\n" if uid is not None else "")
        + (f"X-Source-Folder: {folder}\n" if folder is not None else "")
        + "---\n"
        + body
    )


def _add(ts, *, uid, folder, body, owner="alice", active=True, in_reply_to="<orig@example.com>", minutes=0):
    db = ts()
    try:
        doc = Document(
            id=str(uuid.uuid4()),
            session_id=None,
            title="Re: Hello",
            language="email",
            current_content=_content(uid, folder, body, in_reply_to),
            version_count=1,
            is_active=active,
            owner=owner,
            created_at=datetime(2026, 12, 14, 10, 0) + timedelta(minutes=minutes),
            updated_at=datetime(2026, 12, 14, 10, 0) + timedelta(minutes=minutes),
        )
        db.add(doc)
        db.commit()
        return doc.id
    finally:
        db.close()


@pytest.fixture
def test_db(monkeypatch):
    tmpdb = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmpdb.close()
    engine = create_engine(
        f"sqlite:///{tmpdb.name}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    cdb.Base.metadata.create_all(engine)
    ts = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(cdb, "SessionLocal", ts)
    try:
        yield ts
    finally:
        engine.dispose()
        try:
            os.unlink(tmpdb.name)
        except OSError:
            pass


def _reply_draft_endpoint(monkeypatch):
    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    router = email_routes.setup_email_routes()
    for route in router.routes:
        if getattr(route, "path", None) == "/api/email/reply-draft" and "GET" in getattr(route, "methods", set()):
            return route.endpoint
    raise AssertionError("GET /api/email/reply-draft route is missing")


async def test_finds_newest_matching_active_draft(test_db, monkeypatch):
    older = _add(test_db, uid="92633", folder="INBOX", body="old draft", minutes=1)
    newest = _add(test_db, uid="92633", folder="INBOX", body="newer draft", minutes=5)
    _add(test_db, uid="92633", folder="Sent", body="wrong folder", minutes=10)
    _add(test_db, uid="92633", folder="INBOX", body="deleted", active=False, minutes=15)
    _add(test_db, uid="92633", folder="INBOX", body="other owner", owner="bob", minutes=20)
    assert test_db and older != newest

    endpoint = _reply_draft_endpoint(monkeypatch)
    result = await endpoint(uid="92633", folder="INBOX", message_id="<orig@example.com>", owner="alice")
    assert result == {"doc_id": newest}


async def test_falls_back_to_in_reply_to_when_source_uid_missing(test_db, monkeypatch):
    target = _add(test_db, uid=None, folder=None, body="draft", in_reply_to="<reply-key@example.com>", minutes=1)
    endpoint = _reply_draft_endpoint(monkeypatch)
    result = await endpoint(uid="99999", folder="INBOX", message_id="<reply-key@example.com>", owner="alice")
    assert result == {"doc_id": target}


async def test_returns_none_when_no_draft_matches(test_db, monkeypatch):
    _add(test_db, uid="111", folder="INBOX", body="other", in_reply_to="<other@example.com>", minutes=1)
    endpoint = _reply_draft_endpoint(monkeypatch)
    result = await endpoint(uid="92633", folder="INBOX", message_id="<orig@example.com>", owner="alice")
    assert result == {"doc_id": None}


def test_plain_reply_uses_existing_draft_before_creating_a_new_one():
    src = (ROOT / "static/js/emailInbox.js").read_text(encoding="utf-8")
    assert "async function _findServerReplyDraftDocId(" in src
    assert "/api/email/reply-draft" in src
    assert "await _findServerReplyDraftDocId(em, folderAtStart, data)" in src
    assert "const reuseExisting = mode !== 'forward' && !!aiSuggestedBody;" not in src
    lookup_at = src.index("await _findServerReplyDraftDocId(em, folderAtStart, data)")
    load_at = src.index("await _docModule.loadDocument(existingDocId);", lookup_at)
    create_at = src.index("const createReplyDoc", load_at)
    assert lookup_at < load_at < create_at
