"""A reply that waits for the user's approval is reported as waiting, and its original is not marked as answered."""
import asyncio
import sqlite3

import pytest

import mcp_servers.email_server as email_server


@pytest.mark.parametrize("confirm", [True, False])
def test_a_reply_that_waits_is_not_reported_as_sent(monkeypatch, tmp_path, confirm):
    class Mailbox:
        def select(self, *args, **kwargs):
            return "OK", [b"1"]

        def uid(self, *args):
            return "OK", [(b"1", b"From: Anna <anna@example.com>\r\nSubject: Lunch\r\nMessage-ID: <1@x>\r\n\r\nNoon?")]

        def logout(self):
            pass

    import src.constants as constants
    flags, sent, database = [], [], tmp_path / "scheduled.db"
    monkeypatch.setattr(constants, "SCHEDULED_EMAILS_DB", str(database))
    monkeypatch.setattr(email_server, "_read_agent_email_confirm_setting", lambda: confirm)
    monkeypatch.setattr(email_server, "_load_config", lambda account=None: {"account_id": "home"})
    monkeypatch.setattr(email_server, "_fixture_email_action_target", lambda **kwargs: None)
    monkeypatch.setattr(email_server, "_imap_connect", lambda account=None: Mailbox())
    monkeypatch.setattr(email_server, "_set_flag", lambda *args, **kwargs: flags.append(args))
    if not confirm:
        monkeypatch.setattr(email_server, "_send_email", lambda **email: sent.append(email) or email)
    text = asyncio.run(email_server.call_tool("reply_to_email", {"uid": "1", "body": "Yes", "_odysseus_owner": "tester"}))[0].text
    if confirm:
        with sqlite3.connect(database) as stored:
            assert stored.execute("SELECT to_addr, in_reply_to, status FROM scheduled_emails").fetchall() == [
                ("anna@example.com", "<1@x>", "agent_draft")]
        assert text.startswith("Draft staged for approval") and "Do not send it again" in text and not flags
    else:
        assert text.startswith("Replied to UID 1") and len(flags) == len(sent) == 1
