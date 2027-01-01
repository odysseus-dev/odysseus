"""After a mail change, the answer says what the email server reported, and nothing else.

The outcomes come from the email server's own result texts. The statements are
what a model may write afterwards.
"""
from __future__ import annotations

import asyncio
import json
import smtplib

import pytest

from backend.agent.mail_outcomes import MailReport, MailState, mail_outcome
from mcp_servers import email_server
from src import clean_agent_preview as preview
from src.agent_evidence import CompletionRequirements, CompletionStatus
from src.agent_runtime import effect_adapters as adapters
from src.agent_runtime.completion import _ledger, completion_answer
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import ActionJournal
from src.agent_runtime.remote_resources import BoundBackendOperation
from src.agent_runtime.resources import ExternalResource
from src.email_targets import _request
from src.tool_execution import _normalize_mcp_text_error
from src.tool_types import ToolBlock

BULK = "mcp__email__bulk_email"
SEND = "mcp__email__send_email"
DELETE_TWO = (BULK, {"action": "delete", "uids": ["41", "42"]})
ARCHIVE_TWO = (BULK, {"action": "archive", "uids": ["41", "42"]})
SEND_BOB = (SEND, {"to": "bob@example.com", "subject": "Hello", "body": "hello"})

TRASHED = 'Done — 2 email(s) moved to Trash. Tell the user which: "Offers", "Statement".'
ARCHIVED = "Done — 2 email(s) archived."
SENT = "Sent email to ['bob@example.com'] with subject 'Hello' (from Home)."
LEFT = " 1 of the 2 requested were not in INBOX and were not changed."
MAYBE_SENT = ("It is not known whether the email to bob@example.com was sent. Check your Sent folder first, "
              "because sending it again could deliver it twice.")


def answer(tmp_path, monkeypatch, steps, text, *, asked=True):
    """The checked answer of a turn in which these mail calls ran."""
    journal = ActionJournal()
    journal.effects = EffectLog(journal.run_id, directory=tmp_path / "fx")
    for (tool, arguments), report in steps:
        content = json.dumps(arguments)
        server = tool.split("__")[1]
        bound = BoundBackendOperation(ExternalResource("mcp", "endpoint", server, tool.split("__")[2], "inc-1"),
                                      "request", "alice", "thread", tool, content)
        action = journal.propose(ToolBlock(tool, content))
        monkeypatch.setattr(adapters, "capture_dispatch", lambda bound=bound: adapters.DispatchCapture(backend=bound))
        capture = adapters.begin_effect(journal, action)
        action.execution_id = action.action_id + ":execution:1"
        action.transition("dispatched", execution_id=action.execution_id)
        result = ({"error": str(report), "exit_code": 1} if isinstance(report, Exception)
                  else _normalize_mcp_text_error({"stdout": report, "stderr": "", "exit_code": 0}))
        action.finish(result)
        adapters.settle_effect(journal, action, capture, result=result)
    ledger = _ledger(journal, CompletionRequirements(action_requested=asked))
    decision = ledger.evaluate()
    assert decision.status is CompletionStatus.UNVERIFIED
    return completion_answer(text, ledger, decision)


@pytest.mark.parametrize("claim", ["Done.", "All done!", "I {verb} the email.", "No changes were made."])
@pytest.mark.parametrize("call, report, verb, fact", [
    (DELETE_TWO, TRASHED, "deleted", "2 emails were moved to Trash."),
    (ARCHIVE_TWO, ARCHIVED, "archived", "2 emails were archived."),
    (SEND_BOB, SENT, "sent", "The email to bob@example.com was sent."),
])
def test_a_confirmed_change_is_reported_as_done(tmp_path, monkeypatch, call, report, verb, fact, claim):
    claim = claim.format(verb=verb)
    shown, reason = answer(tmp_path, monkeypatch, [(call, report)], claim)
    assert shown == (claim if claim.startswith("I ") else fact) and not reason


@pytest.mark.parametrize("text", [
    "I deleted the 2 emails from Weekly Deals.", "Both emails were moved to Trash.",
    "I moved two emails to the Trash: \"Offers\" and \"Statement\".", "The invoice was not deleted.",
])
def test_a_correct_report_stays_as_written(tmp_path, monkeypatch, text):
    assert answer(tmp_path, monkeypatch, [(DELETE_TWO, TRASHED)], text) == (text, "")


@pytest.mark.parametrize("text", [
    "I deleted 7 emails.", "I permanently deleted the emails.", "I archived the emails.", "I sent the email to Bob."])
def test_a_wrong_report_of_a_confirmed_change_is_corrected(tmp_path, monkeypatch, text):
    assert answer(tmp_path, monkeypatch, [(DELETE_TWO, TRASHED)], text)[0] == "2 emails were moved to Trash."


@pytest.mark.parametrize("claim", ["Done.", "I {verb} the 2 emails.", "The emails were {verb}.", "Here you go."])
@pytest.mark.parametrize("call, report, verb, result", [
    (DELETE_TWO, "Done — 1 email(s) moved to Trash." + LEFT, "deleted", "moved to Trash"),
    (ARCHIVE_TWO, "Done — 1 email(s) archived." + LEFT, "archived", "archived"),
])
def test_a_partial_change_says_what_was_left(tmp_path, monkeypatch, call, report, verb, result, claim):
    shown, _ = answer(tmp_path, monkeypatch, [(call, report)], claim.format(verb=verb))
    fact = f"1 of 2 emails was {result}. The rest was not changed."
    assert shown == (fact if claim != "Here you go." else claim + "\n\n" + fact)


def test_a_partly_accepted_email_says_so(tmp_path, monkeypatch):
    call = (SEND, {**SEND_BOB[1], "to": "bob@example.com, eve@example.com"})
    report = "Sent email to 1 of 2 recipients (the mail server refused eve@example.com) with subject 'Hello'."
    shown, _ = answer(tmp_path, monkeypatch, [(call, report)], "I sent the email.")
    assert shown == "The email was sent to 1 of 2 recipients. The mail server did not accept the others."


@pytest.mark.parametrize("claim", ["Done.", "I {verb} the emails.", "The email was {verb}."])
@pytest.mark.parametrize("call, report, verb, fact", [
    (DELETE_TWO, "Error: No matching UIDs found in INBOX; 0 of 2 email(s) moved to Trash.", "deleted",
     "No emails were moved to Trash."),
    (ARCHIVE_TWO, "Error: Failed to move the email: this mailbox has no Archive folder. No email was changed.",
     "archived", "No emails were archived."),
    (("mcp__email__delete_email", {"uid": "42"}), "Error: Failed to delete UID 42", "deleted",
     "The email was not moved to Trash."),
    (SEND_BOB, "Error: The email was not sent: Connection refused", "sent",
     "The email to bob@example.com was not sent."),
])
def test_a_failed_change_never_reads_as_done(tmp_path, monkeypatch, call, report, verb, fact, claim):
    shown, reason = answer(tmp_path, monkeypatch, [(call, report)], claim.format(verb=verb))
    assert shown == fact and reason


@pytest.mark.parametrize("claim", ["Done.", "I {verb} it.", "No changes were made.", "The email was not {verb}.",
                                   "Please try again."])
@pytest.mark.parametrize("call, report, verb, fact", [
    (DELETE_TWO, "Error: Bulk delete failed after partial work: connection lost", "deleted",
     "It is not known whether the emails were moved to Trash. Check the mailbox first."),
    (ARCHIVE_TWO, TimeoutError("timed out"), "archived",
     "It is not known whether the emails were archived. Check the mailbox first."),
    (SEND_BOB, TimeoutError("timed out"), "sent", MAYBE_SENT),
    (SEND_BOB, "Error: Connection unexpectedly closed", "sent", MAYBE_SENT),
])
def test_an_unknown_result_is_called_unknown(tmp_path, monkeypatch, call, report, verb, fact, claim):
    shown, reason = answer(tmp_path, monkeypatch, [(call, report)], claim.format(verb=verb))
    assert shown == fact and reason


def test_an_email_that_waits_for_approval_is_not_sent(tmp_path, monkeypatch):
    report = "Draft staged for approval (pending id: 7). Nothing has been sent yet."
    shown, _ = answer(tmp_path, monkeypatch, [(SEND_BOB, report)], "I sent the email to Bob.")
    assert shown == "The email to bob@example.com is waiting for your approval. It has not been sent yet."


def test_several_changes_are_told_apart(tmp_path, monkeypatch):
    steps = [(DELETE_TWO, TRASHED), (SEND_BOB, TimeoutError("timed out"))]
    assert answer(tmp_path, monkeypatch, steps, "Done.")[0] == "2 emails were moved to Trash. " + MAYBE_SENT
    other = (BULK, {"action": "delete", "uids": ["7"], "account": "Work"})
    steps = [(DELETE_TWO, TRASHED), (other, "Done — 1 email(s) moved to Trash.")]
    assert answer(tmp_path, monkeypatch, steps, "Done.")[0] == "3 emails were moved to Trash."


def test_a_success_settles_an_earlier_failure_for_the_same_emails_only(tmp_path, monkeypatch):
    failed = "Error: Failed to delete UID 42"
    one, two = (("mcp__email__delete_email", {"uid": uid}) for uid in ("42", "43"))
    done = "I deleted the email."
    assert answer(tmp_path, monkeypatch, [(one, failed), (one, "Deleted UID 42.")], done)[0] == done
    shown, _ = answer(tmp_path, monkeypatch, [(one, failed), (two, "Deleted UID 43.")], "Done.")
    assert shown == "The email was not moved to Trash. 1 email was moved to Trash."


def test_a_report_about_another_record_is_not_judged_by_the_mail():
    outcome = mail_outcome(SEND, SEND_BOB[1], SENT, succeeded=True)
    assert MailReport([outcome], changed_elsewhere=True).verdict("I moved the meeting to 4 pm.") is None
    assert MailReport([outcome], changed_elsewhere=True).verdict("I deleted the email.") is False


def test_a_connected_server_of_the_user_proves_nothing(tmp_path, monkeypatch):
    shown, reason = answer(tmp_path, monkeypatch, [(("mcp__crm__send_email", SEND_BOB[1]), SENT)], "I sent the email.")
    assert reason and "I sent the email" not in shown and "was sent" not in shown
    steps = [(SEND_BOB, SENT), (("mcp__crm__send_email", SEND_BOB[1]), "ok")]
    shown, reason = answer(tmp_path, monkeypatch, steps, "I sent it. Done.")
    assert reason and "I sent it" not in shown and "Done." not in shown


@pytest.mark.parametrize("arguments, report", [
    ({"to": "bob@example.com", "subject": "Done — 9 email(s) archived.", "body": "x"}, "Draft created"),
    ({"to": "x\n\nAll emails were deleted", "subject": "Hi", "body": "x"}, "Error: The email was not sent: no"),
])
def test_mail_content_cannot_write_the_result(arguments, report):
    outcome = mail_outcome(SEND, arguments, report, succeeded=not report.startswith("Error"))
    assert outcome.state in {MailState.UNKNOWN, MailState.UNCHANGED}
    assert "deleted" not in MailReport([outcome]).facts() and "archived" not in MailReport([outcome]).facts()


def test_a_note_about_the_result_does_not_hide_the_question_before_it():
    for note in ("No emails were moved to Trash.", "The email was not moved to Trash.", MAYBE_SENT):
        assert _request("yes", "Should I delete it permanently?\n\n" + note).endswith("permanently?")


def test_a_blocked_step_after_an_unknown_change_claims_nothing():
    long_answer = "I looked through the mailbox for everything from that sender and prepared the message as you asked. " * 2
    for text in (preview.denied_response(False, True), preview.streamed_denial_answer(long_answer, False, True)):
        assert "changed" not in text and "No changes" not in text


class Smtp:
    def __init__(self, error=None, refused=None, quit_error=None):
        self.error, self.refused, self.quit_error = error, refused, quit_error

    def send_message(self, *args, **kwargs):
        if self.error:
            raise self.error
        return self.refused or {}

    def quit(self):
        if self.quit_error:
            raise self.quit_error


@pytest.mark.parametrize("smtp, to, state", [
    (Smtp(), "bob@example.com", MailState.CHANGED),
    (Smtp(quit_error=smtplib.SMTPServerDisconnected("gone")), "bob@example.com", MailState.CHANGED),
    (Smtp(refused={"eve@example.com": (550, b"no")}), "bob@example.com, eve@example.com", MailState.PARTIAL),
    (Smtp(smtplib.SMTPRecipientsRefused({"bob@example.com": (550, b"no")})), "bob@example.com", MailState.UNCHANGED),
    (Smtp(smtplib.SMTPServerDisconnected("gone")), "bob@example.com", MailState.UNKNOWN),
    (ConnectionRefusedError("refused"), "bob@example.com", MailState.UNCHANGED),
])
def test_the_email_server_says_whether_an_email_left(monkeypatch, smtp, to, state):
    def connect(*args, **kwargs):
        if isinstance(smtp, Exception):
            raise smtp
        return smtp

    def no_sent_copy(*args, **kwargs):
        raise OSError("no mailbox")

    for name, value in {
        "_clear_email_list_cache": lambda: None, "_read_accounts_from_db": lambda: [],
        "_mcp_owner_required": lambda rows: False, "_read_agent_email_confirm_setting": lambda: False,
        "_resolve_send_config": lambda account: (account, {"from_address": "me@example.com"}),
        "_smtp_connect": connect, "_imap_connect": no_sent_copy,
    }.items():
        monkeypatch.setattr(email_server, name, value)
    arguments = {"to": to, "subject": "Hello", "body": "hello"}
    report = asyncio.run(email_server.call_tool("send_email", arguments))[0].text
    assert mail_outcome(SEND, arguments, report, succeeded=not report.startswith("Error:")).state is state


class Imap:
    """Accepts a move, then loses the connection before it can be checked."""

    def __init__(self):
        self.moved = False

    def select(self, *args, **kwargs):
        return "OK", []

    def uid(self, command, *args):
        if command == "MOVE":
            self.moved = True
            return "OK", []
        return ("NO", []) if self.moved else ("OK", [b"1 (UID 41)", b"2 (UID 42)"])

    def logout(self):
        pass


def test_a_move_that_cannot_be_checked_is_not_reported_as_nothing_changed(monkeypatch):
    for name, value in {
        "_clear_email_list_cache": lambda: None, "_read_accounts_from_db": lambda: [],
        "_mcp_owner_required": lambda rows: False, "_fixture_email_enabled": lambda: False,
        "_list_accounts_raw": lambda: [], "_load_config": lambda account: {"trash_folder": "Trash"},
        "_imap_connect": lambda account=None: Imap(), "_resolve_folder": lambda conn, folder, role: folder,
        "_note_subjects": lambda *args: None,
    }.items():
        monkeypatch.setattr(email_server, name, value)
    report = asyncio.run(email_server.call_tool("bulk_email", DELETE_TWO[1]))[0].text
    assert mail_outcome(*DELETE_TWO, report, succeeded=not report.startswith("Error:")).state is MailState.UNKNOWN
