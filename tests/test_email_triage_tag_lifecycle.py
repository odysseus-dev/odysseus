"""Tag rows must follow a message's folder and disappear when it does."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest


_REPO = Path(__file__).resolve().parents[1]
_EMAIL_ROUTES = _REPO / "routes" / "email" / "email_routes.py"


class FakeImap:
    def __init__(self):
        self.commands = []

    def select(self, mailbox, readonly=False):
        self.commands.append(("SELECT", mailbox, readonly))
        return "OK", [b"1"]

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Archive) "/" "Archive"',
            b'(\\HasNoChildren \\Trash) "/" "Trash"',
        ]

    def uid(self, command, uid, *args):
        self.commands.append((command, uid, *args))
        if command == "SEARCH":
            return "OK", [b"42"]
        return "OK", []


def _setup_db(monkeypatch, tmp_path):
    import routes.email_helpers as email_helpers
    import routes.email_routes as email_routes

    db_path = tmp_path / "email.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", db_path)
    monkeypatch.setattr(email_routes, "SCHEDULED_DB", db_path)
    email_helpers._init_scheduled_db()
    return email_routes, db_path


def _insert_tag(db_path, *, account_id="acct-a", folder="INBOX", uid="42", message_id="<m1@example.com>",
                tags=None, spam=1):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO email_tags "
            "(message_id, owner, account_id, uid, folder, subject, sender, tags, "
            " spam_verdict, spam_reason, moved_to, model_used, created_at) "
            "VALUES (?, 'alice', ?, ?, ?, 'Subject', 'Sender <s@example.com>', ?, ?, '', '', '', 'now')",
            (message_id, account_id, uid, folder, json.dumps(tags or ["urgent"]), spam),
        )
        conn.commit()
    finally:
        conn.close()


def _tag_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT message_id, owner, account_id, uid, folder, tags, spam_verdict FROM email_tags"
        ).fetchall()
    finally:
        conn.close()


def _install_fake_imap(monkeypatch, email_routes):
    connections = []

    @contextmanager
    def fake_imap(account_id=None, owner=""):
        conn = FakeImap()
        connections.append(conn)
        yield conn

    monkeypatch.setattr(email_routes, "_imap", fake_imap)
    monkeypatch.setattr(email_routes, "_email_tag_owner_aliases", lambda account_id, owner="": [owner or ""])
    return connections


def test_archive_relocates_tag_row_and_clears_stale_uid(monkeypatch, tmp_path):
    email_routes, db_path = _setup_db(monkeypatch, tmp_path)
    _insert_tag(db_path)
    _install_fake_imap(monkeypatch, email_routes)
    archive = email_routes.setup_email_routes().routes
    endpoint = next(
        route.endpoint for route in archive
        if route.path == "/api/email/archive/{uid}" and "POST" in route.methods
    )

    result = endpoint(
        "42", folder="INBOX", account_id="acct-a",
        message_id="<m1@example.com>", owner="alice",
    )

    assert result["success"] is True
    rows = _tag_rows(db_path)
    assert len(rows) == 1
    assert rows[0][4] == "Archive"
    assert rows[0][3] == ""
    assert json.loads(rows[0][5]) == ["urgent"]


@pytest.mark.asyncio
async def test_delete_removes_tag_row_matched_by_message_id(monkeypatch, tmp_path):
    email_routes, db_path = _setup_db(monkeypatch, tmp_path)
    _insert_tag(db_path, folder="Archive", uid="")
    _install_fake_imap(monkeypatch, email_routes)
    routes = email_routes.setup_email_routes().routes
    endpoint = next(
        route.endpoint for route in routes
        if route.path == "/api/email/delete/{uid}" and "DELETE" in route.methods
    )

    result = await endpoint(
        "42", folder="Archive", account_id="acct-a",
        message_id="<m1@example.com>", owner="alice",
    )

    assert result["success"] is True
    assert _tag_rows(db_path) == []


@pytest.mark.asyncio
async def test_unflag_spam_only_clears_the_selected_account(monkeypatch, tmp_path):
    email_routes, db_path = _setup_db(monkeypatch, tmp_path)
    _insert_tag(db_path, account_id="acct-a", spam=1)
    _insert_tag(db_path, account_id="acct-b", spam=1)
    monkeypatch.setattr(email_routes, "_assert_owns_account", lambda *args, **kwargs: None)
    monkeypatch.setattr(email_routes, "_email_tag_owner_aliases", lambda account_id, owner="": [owner or ""])
    routes = email_routes.setup_email_routes().routes
    endpoint = next(
        route.endpoint for route in routes
        if route.path == "/api/email/{uid}/unflag-spam" and "POST" in route.methods
    )

    result = await endpoint(
        "42", folder="INBOX", account_id="acct-a",
        message_id="<m1@example.com>", owner="alice",
    )

    assert result["ok"] is True
    rows = {row[2]: row[6] for row in _tag_rows(db_path)}
    assert rows["acct-a"] == 0
    assert rows["acct-b"] == 1


def test_attach_email_metadata_joins_tags_summary_and_calendar(monkeypatch, tmp_path):
    email_routes, db_path = _setup_db(monkeypatch, tmp_path)
    _insert_tag(db_path, tags=["urgent", "calendar"])
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO email_summaries "
            "(message_id, owner, uid, folder, subject, sender, summary, model_used, created_at) "
            "VALUES ('<m1@example.com>', 'alice', '42', 'INBOX', 'S', 'F', 'Cached summary', 'm', 'now')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO email_calendar_extractions "
            "(message_id, owner, uid, event_uids, events_created, created_at) "
            "VALUES ('<m1@example.com>', 'alice', '42', '[\"evt-1\"]', 1, 'now')"
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(email_routes, "_email_tag_owner_aliases", lambda account_id, owner="": [owner or ""])
    emails = [{
        "uid": "42",
        "message_id": "<m1@example.com>",
        "folder": "INBOX",
        "is_answered": False,
    }]

    email_routes._attach_email_metadata(emails, "alice", "acct-a", "INBOX")

    assert emails[0]["tags"] == ["urgent", "calendar"]
    assert emails[0]["is_spam_verdict"] is True
    assert emails[0]["cached_summary"] == "Cached summary"
    assert emails[0]["calendar_event_uids"] == ["evt-1"]


def test_search_route_attaches_email_metadata():
    source = _EMAIL_ROUTES.read_text(encoding="utf-8")
    search_block = source[source.index('@router.get("/search")'):source.index('def _read_email_sync')]

    assert "_attach_email_metadata(indexed_emails, owner, account_id, folder)" in search_block
    assert "_attach_email_metadata(emails, owner, account_id, effective_folder)" in search_block


def test_answered_fallback_uses_uid_commands():
    source = _EMAIL_ROUTES.read_text(encoding="utf-8")
    deliver_block = source[source.index("def _deliver():"):source.index("@router.post(\"/draft\")")]

    assert 'imap.uid("SEARCH", None, f\'HEADER Message-ID "{mid}"\')' in deliver_block
    assert 'imap.uid("STORE", matched_uid, "+FLAGS", "\\\\Answered")' in deliver_block
    assert "imap.search(None" not in deliver_block
    assert "imap.store(u," not in deliver_block
