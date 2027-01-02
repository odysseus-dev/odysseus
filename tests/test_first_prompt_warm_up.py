import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from src.first_prompt_warm_up import wait_for_warm_up, warm_up_request, warm_up_running

ROOT = Path(__file__).resolve().parents[1]
TOOLS = [{"type": "function", "function": {"name": "web_search"}}]


def test_warm_up_keeps_only_what_every_chat_starts_with():
    request = {"model": "Ajax", "tools": TOOLS, "tool_choice": "none", "max_tokens": 8192, "messages": [
        {"role": "system", "content": "You are Ajax.\nCurrent request focus: web. Use the offered tools."},
        {"role": "user", "content": "private question"},
    ]}
    warm = warm_up_request(request)
    assert warm["messages"][0]["content"] == "You are Ajax."
    assert warm["tools"] == TOOLS and warm["max_tokens"] == 1 and "tool_choice" not in warm
    assert "private question" not in json.dumps(warm)
    assert request["max_tokens"] == 8192


@pytest.mark.parametrize("tools, waits", [(TOOLS, True), ([], False)])
def test_a_message_waits_only_for_a_warm_up_of_the_same_tools(tools, waits):
    async def run():
        async with warm_up_running("http://model", "Ajax", {"tools": TOOLS}):
            message = asyncio.create_task(wait_for_warm_up("http://model", "Ajax", {"tools": tools}))
            await asyncio.sleep(0.01)
            assert message.done() is not waits
        await asyncio.wait_for(message, 1)
        await asyncio.wait_for(wait_for_warm_up("http://model", "Ajax", {"tools": TOOLS}), 1)

    asyncio.run(run())


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_the_hidden_chat_is_removed_even_when_the_model_fails():
    script = """
      const calls = [];
      globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
      globalThis.window = globalThis;
      globalThis.document = { getElementById: () => null };
      globalThis.fetch = async (url, options) => {
        calls.push([options.method, url, Object.fromEntries(options.body || [])]);
        if (url === '/api/chat_stream') throw new Error('model stopped');
        return { ok: true, json: async () => ({ id: 's1' }) };
      };
      const { warmFirstPrompt } = await import('./static/js/firstPromptWarmUp.js');
      await warmFirstPrompt('ep1', 'Ajax');
      console.log(JSON.stringify(calls));
    """
    done = subprocess.run(["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    created, sent, removed = json.loads(done.stdout)
    assert created[2]["incognito"] == "true" and created[2]["endpoint_id"] == "ep1"
    assert sent[2]["warm_up"] == "true" and sent[2]["mode"] == "chat"
    assert removed[:2] == ["DELETE", "/api/session/s1"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_the_hidden_answer_stops_at_its_first_token():
    script = """
      const calls = [];
      let read = 0;
      globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
      globalThis.window = globalThis;
      globalThis.document = { getElementById: () => null };
      const answer = () => new ReadableStream({ pull(stream) {
        read += 1;
        stream.enqueue(new TextEncoder().encode(read % 2 ? 'data: {"type": "progress"}\\n\\n' : 'data: {"delta": "I"}\\n\\n'));
      } }, { highWaterMark: 0 });
      globalThis.fetch = async (url, options) => {
        calls.push(`${options.method} ${url}`);
        return { ok: true, json: async () => ({ id: 's1' }), body: url === '/api/chat_stream' ? answer() : null };
      };
      const { warmFirstPrompt } = await import('./static/js/firstPromptWarmUp.js');
      await warmFirstPrompt('ep1', 'Ajax');
      console.log(JSON.stringify([calls, read]));
    """
    done = subprocess.run(["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    calls, read = json.loads(done.stdout)
    turn = ["POST /api/chat_stream", "POST /api/chat/stop/s1"]
    assert calls == ["POST /api/session", *turn, *turn, "DELETE /api/session/s1"]
    assert read == 4


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_the_warm_up_names_the_same_time_zone_as_a_chat_message():
    script = """
      const sent = [];
      globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
      globalThis.window = globalThis;
      globalThis.document = { getElementById: () => null };
      globalThis.fetch = async (url, options) => {
        if (url === '/api/chat_stream') sent.push(options.headers);
        return { ok: true, json: async () => ({ id: 's1' }), body: null };
      };
      const { warmFirstPrompt } = await import('./static/js/firstPromptWarmUp.js');
      await warmFirstPrompt('ep1', 'Ajax');
      console.log(JSON.stringify(sent));
    """
    done = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=20,
        env={**os.environ, "TZ": "Asia/Tokyo"},
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [{"X-Tz-Offset": "540", "X-Tz-Name": "Asia/Tokyo"}] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ajax", [True, False])
async def test_only_an_ajax_warm_up_reads_the_tools_a_normal_chat_is_sent(monkeypatch, ajax):
    import routes.chat_routes as chat_routes
    from tests.test_chat_stream_requested_disabled_tools import _agent_disabled_tools

    monkeypatch.setattr(chat_routes, "is_ajax_model", lambda model: ajax)
    normal, _ = await _agent_disabled_tools(monkeypatch)
    hidden, _ = await _agent_disabled_tools(monkeypatch, form={"incognito": "true"})
    warm, _ = await _agent_disabled_tools(monkeypatch, form={"incognito": "true", "warm_up": "true"})
    assert {"manage_memory", "search_chats"} <= hidden - normal
    assert warm == (normal if ajax else hidden)
