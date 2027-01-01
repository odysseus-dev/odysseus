"""A model that ran out of memory says so, with what to do about it."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract


@pytest.mark.parametrize("reason, memory", [
    ("The request cannot fit the APC prefill memory budget even alone. Reduce the context length or memory reserve.", True),
    ("[METAL] Command buffer execution failed: Insufficient Memory (kIOGPUCommandBufferCallbackErrorOutOfMemory)", True),
    ("CUDA out of memory. Tried to allocate 2.00 GiB.", True),
    ("Internal parser error at /srv/models/private", False),
])
def test_memory_failure_says_what_to_do(monkeypatch, reason, memory):
    endpoint = "http://model.invalid/v1/chat/completions"

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"error": {"message": reason}})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(capabilities=set(), schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "who are you"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=2,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    errors = [json.loads(chunk.split("data: ", 1)[1]) for chunk in asyncio.run(chat()) if chunk.startswith("event: error")]
    assert len(errors) == 1
    assert ("ran out of memory" in errors[0]["error"]) is memory
    assert reason not in errors[0]["error"]
