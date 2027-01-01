"""The same command may run again once a file changed."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

RUN = ("bash", {"command": "python3 primes.py"})


@pytest.mark.parametrize("between, runs", [
    (("write_file", {"path": "primes.py", "content": "print(2)"}), 2),
    (("bash", {"command": "sed -i s/2/3/ primes.py"}), 2),
    (("bash", {"command": "ls"}), 1),
])
def test_rerun_after_a_file_changed(monkeypatch, tmp_path, between, runs):
    endpoint = "http://model.invalid/v1/chat/completions"
    steps = [RUN, between, RUN]
    executed = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        step = steps.pop(0) if steps else None
        delta = {"content": "It prints the primes."} if step is None else {"tool_calls": [
            {"index": 0, "id": f"call{len(steps)}", "type": "function",
             "function": {"name": step[0], "arguments": json.dumps(step[1])}}]}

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
        executed.append((block.tool_type, block.content))
        return block.tool_type, {"stdout": "ok", "exit_code": 0}

    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(
        capabilities={"shell_files"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "Write a python script primes.py that prints primes and run it"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=5,
            workspace=str(tmp_path),
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    asyncio.run(chat())
    assert sum("python3 primes.py" in content for _, content in executed) == runs, executed
