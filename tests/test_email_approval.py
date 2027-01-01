"""Approval cards use only exact, owner-scoped local header matches."""

from contextlib import closing
import json
import sqlite3

import pytest

from core import database
from src import constants
from src.email_approval import email_preview
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action
from tests.helpers.database import disposable_database


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.delenv("ODYSSEUS_EMAIL_FIXTURE", raising=False)
    path = tmp_path / "mail.db"
    monkeypatch.setattr(constants, "SCHEDULED_EMAILS_DB", path)
    with disposable_database(tmp_path) as factory, closing(sqlite3.connect(path)) as db:
        monkeypatch.setattr(database, "SessionLocal", factory)
        with factory() as app:
            app.add_all([
                database.EmailAccount(id="a", owner="alice", name="Work", imap_user="a@example.invalid", is_default=True),
                database.EmailAccount(id="b", owner="alice", name="Work Two", imap_user="b@example.invalid"),
            ])
            app.commit()
        db.execute("CREATE TABLE email_message_index "
                   "(owner, account_key, folder, uid, from_name, from_address, subject)")
        db.executemany("INSERT INTO email_message_index VALUES (?, ?, ?, ?, ?, ?, ?)", [
            ("alice", "a", "INBOX", "42", "News", "news@example.invalid", "Roundup"),
            ("alice", "b", "INBOX", "42", "Billing", "bill@example.invalid", "Invoice"),
            ("alice", "b", "Archive", "42", "Other", "", "Receipt"),
            ("bob", "b", "INBOX", "43", "Private", "", "Other owner"),
            ("alice", "default", "INBOX", "7", "Old default", "", "Unverified account"),
        ])
        db.commit()
        yield db


def preview(tool, **args):
    return email_preview(tool, json.dumps(args), "alice")


@pytest.mark.parametrize("tool", [
    "delete_email", "archive_email", "mark_email_read", "manage_email_state",
    "unsubscribe_email", "reply_to_email", "block_sender", "bulk_email",
])
def test_short_and_transport_names_use_the_same_scoped_headers(index, tool):
    args = {"uids": ["42"]} if tool in {"bulk_email", "block_sender"} else {"uid": "42"}
    args.update(account="b@example.invalid", action="mark_unread", subject="Model guess", sender="Proposed")
    card = preview(tool, **args)
    assert card == preview("mcp__email__" + tool, **args)
    assert card["account"] == "Work Two <b@example.invalid>"
    assert card["messages"] == [{"uid": "42", "sender": "Billing <bill@example.invalid>", "subject": "Invoice"}]
    assert preview(tool, folder="Archive", **args)["messages"][0]["subject"] == "Receipt"


def test_bulk_preserves_order_unknown_uids_and_ambiguous_accounts(index):
    card = preview("bulk_email", action="junk", account="a", uids=["43", "42", "40", "39"])
    assert [m.get("subject") for m in card["messages"]] == [None, "Roundup", None, None]
    for selector in ("", "Work", "missing"):
        assert preview("delete_email", account=selector, uid="42")["messages"] == [{"uid": "42"}]
    index.execute("BEGIN EXCLUSIVE")
    assert preview("archive_email", account="b", uid="42")["messages"] == [{"uid": "42"}]


def test_all_unread_has_no_sample_and_send_lists_all_recipients(index):
    card = preview("bulk_email", account="a", action="junk", all_unread=True, uids=["42"])
    assert card["all_unread"] and card["folder"] == "INBOX" and "messages" not in card
    send = preview("mcp__email__send_email", account="a", to=["one", "two"], cc="three",
                   bcc="four", subject="Update", body="Full message")
    assert send == {"account": "Work <a@example.invalid>", "action": "send", "subject": "Update",
                    "to": ["one", "two"], "cc": ["three"], "bcc": ["four"]}


def test_send_does_not_name_the_default_account_when_another_one_may_send(index, monkeypatch):
    from mcp_servers import email_server

    configs = {None: {"account_name": "Work"}, "a": {"account_name": "Work"},
               "b": {"account_name": "Work Two", "smtp_host": "smtp.example.invalid",
                     "smtp_user": "b@example.invalid", "smtp_password": "secret",
                     "from_address": "b@example.invalid"}}
    monkeypatch.setattr(email_server, "_load_config", lambda account=None: configs[account])
    monkeypatch.setattr(email_server, "_list_accounts_raw", lambda: [{"id": "a"}, {"id": "b"}])
    assert email_server._resolve_send_config()[0] == "b"

    assert preview("send_email", to="one", subject="Update")["account"] == ""
    assert preview("send_email", account="b", to="one")["account"] == "Work Two <b@example.invalid>"


def test_card_snapshot_is_clean_and_separate_from_sealed_input(index):
    index.execute("UPDATE email_message_index SET from_name=?, subject=?",
                  ("A\r\nB\u200b", "<b>News</b>\n\u202e\u2028" + "x" * 300))
    index.commit()
    store = ToolApprovalStore()

    def create(uid):
        content = json.dumps({"uid": uid, "account": "b"})
        return store.create(owner="alice", session_id="s", origin_run_id="run", tool_name="delete_email",
                            content=content, workspace=None, external_untrusted_context_seen=True,
                            capabilities=capabilities_for_action("delete_email", content))

    pending = create("42")
    action = pending.public_payload()["action"]
    message = action["email"]["messages"][0]
    assert message["sender"] == "A B <bill@example.invalid>"
    assert message["subject"].startswith("<b>News</b> x") and message["subject"].endswith("…")
    assert len(message["subject"]) == 160
    assert action["content"] == pending.content == '{"uid": "42", "account": "b"}'
    index.execute("DELETE FROM email_message_index")
    index.commit()
    message.clear()
    assert pending.public_payload()["action"]["email"]["messages"][0]["sender"] == "A B <bill@example.invalid>"
    assert pending.digest == create("42").digest
    assert pending.digest != create("43").digest


def test_unrelated_tool_cannot_request_a_mail_preview():
    assert preview("mcp__other__delete_email", uid="42") is None


def test_earlier_results_require_a_successful_lookup_in_the_same_chat(index):
    from types import SimpleNamespace

    from core.models import ChatMessage
    from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation
    from src.agent_runtime.journal import ActionJournal
    from src.email_approval import remember_headers

    scope = SimpleNamespace(owner="alice", session_id="chat")
    row = ('Found 1 email(s):\n\n1. **News**\n   From: Shop\n   Date: Today\n'
           '   UID: 7\n   Folder: INBOX\n   Account: Work <a@example.invalid>')
    event = dict(tool="mcp__email__list_emails", output=row, execution_attempted=True, exit_code=0)
    history = [ChatMessage("user", row, {"tool_events": [event]}), ChatMessage("assistant", row)]
    session = SimpleNamespace(owner="alice", id="chat", history=history)

    def message(**changes):
        args = {"uid": "7", "account": "a", **changes}
        return email_preview("delete_email", json.dumps(args), "alice", "chat")["messages"][0]

    with bind_invocation(ExecutionInvocation(ActionJournal(), scope, history_session=session)):
        unknown = {"uid": "7"}
        assert message(account="default") == unknown
        events = [dict(event, **change) for change in (
            {"blocked": True}, {"execution_attempted": False}, {"operation_succeeded": False},
            {"ask_user": True}, {"exit_code": 1}, {"error": "failed"}, {"tool": "mcp__other__list_emails"},
        )]
        history.append(ChatMessage("assistant", "", {"tool_events": events}))
        assert message() == unknown
        events.append(event)
        session.owner = "bob"
        assert message() == unknown
        session.owner, session.id = "alice", "other"
        assert message() == unknown
        session.id = "chat"
        assert message(account="b") == message(folder="Archive") == unknown
        assert message()["subject"] == "News"
        events.append(dict(event, output=row.replace("News", "Conflict")))
        assert message() == unknown
        remember_headers(scope, "list_emails", row.replace("News", "Recent"))
        assert message()["subject"] == "Recent"


def test_only_complete_unambiguous_search_rows_from_this_turn_are_used(index):
    from types import SimpleNamespace

    from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation
    from src.agent_runtime.journal import ActionJournal
    from src.email_approval import remember_headers

    scope = SimpleNamespace(owner="alice", session_id="chat")
    row = ('Found 1 email(s) matching "new":\n\n'
           '1. **New**\n   From: Shop (shop@example.invalid)\n   Date: Today\n'
           '   Folder: INBOX\n   UID: 7\n   Account: Work <a@example.invalid>')
    args = '{"uid":"7","account":"a"}'

    def message(session="chat"):
        return email_preview("archive_email", args, "alice", session)["messages"][0]

    with bind_invocation(ExecutionInvocation(ActionJournal(), scope)):
        remember_headers(scope, "search_emails", 'No emails matched "\n' + row)
        remember_headers(scope, "search_emails", row + "\n   UID: 8")
        remember_headers(scope, "search_emails", row.replace("Found 1", "Found 2"))
        assert message() == {"uid": "7"}
        remember_headers(scope, "search_emails", row)
        assert message()["subject"] == "New"
        assert message("another") == {"uid": "7"}
        remember_headers(scope, "search_emails", row.replace("New", "Conflict"))
        assert message() == {"uid": "7"}
    assert message() == {"uid": "7"}


@pytest.mark.parametrize("tool,output", [
    ("read_email", "**Subject:** Weekly\n**From:** News\n**Date:** Today\n**UID:** 9\n**Folder:** INBOX\n"
                   "**Account:** Work (a@example.invalid)\n**Message-ID:** <message>\n\n---\n\n**Subject:** Other"),
    ("scan_spam", "Found 1 likely spam candidate(s) from 5 recent email(s).\nReview first.\n\n"
                  "1. **Weekly**\n   From: News\n   Date: Today\n   UID: 9\n   Folder: INBOX\n"
                  "   Account: Work <a@example.invalid>\n   Spam score: 5"),
    ("scan_email_unsubscribes", "Found 1 unsubscribe candidate(s) from 5 scanned emails.\nReview first.\n\n"
                                "1. **Weekly**\n   From: News\n   UID: 9  Folder: INBOX\n"
                                "   Account: Work <a@example.invalid>\n   Score: 5"),
])
def test_read_and_scan_headers_cannot_be_replaced_by_body_text(index, tool, output):
    from types import SimpleNamespace

    from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation
    from src.agent_runtime.journal import ActionJournal
    from src.email_approval import remember_headers

    scope = SimpleNamespace(owner="alice", session_id="chat")
    with bind_invocation(ExecutionInvocation(ActionJournal(), scope)):
        remember_headers(scope, tool, output)
        card = email_preview("unsubscribe_email", '{"uid":"9","account":"a"}', "alice", "chat")
        assert card["messages"] == [{"uid": "9", "sender": "News", "subject": "Weekly"}]
