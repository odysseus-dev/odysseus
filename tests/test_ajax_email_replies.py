"""Ajax answers the email in the chat with the reply tool, and writes one reply per request."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.email_targets import AFTER_FAILED_MOVE, asks_for_reply, asks_for_separate_email
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

FOUND = """Found 2 emails:

1. **Offers**
   From: Weekly Deals <deals@example.com>
   UID: 41
   Folder: INBOX
   Account: Home <me@home.example>
2. **Statement**
   From: Bank <bank@example.com>
   UID: 42
   Folder: INBOX
   Account: Home <me@home.example>"""
REPLY_TOOLS = {"draft_email_reply", "reply_to_email"}
REPLY = ("reply_to_email", {"uid": "41", "body": "Thanks"})
REPLY_AGAIN = ("reply_to_email", {"uid": "41", "body": "Thank you"})
DRAFT = ("draft_email_reply", {"uid": "41", "body": "Thanks"})
DRAFT_AGAIN = ("draft_email_reply", {"uid": "41", "body": "Thank you", "account": "me@home.example"})
OTHER_DRAFT = ("draft_email_reply", {"uid": "42", "body": "Thanks"})
NEW_SEND = ("send_email", {"to": "deals@example.com", "subject": "Re: Offers", "body": "Thanks"})
NEW_DRAFT = ("draft_email", {"to": "deals@example.com", "subject": "Re: Offers", "body": "Thanks"})
SEPARATE = ("draft_email", {"to": "deals@example.com", "subject": "Your new address", "body": "Where are you now?"})
TO_ANNA = ("draft_email", {"to": "anna@example.com", "subject": "Offers", "body": "Look"})


def _earlier(tool="search_emails", result=FOUND, said="Find the latest offers", answer="Found 2."):
    turn = [{"role": "user", "content": said},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "earlier", "type": "function", "function": {"name": tool, "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "earlier", "content": json.dumps({"stdout": result, "exit_code": 0})},
            {"role": "assistant", "content": answer}]
    return [{"role": "user", "content": said, "metadata": {}},
            {"role": "assistant", "content": answer, "metadata": {"clean_v3_turn": turn}}]


def _chat(monkeypatch, said, steps=(), history=None, confirm=True, failed=None, result=None, requests=None):
    """Play one turn. Returns the offered tools, the calls that ran and all events as text.

    ``failed`` is what the email server says to every send, ``result`` what every call returns.
    """
    endpoint = "http://model.invalid/v1/chat/completions"
    script, executed = list(steps), []
    requests = [] if requests is None else requests

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        requests.append(request)
        delta = {"content": "Your reply is ready."}
        if script and request.get("tools"):
            name, args = script.pop(0)
            delta = {"tool_calls": [{"index": 0, "id": f"call{len(requests)}", "type": "function",
                                     "function": {"name": name, "arguments": json.dumps(args)}}]}

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]})
                yield "data: " + json.dumps({"choices": [{
                    "index": 0, "delta": {}, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        executed.append((block.tool_type, json.loads(block.content)))
        if result:
            return block.tool_type, result
        tool = preview.canonical(block.tool_type)
        sent = {"reply_to_email": "Replied to UID 41: 'Re: Offers'", "send_email": "Sent email to deals@example.com"}
        if failed and tool in sent:
            return block.tool_type, {"error": failed, "exit_code": 1}
        return block.tool_type, {"stdout": sent.get(tool, "Done"), "exit_code": 0}

    import src.settings as settings
    stored = settings.get_setting
    monkeypatch.setattr(settings, "get_setting", lambda key, *args, **options: (
        confirm if key == "agent_email_confirm" else stored(key, *args, **options)))
    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_admin_full_access_enabled", lambda owner: True)
    contract = resolve_turn_contract(capabilities={"email"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract, max_rounds=8,
            messages=[{"role": "user", "content": said}], session_id=None, owner="tester",
            history_session=SimpleNamespace(history=_earlier() if history is None else history),
            disabled_tools=set(), tool_policy=None,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    text = "".join(asyncio.run(run()))
    offered = {preview.canonical(tool["function"]["name"]) for tool in requests[0].get("tools") or ()}
    return offered, [(preview.canonical(tool), args.get("uid") or args.get("to")) for tool, args in executed], text


@pytest.mark.parametrize("said", ["Reply to it saying thanks", "Reply to it", "Respond to them", "answer that one"])
def test_reply_tools_are_there_when_the_chat_is_about_an_email(monkeypatch, said):
    assert REPLY_TOOLS <= _chat(monkeypatch, said)[0]


def test_the_answer_to_a_question_about_the_reply_keeps_the_tools(monkeypatch):
    asked = [*_earlier(), {"role": "user", "content": "Reply to it"},
             {"role": "assistant", "content": "What should the reply say?", "metadata": {}}]
    assert REPLY_TOOLS <= _chat(monkeypatch, "that I agree", history=asked)[0]
    assert not REPLY_TOOLS & _chat(monkeypatch, "that I agree")[0]


@pytest.mark.parametrize("said, history", [
    ("Reply to it", _earlier("manage_notes", "1 note", "Show my notes")),
    ("Reply to it", []),
    ("Summarize it", None),
    ("Reply to me in French", None),
])
def test_other_turns_do_not_get_the_reply_tools(monkeypatch, said, history):
    assert not REPLY_TOOLS & _chat(monkeypatch, said, history=history)[0]


@pytest.mark.parametrize("new, reply", [(NEW_SEND, REPLY), (NEW_DRAFT, DRAFT)])
def test_a_reply_is_not_written_as_a_new_email(monkeypatch, new, reply):
    _, ran, text = _chat(monkeypatch, "Reply to that email saying thanks", [new, reply])
    assert ran == [(reply[0], "41")]
    assert f"{reply[0]} with the uid" in text and "UID 41" in text and "UID 42" not in text


def test_the_model_can_insist_on_a_new_email_once_it_was_told(monkeypatch):
    assert _chat(monkeypatch, "Reply to that email", [NEW_DRAFT, NEW_DRAFT])[1] == [("draft_email", "deals@example.com")]


@pytest.mark.parametrize("said, step", [
    ("Reply to that email, and draft an email to anna@example.com", TO_ANNA),
    ("Write a new email to deals@example.com", NEW_DRAFT),
    ("Don't reply, draft a new email to deals@example.com", NEW_DRAFT),
])
def test_a_new_email_is_left_alone(monkeypatch, said, step):
    assert _chat(monkeypatch, said, [step])[1] == [(step[0], step[1]["to"])]


@pytest.mark.parametrize("steps, ran", [
    ([DRAFT, DRAFT_AGAIN, DRAFT, DRAFT_AGAIN], [DRAFT]),
    ([REPLY, REPLY_AGAIN], [REPLY]),
    ([DRAFT, REPLY], [DRAFT]),
    ([REPLY, DRAFT], [REPLY]),
    ([DRAFT, NEW_DRAFT], [DRAFT]),
    ([REPLY, NEW_SEND], [REPLY]),
    ([DRAFT, OTHER_DRAFT], [DRAFT, OTHER_DRAFT]),
])
def test_one_request_leaves_one_reply_per_email(monkeypatch, steps, ran):
    _, executed, text = _chat(monkeypatch, "Reply to that email saying thanks", steps)
    assert executed == [(tool, args["uid"]) for tool, args in ran]
    assert (preview.EMAIL_ALREADY_WRITTEN in text) is (len(steps) > len(ran))


@pytest.mark.parametrize("also", [
    "and also write a separate new email to deals@example.com asking for the new address",
    "then send them another email asking for the new address",
])
@pytest.mark.parametrize("steps, ran", [
    ([DRAFT, SEPARATE], [DRAFT, SEPARATE]),
    ([REPLY, SEPARATE], [REPLY, SEPARATE]),
    ([SEPARATE, DRAFT, SEPARATE], [DRAFT, SEPARATE]),
    # The reply's subject on the second email is questioned once, and the model can correct it.
    ([DRAFT, NEW_DRAFT, SEPARATE], [DRAFT, SEPARATE]),
    ([DRAFT, SEPARATE, SEPARATE], [DRAFT, SEPARATE]),
])
def test_a_separate_email_to_the_same_person_is_written_too(monkeypatch, also, steps, ran):
    executed = _chat(monkeypatch, "Reply to that email saying thanks, " + also, steps)[1]
    assert executed == [(tool, args.get("uid") or args["to"]) for tool, args in ran]


def test_a_second_email_nobody_asked_for_is_questioned_once(monkeypatch):
    said = "Reply to that email saying thanks"
    _, ran, text = _chat(monkeypatch, said, [DRAFT, SEPARATE])
    assert len(ran) == 1 and "already written, so this email was not" in text
    assert len(_chat(monkeypatch, said, [DRAFT, SEPARATE, SEPARATE])[1]) == 2


@pytest.mark.parametrize("said", ["Reply to that new email", "Write back to the new message", "Send a reply to the second email"])
def test_naming_a_new_email_is_not_asking_for_one(said):
    assert not asks_for_separate_email(said)


@pytest.mark.parametrize("again", [
    REPLY_AGAIN, NEW_SEND, ("reply_to_email", {"uid": "42", "body": "Thanks"}),
    ("send_email", {"to": "anna@example.com", "subject": "Offers", "body": "Look"})])
def test_nothing_more_is_sent_after_a_reply_with_an_unknown_result(monkeypatch, again):
    lost = "Error: The email may have been sent: Connection unexpectedly closed."
    _, ran, text = _chat(monkeypatch, "Reply to that email saying thanks", [REPLY, again], confirm=False, failed=lost)
    assert ran == [("reply_to_email", "41")]
    assert "may already have arrived" in text and "Check its arguments" not in text


def test_a_reply_that_certainly_was_not_sent_can_be_sent_again(monkeypatch):
    refused = "Error: The email was not sent: Connection refused"
    _, ran, text = _chat(monkeypatch, "Reply to that email saying thanks", [REPLY, REPLY_AGAIN], confirm=False, failed=refused)
    assert ran == [("reply_to_email", "41")] * 2 and "may already have arrived" not in text


def test_without_confirmation_a_draft_can_be_sent_but_nothing_goes_out_twice(monkeypatch):
    said = "Reply to that email saying thanks"
    assert len(_chat(monkeypatch, said, [DRAFT, REPLY], confirm=False)[1]) == 2
    _, ran, text = _chat(monkeypatch, said, [REPLY, REPLY_AGAIN], confirm=False)
    assert len(ran) == 1 and preview.EMAIL_ALREADY_SENT in text


@pytest.mark.parametrize("said, before, asked, expected", [
    ("Reply to my boss saying yes", "", "", True),
    ("Write back that I agree", "", "", True),
    ("Instead of replying, archive it", "", "", False),
    ("Say thanks", "What should I say?", "Reply to it", True),
    ("Say thanks", "The reply is ready.", "Reply to it", False),
    ("Don't reply", "What should I say?", "Reply to it", False),
])
def test_what_counts_as_asking_for_a_reply(said, before, asked, expected):
    assert asks_for_reply(said, before, asked) is expected


def test_ajax_answers_after_a_delete_failed_instead_of_trying_everything(monkeypatch):
    tries = [("delete_email", {"uid": "41"}), ("bulk_email", {"action": "archive", "uids": ["41"]}),
             ("bulk_email", {"action": "delete", "uids": ["41"]}), ("archive_email", {"uid": "41"}),
             ("bulk_email", {"action": "mark_read", "uids": ["41"]})]
    _, ran, text = _chat(monkeypatch, "Delete that email", tries,
                         result={"error": "Error: no Trash folder", "exit_code": 1})
    assert ran == [("delete_email", "41")]
    refused = [line for line in text.splitlines() if line.startswith('data: {"type": "tool_output"') and AFTER_FAILED_MOVE in line]
    assert len(refused) == 2
    assert "Your reply is ready." in text


@pytest.mark.parametrize("error, told, not_told", [
    ("Error: Failed to move the email: this mailbox has no Trash folder.", "still where it was", "not known"),
    ("Error: timed out", "the result is not known", "still where it was"),
])
def test_ajax_is_told_what_is_known_about_the_failed_delete(monkeypatch, error, told, not_told):
    requests = []
    tries = [("delete_email", {"uid": "41"}), ("archive_email", {"uid": "41"}), ("archive_email", {"uid": "41"})]
    _chat(monkeypatch, "Delete that email", tries, result={"error": error, "exit_code": 1}, requests=requests)
    last = json.dumps(requests[-1]["messages"])
    assert told in last and not_told not in last
