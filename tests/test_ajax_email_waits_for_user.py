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

STAGED = "Draft staged for approval (pending id: 1). Nothing has been sent yet."
OTHER_WAYS = {"python", "bash", "app_api"}
SEND = ("send_email", {"to": "anna@example.com", "subject": "Lunch", "body": "Noon works."})
SEND_BOB = ("send_email", {"to": "bob@example.com", "subject": "Lunch", "body": "Noon works."})
PYTHON = ("python", {"code": "print(6 * 7)"})
ASK = "Send an email to anna@example.com saying noon works"


def _earlier(result=STAGED, answer="It is ready. Would you like me to send it now?"):
    turn = [{"role": "user", "content": ASK},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "earlier", "type": "function", "function": {"name": "send_email", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "earlier", "content": json.dumps({"stdout": result, "exit_code": 0})},
            {"role": "assistant", "content": answer}]
    return [{"role": "user", "content": ASK, "metadata": {}},
            {"role": "assistant", "content": answer, "metadata": {"clean_v3_turn": turn}}]


def _chat(monkeypatch, said, steps=(), history=(), result=STAGED, model_name="Ajax"):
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
        return block.tool_type, {"stdout": result if name == "send_email" else "42", "exit_code": 0}

    import src.settings as settings
    stored = settings.get_setting
    monkeypatch.setattr(settings, "get_setting", lambda key, *args, **options: (
        result == STAGED if key == "agent_email_confirm" else stored(key, *args, **options)))
    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_admin_full_access_enabled", lambda owner: True)
    contract = resolve_turn_contract(
        capabilities={"email", "shell_files", "cookbook_admin"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        async for _ in preview.stream_preview(
                endpoint_url=endpoint, model=model_name, headers={}, turn_contract=contract, max_rounds=8,
                messages=[{"role": "user", "content": said}], session_id=None, owner="tester",
                history_session=SimpleNamespace(history=list(history)), disabled_tools=set(), tool_policy=None,
                context_resolution=ContextResolution(
                    32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model=model_name)):
            pass

    asyncio.run(run())
    offered = [{preview.canonical(tool["function"]["name"]) for tool in request.get("tools") or ()}
               for request in requests]
    return offered, executed, requests


def test_no_other_way_to_send_is_offered_once_an_email_waits(monkeypatch):
    offered, ran, _ = _chat(monkeypatch, ASK, [SEND])
    assert OTHER_WAYS & offered[0]
    assert ran == ["send_email"] and not OTHER_WAYS & offered[1]


def test_a_second_email_can_still_be_written(monkeypatch):
    said = "Send an email to anna@example.com and one to bob@example.com saying noon works"
    offered, ran, _ = _chat(monkeypatch, said, [SEND, SEND_BOB])
    assert ran == ["send_email", "send_email"]
    assert "send_email" in offered[1] and not OTHER_WAYS & offered[2]


@pytest.mark.parametrize("said, steps, result", [
    (ASK + ", then run my script", [SEND], STAGED),
    (ASK, [SEND], "Sent email to anna@example.com"),
    (ASK, [PYTHON, SEND], STAGED),
])
def test_scripts_stay_when_the_request_or_the_work_needs_them(monkeypatch, said, steps, result):
    assert "python" in _chat(monkeypatch, said, steps, result=result)[0][len(steps)]


def test_the_menu_is_not_a_new_limit_on_scripts(monkeypatch):
    assert _chat(monkeypatch, ASK, [SEND, PYTHON])[1] == ["send_email", "python"]


def test_other_models_keep_their_menu(monkeypatch):
    offered = _chat(monkeypatch, ASK, [SEND], model_name="other-model")[0]
    assert OTHER_WAYS & offered[0] == OTHER_WAYS & offered[1]


@pytest.mark.parametrize("said", ["Send it", "Yes, send it now", "yes"])
def test_an_order_to_send_the_waiting_email_does_not_open_another_way(monkeypatch, said):
    offered, _, requests = _chat(monkeypatch, said, history=_earlier())
    assert not OTHER_WAYS & offered[0]
    assert "waiting for the user's approval" in requests[0]["messages"][0]["content"]


@pytest.mark.parametrize("said, history, expected", [
    ("Send it", _earlier(), True),
    ("ok please send that email now!", _earlier(), True),
    ("yes please", _earlier(), True),
    ("yes please", _earlier(answer="It is waiting. Anything else?"), False),
    ("Send it to Bob as well", _earlier(), False),
    ("Run my script", _earlier(), False),
    ("Send it", _earlier(result="Sent email to anna@example.com"), False),
    ("Send it", [], False),
])
def test_what_counts_as_an_order_for_the_waiting_email(said, history, expected):
    from src.email_targets import orders_staged_email

    assert orders_staged_email(said, SimpleNamespace(history=history)) is expected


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
