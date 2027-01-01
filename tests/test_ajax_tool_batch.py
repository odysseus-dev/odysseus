"""A failed batch must leave a bounded, paired tool transcript."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract


@pytest.mark.parametrize("mixed", [False, True])
def test_repeated_empty_fetch_batch_stops_at_suppression(monkeypatch, mixed):
    endpoint = "http://model.invalid/v1/chat/completions"
    requests = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        requests.append(request)
        delta = {"content": "No usable evidence."}
        if len(requests) == 1:
            delta = {"tool_calls": [
                {"index": i, "id": f"fetch{i}", "type": "function",
                 "function": {"name": "web_fetch", "arguments": "{}"}}
                for i in range(40)
            ]}

            if mixed:
                delta["tool_calls"].insert(20, {
                    "index": 20, "id": "search", "type": "function",
                    "function": {"name": "web_search", "arguments": '{"query": "sample reports"}'},
                })
                for index, call in enumerate(delta["tool_calls"]):
                    call["index"] = index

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

    executed = []

    async def execute(block, *args, **kwargs):
        executed.append(block.tool_type)
        return block.tool_type, {"results": "No results", "exit_code": 0}

    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"search_browser"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "Search the web for sample reports"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=3,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    asyncio.run(run())
    assert len(requests) == 2
    messages = requests[1]["messages"]
    calls = [c["id"] for m in messages for c in m.get("tool_calls", [])]
    results = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    expected = [f"fetch{i}" for i in range(4)]
    assert calls == results == (expected + ["search"] if mixed else expected)
    assert executed == (["web_search"] if mixed else [])
