"""After a mail change, the answer says what the email server reported, and nothing else.

The outcomes come from the email server's own result texts. The statements are
what a model may write afterwards.
"""
from __future__ import annotations

import asyncio
import json
import smtplib
import subprocess
import sys
from pathlib import Path

import pytest

from backend.agent.mail_outcomes import (
    _RESULTS, MailOutcome, MailReport, MailState, _fact, is_outcome_note, mail_outcome, mail_request,
    send_result_unknown,
)
from mcp_servers import email_server
from src import clean_agent_preview as preview
from src.agent_evidence import CompletionRequirements, CompletionStatus
from src.agent_runtime import effect_adapters as adapters
from src.agent_runtime.completion import _ajax_answer, _ledger, completion_answer
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import ActionJournal, bind_journal, note_refused_call
from src.agent_runtime.remote_resources import BoundBackendOperation
from src.agent_runtime.resources import ExternalResource
from src.email_targets import _request
from src.tool_execution import _normalize_mcp_text_error
from src.tool_types import ToolBlock

BULK = "mcp__email__bulk_email"
SEND = "mcp__email__send_email"
DRAFT_BOB = ("mcp__email__draft_email", {"to": "bob@example.com", "subject": "Hello", "body": "hello"})
DRAFTED = ("Created Odysseus email draft [Hello](#document-19e5690d) (document ID: 19e5690d) from Home. "
           "It has not been sent; open the document in Odysseus to review and send.")
DELETE_TWO = (BULK, {"action": "delete", "uids": ["41", "42"]})
ARCHIVE_TWO = (BULK, {"action": "archive", "uids": ["41", "42"]})
SEND_BOB = (SEND, {"to": "bob@example.com", "subject": "Hello", "body": "hello"})

TRASHED = 'Done — 2 email(s) moved to Trash. Tell the user which: "Offers", "Statement".'
ARCHIVED = "Done — 2 email(s) archived."
SENT = "Sent email to ['bob@example.com'] with subject 'Hello' (from Home)."
LEFT = " 1 of the 2 requested were not in INBOX and were not changed."
MAYBE_SENT = ("It is not known whether the email to bob@example.com was sent. Check your Sent folder first, "
              "because sending it again could deliver it twice.")


class Refused(str):
    """What the app answered to a call that it did not run."""


def answer(tmp_path, monkeypatch, steps, text, *, asked=True, ajax=False, request="change"):
    """The checked answer of a turn in which these mail calls ran. Ajax's own words are kept."""
    journal = ActionJournal()
    journal.effects = EffectLog(journal.run_id, directory=tmp_path / "fx")
    for (tool, arguments), report in steps:
        content = json.dumps(arguments)
        if isinstance(report, Refused):
            with bind_journal(journal):
                note_refused_call(tool.removeprefix("mcp__email__"), content, report)
            continue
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
    ledger = _ledger(journal, CompletionRequirements(action_requested=asked, mail_request=request))
    decision = ledger.evaluate()
    assert decision.status is CompletionStatus.UNVERIFIED or not ledger.unverified_external_effects()
    shown = completion_answer(text, ledger, decision)
    return _ajax_answer(text, ledger, shown[1]) if ajax else shown


PART = "Done — 2 email(s) moved to Trash. 1 of the 3 requested were not in INBOX and were not changed."


@pytest.mark.parametrize("step, text, line", [
    ((DELETE_TWO, TRASHED), "Done.", ""),
    ((DELETE_TWO, TRASHED), "I deleted both emails.", ""),
    ((SEND_BOB, SENT), "I told Bob that you will be late.", ""),
    ((DRAFT_BOB, DRAFTED), "The draft is ready for you to review.", ""),
    ((DELETE_TWO, TRASHED), "No changes were made.", "2 emails were moved to Trash."),
    ((DELETE_TWO, PART), "All three emails were deleted.", "2 of 3 emails were moved to Trash. The rest was not changed."),
    ((DRAFT_BOB, DRAFTED), "Email sent to Bob.", "A draft to bob@example.com was saved. It has not been sent."),
    ((SEND_BOB, "Error: The email was not sent: refused"), "Email sent to Bob.", "The email to bob@example.com was not sent."),
    ((SEND_BOB, TimeoutError("timed out")), "It couldn't be sent. Shall I try again?", MAYBE_SENT),
    ((SEND_BOB, TimeoutError("timed out")), MAYBE_SENT, ""),
])
def test_ajax_keeps_its_words_and_the_result_follows(tmp_path, monkeypatch, step, text, line):
    shown = answer(tmp_path, monkeypatch, [step], text, ajax=True)
    assert shown == (f"{text}\n\n{line}" if line else text)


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


@pytest.mark.parametrize("text, shown", [
    ("Email sent to bob@example.com.", "Email sent to bob@example.com."),
    ("Done.", "The email to bob@example.com was sent."),
])
def test_a_draft_before_the_send_does_not_hide_the_result(tmp_path, monkeypatch, text, shown):
    assert answer(tmp_path, monkeypatch, [(DRAFT_BOB, DRAFTED), (SEND_BOB, SENT)], text) == (shown, "")


@pytest.mark.parametrize("text", [
    "The email couldn't be sent.", "The email could not be sent.", "I failed to send the email.",
    "The send operation failed with a connection error twice, so the email wasn't delivered.",
    "Would you like me to try sending it again, or is this draft acceptable?",
    "Would you like me to try sending it again, or would you prefer to review the draft in your email client?",
])
def test_a_draft_before_an_unknown_send_keeps_the_warning_clear(tmp_path, monkeypatch, text):
    steps = [(DRAFT_BOB, DRAFTED), (SEND_BOB, "Error: The email may have been sent: Connection unexpectedly closed.")]
    assert answer(tmp_path, monkeypatch, steps, text)[0] == MAYBE_SENT


def test_only_a_draft_is_reported_as_a_draft(tmp_path, monkeypatch):
    steps = [(DRAFT_BOB, DRAFTED)]
    text = ("I've created a draft email to bob@example.com saying you'll be 10 minutes late. "
            "Would you like me to send it now, or would you like to review/edit it first?")
    assert answer(tmp_path, monkeypatch, steps, text) == (text, "")
    fact = "A draft to bob@example.com was saved. It has not been sent."
    for claim in ("Done.", "I sent the email to Bob.", "Email sent to bob@example.com."):
        assert answer(tmp_path, monkeypatch, steps, claim)[0] == fact
    shown, _ = answer(tmp_path, monkeypatch, [(DRAFT_BOB, "Error: database is locked")], "I saved a draft.")
    assert shown == "The draft was not saved."


def test_another_change_by_the_email_server_does_not_hide_the_result(tmp_path, monkeypatch):
    block = ("mcp__email__block_sender", {"sender": "deals@example.com"})
    steps = [(block, "Blocked sender(s): deals@example.com"), (DELETE_TWO, TRASHED)]
    assert answer(tmp_path, monkeypatch, steps, "I deleted the 2 emails.") == ("I deleted the 2 emails.", "")
    steps = [(block, "Error: Block sender failed: no"), (DELETE_TWO, TRASHED)]
    shown, _ = answer(tmp_path, monkeypatch, steps, "Done.")
    assert shown.startswith("2 emails were moved to Trash.") and "block_sender reported failure" in shown


def test_an_email_that_the_answer_describes_is_not_a_claim(tmp_path, monkeypatch):
    read = (("mcp__email__search_emails", {"query": "Budget"}), "Found 1 email(s)")
    text = ("The **Budget meeting** email was sent on **Thursday, 31 December 2026 at 10:00 UTC**. "
            "The three **Weekly Deals** emails have been deleted.")
    done = "Done — 3 email(s) moved to Trash."
    assert answer(tmp_path, monkeypatch, [read, (DELETE_TWO, done)], text) == (text, "")
    for text in ("**Budget meeting email** sent Thursday, 31 December 2026 at 10:00 UTC.",
                 "**Subject:** Invoice 4411\n**Sent:** Thursday, 31 December 2026 at 17:00 UTC"):
        assert text in answer(tmp_path, monkeypatch, [read, (DELETE_TWO, done)], text)[0]
    for claim in ("I sent the email on Thursday.", "Email sent to Bob.", "The email was sent to Bob.", "The email was sent."):
        assert claim not in answer(tmp_path, monkeypatch, [read, (DELETE_TWO, done)], claim)[0]
    # Nothing was read, or this turn tried to send: then it may well be a claim.
    described = "The email was sent on Thursday."
    assert described not in answer(tmp_path, monkeypatch, [(DELETE_TWO, done)], described)[0]
    assert answer(tmp_path, monkeypatch, [read, (SEND_BOB, TimeoutError("timed out"))], described)[0] == MAYBE_SENT


NOT_RECEIVED = (
    "Email sent from your Home account.", "The email was sent on your behalf.", "Email sent to Bob.",
    "The email was sent from your Home account to Bob.", "Your email was sent in a few seconds.",
    "Your email to Bob was sent from me@home.example.", "The email was sent by email.", "The email was sent by Ajax.",
    "The email to Bob was sent on Friday.", "The email was sent on Friday to bob@example.com.")


@pytest.mark.parametrize("claim", NOT_RECEIVED)
def test_reading_mail_does_not_make_a_false_sent_claim_true(tmp_path, monkeypatch, claim):
    read = (("mcp__email__list_emails", {"max_results": 20}), "Found 1 email(s)")
    only_draft = "A draft to bob@example.com was saved. It has not been sent."
    assert answer(tmp_path, monkeypatch, [read, (DRAFT_BOB, DRAFTED)], claim)[0] == only_draft
    deleted = (("mcp__email__delete_email", {"uid": "7"}), "Deleted UID 7.")
    shown = answer(tmp_path, monkeypatch, [read, deleted], "I deleted the invoice. " + claim)[0]
    assert claim not in shown and "deleted the invoice" in shown


def test_a_date_is_no_proof_in_a_turn_that_wrote_an_email(tmp_path, monkeypatch):
    read = (("mcp__email__list_emails", {"max_results": 20}), "Found 1 email(s)")
    claim = "Email sent on Thursday, 31 December 2026."
    assert claim not in answer(tmp_path, monkeypatch, [read, (DRAFT_BOB, DRAFTED)], claim)[0]


@pytest.mark.parametrize("text", [
    "**Budget meeting email:** sent **Thursday 31 Dec 2026, 10:00 UTC**.", "The Budget email was sent on 31 December.",
    "The Budget email was sent at 10:00 on Thursday.", "The Budget email was sent by Boss.",
    "The Budget email was sent on the 31st of December.", "The Budget email was sent on 2026-12-31."])
def test_a_date_or_a_sender_describes_a_received_email(tmp_path, monkeypatch, text):
    read = (("mcp__email__read_email", {"uid": "10"}), "Subject: Budget meeting")
    assert answer(tmp_path, monkeypatch, [read, (DELETE_TWO, TRASHED)], text)[0] == text
    # The rest of the sentence is still checked.
    more = text.rstrip(".") + " and I deleted all five emails."
    assert more not in answer(tmp_path, monkeypatch, [read, (DELETE_TWO, TRASHED)], more)[0]


def test_an_email_that_did_not_go_out_is_not_called_delivered(tmp_path, monkeypatch):
    refused = "Error: The email was not sent: (550, b'no such user')"
    for claim in ("Your message has been delivered to Bob.", "Your email is on its way to Bob!", "The email has gone out."):
        assert answer(tmp_path, monkeypatch, [(SEND_BOB, TimeoutError("timed out"))], claim)[0] == MAYBE_SENT
        assert claim not in answer(tmp_path, monkeypatch, [(SEND_BOB, refused)], claim)[0]
        assert claim not in answer(tmp_path, monkeypatch, [(DRAFT_BOB, DRAFTED)], claim)[0]
        assert claim in answer(tmp_path, monkeypatch, [(SEND_BOB, SENT)], claim)[0]
    parcel = "Your parcel has been delivered."
    assert parcel in answer(tmp_path, monkeypatch, [(DRAFT_BOB, DRAFTED)], parcel)[0]


@pytest.mark.parametrize("folder", ["Trash", "[Gmail]/Trash", "INBOX.Trash", "Deleted Items"])
def test_emails_that_already_were_in_the_folder_are_not_counted_again(tmp_path, monkeypatch, folder):
    part = "Done — 2 email(s) moved to Trash. 1 of the 3 requested were not in INBOX and were not changed."
    again = ((BULK, {"action": "delete", "folder": folder, "uids": ["101", "102"]}), TRASHED)
    first = (BULK, {"action": "delete", "folder": "INBOX", "uids": ["6", "8", "9"]})
    said = "2 of 3 emails were moved to Trash. The rest was not changed."
    assert answer(tmp_path, monkeypatch, [(first, part), again, again], "All three emails have been deleted.")[0] == said
    assert answer(tmp_path, monkeypatch, [again, again], "Done.")[0] == "2 emails were moved to Trash."
    for failed in ("Error: No matching UIDs found in Trash; 0 of 2 email(s) moved to Trash.", TimeoutError("timed out")):
        assert answer(tmp_path, monkeypatch, [(first, part), (again[0], failed)], "Done.")[0] == said
    # Another folder, or a removal for good, is a change of its own.
    other = ((BULK, {"action": "delete", "folder": "Robin", "uids": ["1", "2"]}), TRASHED)
    assert answer(tmp_path, monkeypatch, [(DELETE_TWO, TRASHED), other], "Done.")[0] == "4 emails were moved to Trash."
    gone = ((BULK, {"action": "delete", "permanent": True, "folder": folder, "uids": ["101", "102"]}),
            "Done — 2 email(s) permanently deleted.")
    assert answer(tmp_path, monkeypatch, [(DELETE_TWO, TRASHED), gone], "Done.")[0] == (
        "2 emails were moved to Trash. 2 emails were permanently deleted.")


@pytest.mark.parametrize("arguments, report, fact", [
    ({}, "Moved UID 42 to Trash.", "1 email was moved to Trash."),
    ({"permanent": True}, "Permanently deleted UID 42.", "1 email was permanently deleted.")])
def test_one_deleted_email_is_confirmed_in_the_words_of_the_server(tmp_path, monkeypatch, arguments, report, fact):
    step = (("mcp__email__delete_email", {"uid": "42", **arguments}), report)
    assert answer(tmp_path, monkeypatch, [step], "Done.") == (fact, "")
    assert answer(tmp_path, monkeypatch, [step], "Done.", ajax=True) == "Done."


def test_a_failed_repeat_does_not_undo_a_success(tmp_path, monkeypatch):
    missing = "Error: No matching UIDs found in INBOX; 0 of 2 email(s) moved to Trash."
    steps = [(DELETE_TWO, TRASHED), (DELETE_TWO, missing)]
    assert answer(tmp_path, monkeypatch, steps, "Done.")[0] == "2 emails were moved to Trash."


@pytest.mark.parametrize("module", ["backend.agent.capabilities", "backend.agent.mail_outcomes", "src.email_targets"])
def test_each_module_loads_first_in_a_fresh_process(module):
    run = subprocess.run([sys.executable, "-B", "-c", f"import {module}"], cwd=Path(__file__).parents[1],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert run.returncode == 0, run.stderr[-2000:]


def test_where_the_emails_are_now_is_checked_too(tmp_path, monkeypatch):
    part = "Done — 2 email(s) moved to Trash. 1 of the 3 requested were not in INBOX and were not changed."
    claim = 'The three Weekly Deals emails are now in your Trash.'
    assert claim not in answer(tmp_path, monkeypatch, [(DELETE_TWO, part)], claim)[0]
    assert claim not in answer(tmp_path, monkeypatch, [(DELETE_TWO, TimeoutError("timed out"))], claim)[0]
    assert claim in answer(tmp_path, monkeypatch, [(DELETE_TWO, "Done — 3 email(s) moved to Trash.")], claim)[0]


def test_a_number_in_a_subject_is_not_a_count(tmp_path, monkeypatch):
    one = ("mcp__email__delete_email", {"uid": "42"})
    for text in ("Weekly Deals 3 was moved to Trash.", "I moved the Weekly Deals 3 to Trash."):
        assert answer(tmp_path, monkeypatch, [(one, "Deleted UID 42.")], text) == (text, "")
    assert answer(tmp_path, monkeypatch, [(one, "Deleted UID 42.")], "All 3 were moved to Trash.")[0] == (
        "1 email was moved to Trash.")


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
    assert shown == "1 of 2 emails was moved to Trash."


ACCOUNT_ERRORS = (
    "Error: Email account not found for selector 'bob@example.com'. Available accounts: Home, Work",
    "Error: No email account is configured for the authenticated owner. Say so and give the user this link",
    "Error: Error: email MCP requires an authenticated owner or ODYSSEUS_MCP_EMAIL_OWNER when owner-scoped",
)


@pytest.mark.parametrize("error", ACCOUNT_ERRORS)
def test_a_wrong_account_means_that_nothing_was_done(tmp_path, monkeypatch, error):
    send = (SEND, {**SEND_BOB[1], "account": "bob@example.com"})
    assert answer(tmp_path, monkeypatch, [(send, error)], "Done.")[0] == "The email to bob@example.com was not sent."
    reworded = (SEND, {**SEND_BOB[1], "body": "hello Bob"})
    for again in (SEND_BOB, reworded):
        assert answer(tmp_path, monkeypatch, [(send, error), (again, SENT)], "Email sent.", ajax=True) == "Email sent."
    delete = (BULK, {**DELETE_TWO[1], "account": "bob@example.com"})
    assert answer(tmp_path, monkeypatch, [(delete, error)], "Done.")[0] == "No emails were moved to Trash."
    right = (BULK, {**DELETE_TWO[1], "account": "Home"})
    steps = [(delete, error), (right, TRASHED)]
    assert answer(tmp_path, monkeypatch, steps, "Both are deleted.", ajax=True) == "Both are deleted."
    event = {"tool": SEND, "command": json.dumps(send[1]), "operation_success": False}
    assert not send_result_unknown([{**event, "reported": error}])
    assert send_result_unknown([{**event, "reported": "Error: Connection unexpectedly closed"}])


def test_a_later_message_that_failed_is_not_hidden_by_an_earlier_one(tmp_path, monkeypatch):
    second = (SEND, {**SEND_BOB[1], "body": "something else"})
    steps = [(SEND_BOB, SENT), (second, "Error: The email was not sent: refused")]
    assert "was not sent" in answer(tmp_path, monkeypatch, steps, "I sent both emails.")[0]


def trash(*uids, account="Home", **more):
    return (BULK, {"action": "delete", "uids": list(uids), "account": account, **more})


THREE = "Done — 3 email(s) moved to Trash."
ONE = "Done — 1 email(s) moved to Trash."
NO_MATCH = "Error: No matching UIDs found in INBOX; 0 of 3 email(s) moved to Trash."
TWO_OF_THREE = "2 of 3 emails were moved to Trash."
REST = " The rest was not changed."
LOST = TimeoutError("timed out")
UNKNOWN = "It is not known whether the emails were moved to Trash. Check the mailbox first."


@pytest.mark.parametrize("steps, line", [
    ([(trash("1", "2", "3"), PART), (trash("1", "2", "3", account="Work"), THREE)], "5 of 6 emails were moved to Trash."),
    ([(trash("1", "2", "3", account=""), PART), (trash("1", "2", "3", account="Work"), THREE)],
     "5 of 6 emails were moved to Trash."),
    ([(trash("1", "2", "3", account="Work"), THREE), (trash("1", "2", "3"), PART)],
     "5 of 6 emails were moved to Trash." + REST),
    ([(trash("1", "2", "3"), PART), (trash("1", "2", "3"), NO_MATCH)], TWO_OF_THREE + REST),
    ([(trash("1", "2", "3"), PART), (trash("3"), NO_MATCH)], TWO_OF_THREE + REST),
    ([(trash("1", "2", "3"), PART), (trash("1", "2", "3", account=""), NO_MATCH)], TWO_OF_THREE + REST),
    ([(trash("1", "2", "3"), PART), (trash("3"), ONE)], ""),
    ([(trash("1", "2", "3", account=""), PART), (trash("3"), ONE)], ""),
    ([(trash("1", "2", "3"), PART), (trash("7"), ONE)], "3 of 4 emails were moved to Trash."),
    ([(trash("1", "2", "3"), PART), (trash("8", "9"), LOST)], TWO_OF_THREE + " " + UNKNOWN),
    ([(trash("1", "2"), LOST), (trash("1", "2"), NO_MATCH)], UNKNOWN),
    ([(trash("1", "2"), LOST), (trash("1", "2"), TRASHED)], ""),
    ([(trash("1", "2"), LOST), (trash("1", "2", account="Work"), TRASHED)], UNKNOWN),
])
def test_several_steps_of_one_change_give_one_line(tmp_path, monkeypatch, steps, line):
    text = "I deleted the emails you asked about."
    shown = answer(tmp_path, monkeypatch, steps, text, ajax=True)
    if line == UNKNOWN and any(report is TRASHED for _, report in steps):
        line = "2 emails were moved to Trash. " + line
    assert shown == (f"{text}\n\n{line}" if line else text)
    assert is_outcome_note(line) or not line
    total = answer(tmp_path, monkeypatch, steps, "Done.")[0]
    assert total == (line or ("3 emails were moved to Trash." if len(steps[0][0][1]["uids"]) == 3
                              else "2 emails were moved to Trash."))


def test_a_correct_count_for_one_account_stays_and_the_total_follows(tmp_path, monkeypatch):
    steps = [(trash("1", "2", "3"), PART), (trash("1", "2", "3", account="Work"), THREE)]
    text = "I deleted the 3 emails from your Work account."
    total = "5 of 6 emails were moved to Trash."
    assert answer(tmp_path, monkeypatch, steps, text) == (text + "\n\n" + total, "")
    assert answer(tmp_path, monkeypatch, steps, text, ajax=True) == text + "\n\n" + total
    assert "6 emails were deleted" not in answer(tmp_path, monkeypatch, steps, "All 6 emails were deleted.")[0]


CHECK = Refused("Check the selection first, so nothing changed. Another account has emails with the same UIDs.")
NOT_FOUND = Refused("uid '99' was not returned by a successful email result or supplied by the user.")
WRONG_PLACE = Refused("The account or folder does not match the email that was found, so nothing changed.")
LISTED = (("mcp__email__search_emails", {"query": "Weekly Deals"}), "Found 6 email(s)")
NONE_MOVED = "No emails were moved to Trash for this request."


@pytest.mark.parametrize("steps, text, line", [
    ([LISTED, (trash("1", "2", "3"), CHECK), (trash("1", "2", "3", account="Work"), CHECK)],
     "All 6 emails from Weekly Deals have been deleted across both accounts.", NONE_MOVED),
    ([LISTED, (trash("99"), NOT_FOUND)], "All 2 emails from Weekly Deals have been deleted.", NONE_MOVED),
    ([LISTED], "All 2 emails from Weekly Deals have been deleted.", NONE_MOVED),
    ([LISTED, (trash("1"), CHECK)], "Done.", NONE_MOVED),
    ([LISTED, (trash("1"), CHECK)], "The emails are now in your Trash.", NONE_MOVED),
    ([LISTED], "I sent the email to Bob.", "No email was sent for this request."),
    ([LISTED, (SEND_BOB, Refused("This recipient was not asked for."))], "I sent the email to Bob.",
     "No email to bob@example.com was sent for this request."),
    ([LISTED, (trash("1", "2", "3"), THREE), (trash("1", "2", "3", account="Work"), CHECK)],
     "All 6 emails were deleted.", "3 of 6 emails were moved to Trash. The rest was not changed."),
])
def test_a_change_that_was_never_made_is_not_claimed(tmp_path, monkeypatch, steps, text, line):
    assert answer(tmp_path, monkeypatch, steps, text, ajax=True) == text + "\n\n" + line
    shown = answer(tmp_path, monkeypatch, steps, text)[0]
    assert text not in shown and line in shown


@pytest.mark.parametrize("steps, text", [
    # A refused call that was repeated or corrected.
    ([LISTED, (trash("1", "2"), CHECK), (trash("1", "2"), TRASHED)], "I deleted the emails."),
    ([LISTED, (trash("1", "2", "3"), CHECK), (trash("1", "2"), TRASHED)], "I deleted the emails."),
    ([LISTED, (trash("99"), NOT_FOUND), (trash("1", "2"), TRASHED)], "Done."),
    ([LISTED, (trash("1", "2"), TRASHED), (trash("99"), NOT_FOUND)], "I deleted the emails."),
    ([LISTED, (trash("1", "2", account="Work"), WRONG_PLACE), (trash("1", "2"), TRASHED)], "I deleted the emails."),
    ([(SEND_BOB, SENT), (SEND_BOB, Refused("That email was already sent."))], "I sent the email to Bob."),
    # No claim of this turn.
    ([LISTED, (trash("1", "2"), CHECK)], "Which account do you mean, Home or Work?"),
    ([LISTED, (trash("1", "2"), CHECK)], "I couldn't delete the emails."),
    ([LISTED, (trash("1", "2"), CHECK)], "Should I delete the emails from both accounts?"),
    ([LISTED], "These are the emails you deleted."),
    ([LISTED], "The emails were already deleted."),
    ([LISTED], "I found no emails from Weekly Deals."),
])
def test_a_refused_call_alone_adds_no_line(tmp_path, monkeypatch, steps, text):
    assert answer(tmp_path, monkeypatch, steps, text, ajax=True) == text
    assert NONE_MOVED not in answer(tmp_path, monkeypatch, steps, text)[0]


def test_a_question_about_deleted_mail_gets_no_line(tmp_path, monkeypatch):
    text = "These emails were deleted: Offers, More offers."
    assert answer(tmp_path, monkeypatch, [LISTED], text, ajax=True, request="question") == text


REPLY_BOSS = ("mcp__email__reply_to_email", {"uid": "42", "body": "I agree"})
REPLIED = "Replied to UID 42: 'Re: Budget → now' → ['boss@work.example']"
SEND_BOSS = (SEND, {"to": "boss@work.example", "subject": "Re: Budget → now", "body": "I agree"})
DRAFTED_BEFORE = Refused("A reply to this email was already drafted.")
CAROL = (SEND, {**SEND_BOB[1], "to": "carol@example.com"})


@pytest.mark.parametrize("steps", [
    [(SEND_BOSS, DRAFTED_BEFORE), (REPLY_BOSS, REPLIED)], [(REPLY_BOSS, REPLIED), (SEND_BOSS, DRAFTED_BEFORE)],
    [(SEND_BOSS, "Error: The email was not sent: refused"), (REPLY_BOSS, REPLIED)],
    [(SEND_BOSS, ACCOUNT_ERRORS[0]), (REPLY_BOSS, REPLIED)],
    [(REPLY_BOSS, "Error: The email was not sent: refused"), (SEND_BOSS, "Sent email to ['boss@work.example'] with subject 'x'.")],
])
def test_a_reply_is_the_same_email_as_a_refused_or_failed_send(tmp_path, monkeypatch, steps):
    text = "I sent your reply to Boss."
    assert answer(tmp_path, monkeypatch, steps, text, ajax=True) == text
    assert answer(tmp_path, monkeypatch, steps, text)[0] == text
    shown = answer(tmp_path, monkeypatch, steps, "Done.")[0]
    assert shown in {"The reply was sent.", "The email to boss@work.example was sent."}


def test_a_reply_does_not_hide_another_email(tmp_path, monkeypatch):
    failed = "Error: The email was not sent: refused"
    shown = answer(tmp_path, monkeypatch, [(CAROL, failed), (REPLY_BOSS, REPLIED)], "Done.", ajax=True)
    assert shown == "Done.\n\nThe email to carol@example.com was not sent."
    lunch = (SEND, {**SEND_BOSS[1], "subject": "Lunch"})
    assert "was not sent" in answer(tmp_path, monkeypatch, [(lunch, failed), (REPLY_BOSS, REPLIED)], "Done.", ajax=True)
    claim = "I sent both emails."
    shown = answer(tmp_path, monkeypatch, [(CAROL, CHECK), (REPLY_BOSS, REPLIED)], claim, ajax=True)
    assert shown == claim + "\n\nNo email to carol@example.com was sent for this request. The reply was sent."
    # The reply is the one that is unknown.
    lost = "Error: The email may have been sent: Connection unexpectedly closed."
    shown = answer(tmp_path, monkeypatch, [(SEND_BOSS, failed), (REPLY_BOSS, lost)], "Done.")[0]
    assert shown == MAYBE_SENT.replace("email to bob@example.com", "reply")


@pytest.mark.parametrize("steps", [[LISTED], [LISTED, (trash("1", "2"), CHECK), (SEND_BOSS, DRAFTED_BEFORE)]])
@pytest.mark.parametrize("text", [
    "Yes — the reply is in your Home Sent folder. The email was sent.",
    "Confirmed. All three Weekly Deals emails have been removed."])
def test_a_true_answer_about_an_earlier_change_gets_no_line(tmp_path, monkeypatch, steps, text):
    assert answer(tmp_path, monkeypatch, steps, text, ajax=True, request="question") == text
    assert "for this request" not in answer(tmp_path, monkeypatch, steps, text, request="question")[0]


@pytest.mark.parametrize("name", ["Home", "me@example.com", ""])
def test_two_names_of_one_account_are_not_two_accounts(tmp_path, monkeypatch, name):
    label = "Home <me@example.com>"   # The app puts the full name into the call that it runs.
    for first in (CHECK, NO_MATCH):
        steps = [LISTED, (trash("1", "2", account=name), first), (trash("1", "2", account=label), TRASHED)]
        assert answer(tmp_path, monkeypatch, steps, "I deleted the emails.")[0] == "I deleted the emails."
        assert answer(tmp_path, monkeypatch, steps, "I deleted the emails.", ajax=True) == "I deleted the emails."
    steps = [(trash("1", "2", "3", account=label), PART), (trash("1", "2", "3", account=name), NO_MATCH)]
    assert answer(tmp_path, monkeypatch, steps, "Done.")[0] == TWO_OF_THREE + REST


def test_quoted_subjects_count_as_emails(tmp_path, monkeypatch):
    text = 'Done — "Weekly Deals 11", "Weekly Deals 12", and "Weekly Deals 13" have been moved to Trash.'
    for steps in ([LISTED, (trash("11", "12", "13"), CHECK)], [LISTED]):
        assert answer(tmp_path, monkeypatch, steps, text, ajax=True) == text + "\n\n" + NONE_MOVED
    assert answer(tmp_path, monkeypatch, [LISTED, (trash("11", "12", "13"), THREE)], text, ajax=True) == text
    received = '"Offers" was sent to you by Weekly Deals.'
    assert answer(tmp_path, monkeypatch, [LISTED], received, ajax=True) == received


@pytest.mark.parametrize("kind, requests", [
    ("change", ["Delete the emails from Weekly Deals", "Can you archive the newsletters?", "yes, delete them",
                "Find the emails from Weekly Deals and delete them", "Move them to the trash please",
                "Hi Ajax! Please delete the emails", "I want you to move them to the trash",
                "Reply to Boss that I agree", "Delete the Weekly Deals emails. Did it work?"]),
    ("question", ["Show me the emails I deleted this week", "Did you delete them?", "List the emails I sent to Bob",
                  "Which emails did you archive?", "What is in my inbox?", "Tell me if my reply to Boss went out.",
                  "Please check that the delete worked.", "Could you check if the emails were deleted?",
                  "Let me know whether the delete went through", "Did my reply to Boss go out?",
                  "Did you delete and archive them?", "Was the reply sent? I can't see it."]),
    ("", ["Make sure the archive worked", "Delete worked?", "Reply to Boss went out?", "Clean up my inbox",
          "I asked you to delete them. Did that work?", "Tell Boss I agree"]),
])
def test_an_order_to_change_mail_is_told_from_a_question(kind, requests):
    assert {text: mail_request(text) for text in requests} == dict.fromkeys(requests, kind)


@pytest.mark.parametrize("first", [ACCOUNT_ERRORS[0], "Error: The email was not sent: Connection refused"])
def test_an_unknown_second_try_stands_alone(tmp_path, monkeypatch, first):
    lost = "Error: The email may have been sent: Connection unexpectedly closed."
    other = (SEND, {**SEND_BOB[1], "subject": "Hi", "body": "hi"})
    for second in (SEND_BOB, other):
        for ajax in (True, False):
            shown = answer(tmp_path, monkeypatch, [(SEND_BOB, first), (second, lost)], "Done.", ajax=ajax)
            assert (shown if ajax else shown[0]) == ("Done.\n\n" if ajax else "") + MAYBE_SENT
    reply = ("mcp__email__reply_to_email", {"uid": "42", "body": "hello"})
    shown = answer(tmp_path, monkeypatch, [(reply, first), (reply, lost)], "Done.")[0]
    assert "was not sent" not in shown and "not known" in shown
    carol = (SEND, {**SEND_BOB[1], "to": "carol@example.com"})
    shown = answer(tmp_path, monkeypatch, [(SEND_BOB, first), (carol, lost)], "Done.")[0]
    assert "The email to bob@example.com was not sent." in shown and "carol@example.com was sent" in shown


def test_marking_the_same_emails_twice_counts_once(tmp_path, monkeypatch):
    read = (BULK, {"action": "mark_read", "uids": ["1", "2"]})
    steps = [(read, "Done — 2 email(s) marked read.")] * 2
    assert answer(tmp_path, monkeypatch, steps, "Done.")[0] == "2 emails were marked as read."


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


def test_the_question_survives_on_the_same_line_as_a_similar_sentence():
    line = "The email was not moved to Trash because there is no Trash folder. Should I delete it permanently?"
    for text in (line, "No emails were moved to Trash. Should I delete them permanently?"):
        assert _request("yes", text).endswith("permanently?")


@pytest.mark.parametrize("state", MailState)
@pytest.mark.parametrize("operation", ["send", "draft", *_RESULTS])
def test_every_note_of_the_app_is_recognised(operation, state):
    for changed, requested in ((1, 1), (1, 2), (2, 3)):
        for recipient in ("", "bob.smith@example.co.uk") if operation in {"send", "draft"} else ("",):
            if operation in _RESULTS and state is MailState.WAITING:
                continue
            fact = _fact(MailOutcome(operation, state, changed, requested, recipient=recipient))
            assert is_outcome_note(fact) and is_outcome_note(fact + " 2 emails were archived.")
            assert not is_outcome_note(fact + " Shall I go on?")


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


@pytest.mark.parametrize("tool, arguments", [
    (SEND, SEND_BOB[1]), ("mcp__email__reply_to_email", {"uid": "42", "body": "hello"}), DELETE_TWO, ARCHIVE_TWO,
    ("mcp__email__delete_email", {"uid": "42"}), ("mcp__email__archive_email", {"uid": "42"}),
    (BULK, {"action": "delete", "permanent": True, "uids": ["41"]}), (BULK, {"action": "mark_read", "all_unread": True}),
    ("mcp__email__mark_email_read", {"uid": "42"}),
])
@pytest.mark.parametrize("fails", ["account", "connection", "nothing"])
def test_a_failure_before_the_mail_server_is_reached_changed_nothing(monkeypatch, tool, arguments, fails):
    """The same call stays unknown when the connection is lost after that."""
    class Lost(Imap):
        def select(self, *args, **kwargs):
            return "OK", []

        def uid(self, command, *args):
            if command == "FETCH" and "BODY" in str(args):
                return "OK", [(b"1", b"From: bob@example.com\r\nSubject: Hi\r\n\r\nHi")]
            if command in {"FETCH", "SEARCH"}:
                return "OK", [b"1 (UID 41)", b"2 (UID 42)"] if command == "FETCH" else [b"41 42"]
            raise OSError("connection lost")

    def config(account=None):
        if fails == "account":
            raise email_server._MailAccountError("Email account not found for selector 'x'. Available accounts: Home")
        return {"trash_folder": "Trash", "archive_folder": "Archive", "from_address": "me@example.com",
                "smtp_host": "mail.example", "smtp_user": "me", "smtp_password": "x"}

    def connect(account=None, cfg=None):
        config(account)
        if fails == "connection":
            raise ConnectionRefusedError("refused")
        return Lost()

    for name, value in {
        "_clear_email_list_cache": lambda: None, "_read_accounts_from_db": lambda: [], "_list_accounts_raw": lambda: [],
        "_mcp_owner_required": lambda rows: False, "_read_agent_email_confirm_setting": lambda: False,
        "_fixture_email_enabled": lambda: False, "_load_config": config, "_imap_connect": connect,
        "_resolve_send_config": lambda account: (account, config()),
        "_smtp_connect": lambda *args, **kwargs: connect() and Smtp(smtplib.SMTPServerDisconnected("gone")),
        "_resolve_folder": lambda conn, folder, role: folder, "_note_subjects": lambda *args: None,
    }.items():
        monkeypatch.setattr(email_server, name, value)
    report = asyncio.run(email_server.call_tool(tool.removeprefix("mcp__email__"), arguments))[0].text
    state = mail_outcome(tool, arguments, report, succeeded=not report.startswith("Error:")).state
    if fails != "nothing":
        assert state is MailState.UNCHANGED, report
    elif not arguments.get("permanent") and not tool.endswith("mark_email_read"):
        # Those two turn a lost connection into "failed" themselves.
        assert state is MailState.UNKNOWN, report
