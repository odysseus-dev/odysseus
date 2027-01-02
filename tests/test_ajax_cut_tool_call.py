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
    ("I will edit it.\n<function=edit_document>\n<parameter=doc_id>1</parameter>\n</function>\n</tool_call>", "I will edit it."),
    ("I will shorten day 2.\n</parameter>\n<parameter=content>\nDay 2\n</parameter>\n</function>\n</tool_call>", "I will shorten day 2."),
    ("Done.", None),
    ("Close it with </tool_call> at the end.", None),
    ("<tool_call>\n{}\n</tool_call>", None),
    ("<tool_call id=\"1\">\n{}\n</tool_call>", None),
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


def test_structured_reasoning_clears_inline_thinking_even_with_tag_in_content(monkeypatch, tmp_path):
    endpoint = "http://structured-model.invalid/v1/chat/completions"
    inline_set = {(endpoint, "Ajax")}
    monkeypatch.setattr(preview, "_INLINE_THINKING", inline_set)
    monkeypatch.setattr(preview, "progressive_thinking_for_turn", lambda *args, **kwargs: True)

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"reasoning_content": "checking tags"}}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "Close tags with </think>."}}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "how do I close a think tag?"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=3,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    asyncio.run(chat())
    assert (endpoint, "Ajax") not in inline_set


def test_inline_thinking_handles_case_insensitive_close_tag(monkeypatch, tmp_path):
    endpoint = "http://upper-think.invalid/v1/chat/completions"
    inline_set = {(endpoint, "Ajax")}
    monkeypatch.setattr(preview, "_INLINE_THINKING", inline_set)
    monkeypatch.setattr(preview, "progressive_thinking_for_turn", lambda *args, **kwargs: True)
    calls = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        calls.append(request["chat_template_kwargs"]["enable_thinking"])

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "planning</THINK>A shell walks into a bar."}}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "tell me something funny about shells"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=3,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat()) if chunk.startswith("data: {")]
    shown = "".join(event["delta"] for event in events if "delta" in event and not event.get("thinking"))
    assert calls == [True]
    assert (endpoint, "Ajax") in inline_set
    assert "planning" not in shown
    assert "A shell walks into a bar." in shown


def test_enable_thinking_false_override_is_not_wiped_as_unclosed_thought(monkeypatch, tmp_path):
    endpoint = "http://direct-empty.invalid/v1/chat/completions"
    monkeypatch.setenv("ODYSSEUS_SPEC_DIRECT_NOTOOLS", "1")
    monkeypatch.setenv("ODYSSEUS_SPEC_DIRECT_MODE", "empty_menu")
    monkeypatch.setattr(preview, "_INLINE_THINKING", {(endpoint, "Ajax")})
    monkeypatch.setattr(preview, "progressive_thinking_for_turn", lambda *args, **kwargs: True)
    monkeypatch.setattr(preview, "spec_direct_no_tools_p", lambda *args, **kwargs: 0.99)
    calls = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        calls.append(request.get("chat_template_kwargs", {}).get("enable_thinking"))

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "Direct plain answer."}}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "hi"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=3,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat()) if chunk.startswith("data: {")]
    final = [event["content"] for event in events if event.get("type") == "final_response"]
    shown = "".join(event["delta"] for event in events if "delta" in event and not event.get("thinking"))
    assert calls == [False]
    assert "Direct plain answer." in (shown + "".join(final))


def test_unclosed_thought_replaces_streamed_draft_when_no_retry_remains(monkeypatch, tmp_path):
    endpoint = "http://llama-inline.invalid/v1/chat/completions"
    monkeypatch.setattr(preview, "_INLINE_THINKING", {(endpoint, "Ajax")})
    monkeypatch.setattr(preview, "progressive_thinking_for_turn", lambda *args, **kwargs: True)

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        class Response:
            status_code = 200
            headers = {"server": "llama.cpp"}

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "Private unfinished thought."}}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "help"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=1,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat()) if chunk.startswith("data: {")]
    finals = [event for event in events if event.get("type") == "final_response"]
    assert finals and finals[-1].get("replacement_scope") == "turn"
    assert "Private unfinished thought." not in finals[-1].get("content", "")


def test_cut_call_retry_keeps_tools_disabled_on_no_tools_round(monkeypatch, tmp_path):
    endpoint = "http://notools-cut.invalid/v1/chat/completions"
    offered_counts = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        offered_counts.append(len(request.get("tools") or []))
        text = CUT if len(offered_counts) == 1 else "Plain answer without tools."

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
        capabilities=set(), schemas=[], policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "answer directly"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=3,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat()) if chunk.startswith("data: {")]
    final = [event["content"] for event in events if event.get("type") == "final_response"]
    assert offered_counts == [0, 0]
    assert final and final[-1] == "Plain answer without tools."


def test_thinking_runaway_keeps_inline_endpoint_marked(monkeypatch, tmp_path):
    endpoint = "http://runaway-inline.invalid/v1/chat/completions"
    inline_set = {(endpoint, "Ajax")}
    monkeypatch.setattr(preview, "_INLINE_THINKING", inline_set)
    monkeypatch.setattr(preview, "progressive_thinking_for_turn", lambda *args, **kwargs: True)
    monkeypatch.setattr(preview, "thinking_runaway", lambda trace: "loop" in trace)
    calls = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        on = request["chat_template_kwargs"]["enable_thinking"]
        calls.append(on)
        text = "looping thought forever" if on else "Recovered answer."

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
            messages=[{"role": "user", "content": "tell me something funny about shells"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=3,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat()) if chunk.startswith("data: {")]
    shown = "".join(event["delta"] for event in events if "delta" in event and not event.get("thinking"))
    assert calls == [True, False]
    assert (endpoint, "Ajax") in inline_set
    assert "Recovered answer." in shown


def test_cut_call_retry_keeps_tools_disabled_on_direct_empty_menu(monkeypatch, tmp_path):
    endpoint = "http://direct-empty-cut.invalid/v1/chat/completions"
    monkeypatch.setenv("ODYSSEUS_SPEC_DIRECT_NOTOOLS", "1")
    monkeypatch.setenv("ODYSSEUS_SPEC_DIRECT_MODE", "empty_menu")
    monkeypatch.setattr(preview, "spec_direct_no_tools_p", lambda *args, **kwargs: 0.99)
    offered_counts = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        offered_counts.append(len(request.get("tools") or []))
        text = CUT if len(offered_counts) == 1 else "Direct plain answer."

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
            messages=[{"role": "user", "content": "hi"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=3,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(chat()) if chunk.startswith("data: {")]
    final = [event["content"] for event in events if event.get("type") == "final_response"]
    assert offered_counts == [0, 0]
    assert final and final[-1] == "Direct plain answer."
