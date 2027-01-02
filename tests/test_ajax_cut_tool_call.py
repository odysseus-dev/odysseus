"""The tail of a tool call the server could not read is not an answer."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

CUT = "I will shorten day 2.\n</parameter>\n</function>\n</tool_call>"


@pytest.mark.parametrize("text, left", [
    (CUT, "I will shorten day 2."),
    ("</tool_call>", ""),
    ("Let me update the document.\n</tool_response>", "Let me update the document."),
    ("Done.", None),
    ("Close it with </tool_call> at the end.", None),
    ("<tool_call>\n{}\n</tool_call>", None),
])
def test_only_a_tail_without_its_start_counts(text, left):
    assert preview.without_cut_call(text) == left


@pytest.mark.parametrize("replies, answer, rounds", [
    ([CUT, "Day 2 is shorter now."], "Day 2 is shorter now.", 2),
    ([CUT, CUT], "I will shorten day 2.", 2),
])
def test_the_model_gets_one_more_try(monkeypatch, tmp_path, replies, answer, rounds):
    endpoint = "http://model.invalid/v1/chat/completions"
    sent = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        text = replies[min(len(sent), len(replies) - 1)]
        sent.append(json.dumps(request["messages"]))

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text}}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "say something about shells"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=5,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat())
              if chunk.startswith("data: {")]
    final = [event["content"] for event in events if event.get("type") == "final_response"]
    assert len(sent) == rounds and "could not be read" in sent[-1]
    assert final and final[-1] == answer


@pytest.mark.parametrize("inline, asked", [(True, [True, False]), (False, [True])])
def test_a_thought_that_never_closes_is_not_the_answer(monkeypatch, tmp_path, inline, asked):
    endpoint = "http://model.invalid/v1/chat/completions"
    thinking = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        on = request["chat_template_kwargs"]["enable_thinking"]
        thinking.append(on)
        text = "The user wants a joke. Keep it short." if on else "A shell walks into a bar."

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text}}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "progressive_thinking_for_turn", lambda *args, **kwargs: True)
    monkeypatch.setattr(preview, "_INLINE_THINKING", {(endpoint, "Ajax")} if inline else set())
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "tell me something funny about shells"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=5,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat()) if chunk.startswith("data: {")]
    final = [event["content"] for event in events if event.get("type") == "final_response"]
    shown = "".join(event["delta"] for event in events if "delta" in event and not event.get("thinking"))
    assert thinking == asked
    if inline:
        assert "The user wants" not in shown + "".join(final)
        assert "A shell walks into a bar." in shown + "".join(final)
