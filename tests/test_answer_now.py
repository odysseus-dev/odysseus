"""After "Answer now" no further tool runs and the model answers from what it has."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

ENDPOINT = "http://model.invalid/v1/chat/completions"


def _lines(delta, reason):
    yield "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]})
    yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
    yield "data: [DONE]"


@pytest.mark.parametrize("press, batch", [("during_tool", 1), ("during_tool", 3), ("during_model", 1), (None, 1)])
def test_answer_now_ends_the_lookups(monkeypatch, tmp_path, press, batch):
    pressed = asyncio.Event()
    executed, requests = [], []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        requests.append(request)
        number = len(requests)

        class Response:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                if request.get("tools") and number <= 4:
                    if press == "during_model" and number == 2:
                        pressed.set()
                        await asyncio.sleep(30)
                    calls = [{"index": i, "id": f"call{number}{i}", "type": "function", "function": {
                        "name": "bash", "arguments": json.dumps({"command": f"python3 check.py {number} {i}"})}}
                        for i in range(batch)]
                    for line in _lines({"tool_calls": calls}, "tool_calls"):
                        yield line
                else:
                    for line in _lines({"content": "Found 1. The rest is not done."}, "stop"):
                        yield line

        yield Response()

    async def execute(block, *args, **kwargs):
        executed.append(block.content)
        if press == "during_tool":
            pressed.set()
        return block.tool_type, {"stdout": "ok", "exit_code": 0}

    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview.agent_runs, "should_finish", lambda session: pressed.is_set())
    monkeypatch.setattr(preview.agent_runs, "get_finish_event", lambda session: pressed)
    contract = resolve_turn_contract(capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        async with asyncio.timeout(10):
            return [chunk async for chunk in preview.stream_preview(
                endpoint_url=ENDPOINT, model="Ajax", headers={}, turn_contract=contract,
                messages=[{"role": "user", "content": "Check each number with check.py and tell me which ones are prime"}],
                session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=8,
                workspace=str(tmp_path),
                context_resolution=ContextResolution(
                    32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=ENDPOINT, model="Ajax"))]

    chunks = asyncio.run(chat())
    events = [json.loads(chunk[6:]) for chunk in chunks if chunk.startswith("data: {")]
    told = any("Answer now" in str(message.get("content")) for message in requests[-1]["messages"])
    assert "Found 1" in "".join(str(event.get("delta") or event.get("content") or "") for event in events)
    offers = [event["can_answer_now"] for event in events if event.get("type") == "agent_step"]
    assert offers[0] is True
    if press:
        assert len(executed) == 1, executed
        assert not requests[-1].get("tools") and told
        assert offers[-1] is False
    else:
        assert len(executed) == 4 and not told


def test_an_answer_already_being_written_is_read_to_its_end():
    class Response:
        async def aiter_lines(self):
            for part in ("one", "two", "three"):
                await asyncio.sleep(0)
                yield part

    async def read(answering):
        finish, got = asyncio.Event(), []
        async for line in preview.preview_lines_until_finish(Response(), finish, lambda: answering):
            got.append(line)
            finish.set()
        return got

    assert asyncio.run(read(True)) == ["one", "two", "three"]
    assert asyncio.run(read(False)) == ["one"]
