"""Moving a sender to Spam hides their future mail from the feed."""
import sqlite3
from pathlib import Path

from routes.email import email_routes as er

ROOT = Path(__file__).resolve().parents[1]


def _endpoint(router, name):
    for route in router.routes:
        if getattr(route, "name", "") == name:
            return route.endpoint
    raise AssertionError(f"{name} route not found")


def test_block_sender_route_persists_lists_and_unblocks(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "DATA_DIR", tmp_path)
    router = er.setup_email_routes()
    block = _endpoint(router, "block_sender")
    listing = _endpoint(router, "list_blocked_senders")
    unblock = _endpoint(router, "unblock_sender")

    first = block(sender="Spam <Junk@Example.com>", account_id=None, reason="spam", owner="alice")
    assert first["success"] is True
    assert first["sender"] == "junk@example.com"
    assert first["changed"] is True

    again = block(sender="junk@example.com", account_id=None, reason="", owner="alice")
    assert again["success"] is True
    assert again["already_blocked"] is True

    listed = listing(owner="alice")
    assert [item["sender"] for item in listed["senders"]] == ["junk@example.com"]
    assert listed["senders"][0]["reason"] == "spam"

    removed = unblock(sender="junk@example.com", account_id=None, owner="alice")
    assert removed["success"] is True
    assert listing(owner="alice")["senders"] == []


def test_email_index_list_hides_blocked_sender_and_keeps_others(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "DATA_DIR", tmp_path)
    er._add_blocked_sender("alice", "junk@example.com", reason="spam")

    db = tmp_path / "index.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE email_message_index (
            owner TEXT, account_key TEXT, folder TEXT, uid TEXT, message_id TEXT,
            subject TEXT, from_name TEXT, from_address TEXT, to_text TEXT, cc_text TEXT,
            date_iso TEXT, date_display TEXT, date_epoch REAL, size INTEGER,
            flags TEXT, has_attachments INTEGER, updated_at TEXT, attachment_names TEXT
        )
        """
    )
    rows = [
        ("alice", "default", "INBOX", "1", "m1", "Junk", "Junk", "Junk@Example.com", "", "", "", "", 3.0, 1, "", 0, "2026-01-01", ""),
        ("alice", "default", "INBOX", "2", "m2", "Real", "Real", "friend@example.com", "", "", "", "", 2.0, 1, "", 0, "2026-01-01", ""),
        ("alice", "default", "INBOX", "3", "m3", "Older", "Older", "friend@example.com", "", "", "", "", 1.0, 1, "", 0, "2026-01-01", ""),
        ("alice", "default", "INBOX", "4", "m4", "Application Confirmation (Example School)", "Office Example School", "office@example-school.test", "", "", "", "", 0.5, 1, "", 0, "2026-01-01", ""),
    ]
    conn.executemany("INSERT INTO email_message_index VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    monkeypatch.setattr(er, "SCHEDULED_DB", str(db))

    emails, total, _ = er._email_index_list("alice", None, "INBOX", "all", 50, 0)
    assert [item["uid"] for item in emails] == ["2", "3", "4"]
    assert total == 3

    found, search_total, _ = er._email_index_search("alice", None, "INBOX", "Junk", 50)
    assert found == []
    assert search_total == 0

    found_friend, friend_total, _ = er._email_index_search("alice", None, "INBOX", "friend", 50)
    assert [item["uid"] for item in found_friend] == ["2", "3"]
    assert friend_total == 2

    found_school, school_total, _ = er._email_index_search("alice", None, "INBOX", "School", 50)
    assert [item["uid"] for item in found_school] == ["4"]
    assert school_total == 1


def test_spam_ui_blocks_sender_and_hides_their_existing_rows():
    menus = (ROOT / "static/js/emailLibrary/menus.js").read_text(encoding="utf-8")
    inbox = (ROOT / "static/js/emailInbox.js").read_text(encoding="utf-8")
    for source in (menus, inbox):
        assert "/api/email/block-sender" in source
        assert "from_address" in source
    assert "hideSender" in menus
    assert "future emails from" in menus
    assert "future emails from" in inbox
