"""Once a turn has looked in the mailbox, the tools that draft an email are offered too."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

DRAFTS = {"draft_email", "draft_email_reply"}
SENDERS = {"reply_to_email", "send_email"}


@pytest.mark.parametrize("step, offered_after", [
    (("search_emails", {"query": "Anna"}), True),
    (("manage_notes", {"action": "list"}), False),
])
@pytest.mark.parametrize("text", ["Reply to Anna that Friday works", "Svara Anna att fredag passar"])
def test_writers_follow_a_mailbox_lookup(monkeypatch, text, step, offered_after):
    endpoint = "http://model.invalid/v1/chat/completions"
    steps, menus = [step], []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        menus.append({preview.canonical(schema["function"]["name"]) for schema in request.get("tools") or []})
        call = steps.pop(0) if steps else None
        delta = {"content": "Should I say Friday at 12?"} if call is None else {"tool_calls": [
            {"index": 0, "id": "call0", "type": "function",
             "function": {"name": call[0], "arguments": json.dumps(call[1])}}]}

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]})
                reason = "tool_calls" if "tool_calls" in delta else "stop"
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        return block.tool_type, {"stdout": "Found 1 email from anna@example.com, UID 16, folder INBOX", "exit_code": 0}

    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "is_odysseus_merged_tools_model", lambda name: False)
    contract = resolve_turn_contract(
        capabilities={"email", "notes"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": text}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=4,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    asyncio.run(chat())
    assert not (DRAFTS | SENDERS) & menus[0]
    assert len(menus) > 1
    assert (DRAFTS <= menus[1]) is offered_after, menus[1]
    assert not SENDERS & menus[1]
