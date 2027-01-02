"""A request that goes on after its first shell command gets an answer, not that command's output."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract


@pytest.mark.parametrize("text", [
    "Run ls in bash, then tell me which file is the smallest and why",
    "List my workspace files with bash and read example.py",
    "Use bash to count the lines in example.py",
    "Run uptime in the terminal. Is the machine busy?",
])
def test_requests_that_go_on(text):
    assert preview.asks_beyond_output(text)


@pytest.mark.parametrize("text", [
    "run pwd in the terminal", "Run this command: uptime", "What's the working directory?",
    "List the files in my workspace folder.",
])
def test_requests_for_the_output_itself(text):
    assert not preview.asks_beyond_output(text)


@pytest.mark.parametrize("text, models_turn", [
    ("Run ls in bash, then tell me which file is the smallest", True),
    ("run ls in the terminal", False),
])
def test_the_model_answers_a_request_that_goes_on(monkeypatch, tmp_path, text, models_turn):
    endpoint = "http://model.invalid/v1/chat/completions"
    rounds = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        rounds.append(1)
        delta = {"content": "a.txt is the smallest."} if len(rounds) > 1 else {"tool_calls": [
            {"index": 0, "id": "call1", "type": "function",
             "function": {"name": "bash", "arguments": json.dumps({"command": "ls"})}}]}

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
        return block.tool_type, {"output": "a.txt  b.txt", "exit_code": 0}

    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return "".join([chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": text}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=5,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))])

    assert ("a.txt is the smallest." in asyncio.run(chat())) is models_turn
