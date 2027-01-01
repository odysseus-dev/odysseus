"""An email that waits for the user's approval stays there: Ajax says so and is not offered another way to send it."""
import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

import mcp_servers.email_server as email_server
from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

DRAFTED = "Created Odysseus email draft [Lunch](#document-1) (document ID: 1) from Home. It has not been sent."
SENT = "Sent email to anna@example.com"
STAGED = "Draft staged for approval (pending id: 1). Nothing has been sent yet."
OTHER_WAYS = {"python", "bash", "host_shell", "app_api", "api_call", "send_to_session"}
SEND = ("send_email", {"to": "anna@example.com", "subject": "Lunch", "body": "Noon works."})
DRAFT = ("draft_email", SEND[1])
SEND_BOB = ("send_email", {"to": "bob@example.com", "subject": "Lunch", "body": "Noon works."})
PYTHON = ("python", {"code": "print(6 * 7)"})
ASK = "Send an email to anna@example.com saying noon works"


def _earlier(result=STAGED, answer="It is ready. Would you like me to send it now?"):
    turn = [{"role": "user", "content": ASK},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "earlier", "type": "function", "function": {"name": "send_email", "arguments": json.dumps(SEND[1])}}]},
            {"role": "tool", "tool_call_id": "earlier", "content": json.dumps({"stdout": result, "exit_code": 0})},
            {"role": "assistant", "content": answer}]
    return [{"role": "user", "content": ASK, "metadata": {}},
            {"role": "assistant", "content": answer, "metadata": {"clean_v3_turn": turn}}]


def _chat(monkeypatch, said, steps=(), history=(), result=STAGED, model_name="Ajax", confirm=True):
    """Play one turn with Full Access. Returns the tools offered in each round, the calls that ran and the requests."""
    endpoint = "http://model.invalid/v1/chat/completions"
    script, requests, executed = list(steps), [], []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        requests.append(json.loads(json.dumps(request)))
        delta = {"content": "The email is waiting for your approval."}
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
        name = preview.canonical(block.tool_type)
        executed.append(name)
        return block.tool_type, {"stdout": {"send_email": result, "draft_email": DRAFTED}.get(name, "42"), "exit_code": 0}

    import src.settings as settings
    stored = settings.get_setting
    monkeypatch.setattr(settings, "get_setting", lambda key, *args, **options: (
        confirm if key == "agent_email_confirm" else stored(key, *args, **options)))
    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_admin_full_access_enabled", lambda owner: True)
    contract = resolve_turn_contract(
        capabilities={"email", "shell_files", "cookbook_admin", "documents"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    answers = []

    async def run():
        async for chunk in preview.stream_preview(
                endpoint_url=endpoint, model=model_name, headers={}, turn_contract=contract, max_rounds=8,
                messages=[{"role": "user", "content": said}], session_id=None, owner="tester",
                history_session=SimpleNamespace(history=list(history)), disabled_tools=set(), tool_policy=None,
                context_resolution=ContextResolution(
                    32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model=model_name)):
            if '"final_response"' in chunk:
                answers.append(json.loads(chunk.removeprefix("data: "))["content"])

    asyncio.run(run())
    offered = [{preview.canonical(tool["function"]["name"]) for tool in request.get("tools") or ()}
               for request in requests]
    return offered, executed, requests if requests else answers


@pytest.mark.parametrize("step", [SEND, DRAFT])
def test_no_other_way_to_send_is_offered_once_an_email_waits(monkeypatch, step):
    offered, ran, _ = _chat(monkeypatch, ASK, [step])
    assert OTHER_WAYS & offered[0]
    assert ran == [step[0]] and not OTHER_WAYS & offered[1]


def test_a_second_email_can_still_be_written(monkeypatch):
    said = "Send an email to anna@example.com and one to bob@example.com saying noon works"
    offered, ran, _ = _chat(monkeypatch, said, [SEND, SEND_BOB])
    assert ran == ["send_email", "send_email"]
    assert "send_email" in offered[1] and not OTHER_WAYS & offered[2]


@pytest.mark.parametrize("said, scripts", [
    (ASK + ", then run my script", True),
    (ASK + ". Then check the log file", True),
    ("Run my script and send an email to anna@example.com saying it works", True),
    ("Send an email to anna@example.com saying I will run late", False),
    ("Send an email to anna@example.com saying I will run the tests and check the code", False),
    ("Send an email to anna@example.com with the subject API files, saying the shell script works", False),
    ('Email anna@example.com "Please run the script"', False),
    ("Email anna@example.com: I will run the tests tomorrow, please check the data.", False),
    ("Send an email to anna@example.com with this: please use the new code", False),
    ("Email anna@example.com: noon works. Then run my script", True),
])
def test_only_an_order_outside_the_email_keeps_the_scripts(monkeypatch, said, scripts):
    assert ("python" in _chat(monkeypatch, said, [SEND])[0][1]) is scripts


def test_an_earlier_script_does_not_keep_the_scripts(monkeypatch):
    assert not OTHER_WAYS & _chat(monkeypatch, ASK, [PYTHON, SEND])[0][2]


def test_a_sent_email_changes_nothing(monkeypatch):
    offered, ran, _ = _chat(monkeypatch, ASK, [DRAFT, SEND], result=SENT, confirm=False)
    assert ran == ["draft_email", "send_email"]
    assert "send_email" in offered[1] and "python" in offered[2]


def test_the_menu_is_not_a_new_limit_on_scripts(monkeypatch):
    assert _chat(monkeypatch, ASK, [SEND, PYTHON])[1] == ["send_email", "python"]


def test_other_models_keep_their_menu(monkeypatch):
    offered = _chat(monkeypatch, ASK, [SEND], model_name="other-model")[0]
    assert OTHER_WAYS & offered[0] == OTHER_WAYS & offered[1]


@pytest.mark.parametrize("result, expected", [(STAGED, "waiting for your approval"), (DRAFTED, "[the draft](#document-1)")])
@pytest.mark.parametrize("said", [
    "Send it now", "yes", "Go ahead", "Try again", "Send it to her now", "Please send it, it's urgent", "Send the email!",
    "It hasn't arrived, please send it now", "Anna didn’t get it. Send it again", "Send the Lunch email to Anna",
    "Looks good, send it", "OK, ship it", "Perfect, send it please", "Anna didn't get it", "It never arrived",
    "Why is it not sent?", "Did the script send it?", "Use a script to send it", "Do it another way", "Envoie-le maintenant",
])
def test_the_app_answers_a_message_that_is_only_about_sending(monkeypatch, said, result, expected):
    offered, ran, answers = _chat(monkeypatch, said, [PYTHON], history=_earlier(result))
    assert not offered and not ran
    assert len(answers) == 1 and "I have not sent it" in answers[0] and expected in answers[0]


@pytest.mark.parametrize("said", [
    "Send it to Bob instead", "Send an email to Anna", "Change the subject to Dinner and send it", "Delete it",
    "Send it, I need to run", "Thanks", "Do I have mail?", "Did I get mail?", "Get my mail", "Has my mail arrived?",
    "Do I still have to reply to Anna?", "Did Anna send the email?", "Did she approve it?",
])
def test_ajax_answers_anything_else_without_another_way_to_send(monkeypatch, said):
    offered, _, requests = _chat(monkeypatch, said, history=_earlier(DRAFTED, "The draft is waiting for you."))
    assert offered and not OTHER_WAYS & offered[0]
    assert "only the user can send it" in requests[0]["messages"][0]["content"]


@pytest.mark.parametrize("result", [
    "Created Odysseus reply draft [Re: Lunch](#document-1) for UID 1", "Generated AI reply and created Odysseus compose draft [Re: Lunch](#document-1)"])
def test_every_kind_of_draft_waits(monkeypatch, result):
    assert "#document-1" in _chat(monkeypatch, "Send it now", history=_earlier(result))[2][0]


def _actions(request, tool):
    return next((set(item["function"]["parameters"]["properties"]["action"]["enum"]) for item in request["tools"]
                 if preview.canonical(item["function"]["name"]) == tool), set())


@pytest.mark.parametrize("said, removes", [
    ("Brilliant wording, send it", False), ("Change the subject to Dinner and send it", False),
    ("Send it to Bob and delete the draft", True), ("Archive the emails from Weekly Deals", True),
])
def test_an_unknown_send_it_cannot_remove_anything(monkeypatch, said, removes):
    offered, ran, requests = _chat(
        monkeypatch, said, [("manage_documents", {"action": "delete", "document_id": "1"})], history=_earlier(DRAFTED))
    assert ("delete_email" in offered[0]) is removes
    assert ("delete" in _actions(requests[0], "manage_documents")) is removes
    assert ("tidy" in _actions(requests[0], "manage_documents")) is removes
    assert "read" in _actions(requests[0], "manage_documents")
    assert ran == (["manage_documents"] if removes else [])


@pytest.mark.parametrize("said", ["Try again", "Try the script again", "Go ahead"])
def test_try_again_after_other_work_goes_to_ajax(monkeypatch, said):
    history = _earlier(STAGED, "The script failed. The email is waiting for your approval.")
    assert _chat(monkeypatch, said, history=history)[0]
    history[-1]["content"] = "The email is waiting for your approval."
    history[-1]["metadata"]["clean_v3_turn"][1]["tool_calls"].append(
        {"id": "script", "type": "function", "function": {"name": "python", "arguments": "{}"}})
    offered = _chat(monkeypatch, said, history=history)[0]
    assert offered and ("python" in offered[0]) is ("script" in said)


def test_a_waiting_email_and_an_open_draft_are_both_named(monkeypatch):
    history = _earlier(DRAFTED)
    history[-1]["metadata"]["clean_v3_turn"].insert(
        3, {"role": "tool", "tool_call_id": "second", "content": json.dumps({"stdout": STAGED, "exit_code": 0})})
    answer = _chat(monkeypatch, "Send them both now", history=history)[2][0]
    assert "waiting for your approval" in answer and "#document-1" in answer


def test_yes_answers_the_last_question(monkeypatch):
    history = _earlier(DRAFTED, "The draft is waiting for you. Shall I also add the lunch to your calendar?")
    assert _chat(monkeypatch, "yes", history=history)[0]


def test_an_email_still_waits_after_other_work(monkeypatch):
    history = [*_earlier(DRAFTED), *_earlier("3 notes", answer="You have 3 notes.")]
    assert _chat(monkeypatch, "Send it now", history=history)[0] == []
    assert _chat(monkeypatch, "yes", history=history)[0]


@pytest.mark.parametrize("said, writes", [
    ("Email boss@example.com: I will run the tests tomorrow", True),
    ("Please mail Anna that noon works", True),
    ("Send boss@example.com this: noon works", True),
    ("Run the tests and email me the result", True),
    ("Show the email from Anna", False),
    ("Email accounts: which ones do I have?", False),
    ("Who is boss@example.com?", False),
])
def test_email_as_an_order_offers_the_email_tools(monkeypatch, said, writes):
    assert ("send_email" in _chat(monkeypatch, said)[0][0]) is writes


@pytest.mark.parametrize("said", ["Run my script", "Why does my Python code fail?", "Read the csv file and count the rows"])
def test_other_work_keeps_the_scripts_while_an_email_waits(monkeypatch, said):
    assert "python" in _chat(monkeypatch, said, history=_earlier(DRAFTED))[0][0]


@pytest.mark.parametrize("history", [(), _earlier(SENT), [*_earlier(DRAFTED), *_earlier(SENT)]])
def test_without_a_waiting_email_nothing_changes(monkeypatch, history):
    offered, _, requests = _chat(monkeypatch, "Try again", history=history)
    assert "only the user can send it" not in requests[0]["messages"][0]["content"]
    assert "python" in offered[0]


def test_without_confirmation_a_draft_can_be_sent_with_the_email_tool(monkeypatch):
    offered, ran, _ = _chat(monkeypatch, "Send it now", [SEND], history=_earlier(DRAFTED), result=SENT, confirm=False)
    assert "send_email" in offered[0] and not OTHER_WAYS & offered[0] and ran == ["send_email"]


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
