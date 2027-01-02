"""The start every chat shares is kept on disk between launches, and nothing a user wrote."""
import asyncio
import json
import runpy
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from src.first_prompt_warm_up import SavedStart

ROOT = Path(__file__).resolve().parents[1]
WEB = [{"type": "function", "function": {"name": "web_search"}}]
READ_ALL, READ_LITTLE = b'data: {"timings":{"cache_n":0,"prompt_n":18244}}', b'data: {"timings":{"prompt_n":4}}'


def _run(tools, reply, *, slots=4, supported=True, busy=False):
    calls = []

    def server(request):
        path = request.url.path + ("?" + request.url.query.decode() if request.url.query else "")
        calls.append((path, json.loads(request.content or b"{}")))
        if not supported:
            return httpx.Response(404, text="not found")
        if path == "/props":
            return httpx.Response(200, json={"model_path": "C:\\models\\ajax.gguf"})
        if path == "/slots":
            return httpx.Response(200, json=[{"id": i, "is_processing": busy} for i in range(slots)])
        return httpx.Response(200, json={})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
            request, start = {"tools": tools}, SavedStart(client, "http://model:8000/v1/chat/completions", None)
            await start.load(request)
            await start.save(reply)
            return request

    return asyncio.run(run()), calls


def test_a_launch_loads_the_start_after_the_adapter_is_on():
    request, calls = _run(WEB, READ_LITTLE)
    assert request["id_slot"] == 1
    assert [path for path, _ in calls] == ["/props", "/slots", "/completion", "/slots/1?action=restore"]
    assert calls[2][1]["id_slot"] == 1


def test_the_start_is_saved_when_it_had_to_be_read():
    _, calls = _run(WEB, READ_ALL)
    assert calls[-1][0] == "/slots/1?action=save"
    assert calls[-1][1] == calls[-2][1]
    _, plain = _run([], READ_ALL)
    assert plain[-1][0] == "/slots/0?action=save"
    assert plain[-1][1]["filename"] != calls[-1][1]["filename"]


@pytest.mark.parametrize("server", [{"supported": False}, {"busy": True}, {"slots": 1}])
def test_other_servers_are_left_alone(server):
    request, calls = _run(WEB, READ_ALL, **server)
    assert "id_slot" not in request
    assert not any("action" in path or path == "/completion" for path, _ in calls)


def test_the_warm_up_of_a_launched_model_uses_the_saved_start(monkeypatch):
    from src import clean_agent_preview as preview
    from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
    from src.first_prompt_warm_up import warming_up
    from src.tool_policy import ToolPolicy
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_turn_contract

    endpoint, steps = "http://model.invalid/v1/chat/completions", []

    class Start:
        def __init__(self, client, endpoint_url, headers):
            assert endpoint_url == endpoint

        async def load(self, request):
            request["id_slot"] = 0
            steps.append("load")

        async def save(self, reply):
            steps.append(("save", reply))

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        steps.append(("read", request["id_slot"]))

        class Response:
            async def aread(self):
                return READ_ALL

        yield Response()

    monkeypatch.setattr(preview, "SavedStart", Start)
    monkeypatch.setattr(preview, "preview_model_response", model)
    contract = resolve_turn_contract(capabilities=set(), schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def chat():
        warming_up.set(True)
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax", headers={}, turn_contract=contract,
            messages=[{"role": "user", "content": "What can you do?"}],
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=2,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=endpoint, model="Ajax"))]

    asyncio.run(chat())
    assert steps == ["load", ("read", 0), ("save", READ_ALL)]


def _mac():
    start = runpy.run_path(str(ROOT / "scripts" / "mlx_vlm_server.py"), run_name="module")["ChatStart"](wait=0.05)
    written = []
    save = start.keep_last(lambda store, key, tokens: written.append(key))
    ask = start.watch(lambda request: SimpleNamespace(max_tokens=request["max_tokens"]))
    return save, ask, written


def test_the_mac_server_writes_only_the_last_copies_of_the_start():
    save, ask, written = _mac()
    ask({"max_tokens": 1, "tools": "t" * 9000})
    for key in range(5):
        assert save(None, key, range(5000 + key))
    save(None, "short", range(10))
    time.sleep(0.4)
    assert written == [3, 4]


def test_the_mac_server_never_writes_a_chat():
    save, ask, written = _mac()
    ask({"max_tokens": 8192, "messages": "private " * 2000})
    assert save(None, "chat", range(9000)) is False
    time.sleep(0.2)
    assert written == []
