"""Ajax provider requests must not outlive a cancelled turn."""

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from src import ajax_loop, clean_agent_preview as preview
from src.tool_policy import ToolPolicy
from src.turn_contract import resolve_full_inventory_contract


@pytest.mark.parametrize("error,attempts", [(httpx.ReadTimeout, 1), (httpx.WriteTimeout, 1), (httpx.ConnectTimeout, 1), (httpx.PoolTimeout, 1), (httpx.ConnectError, 2)])
async def test_preview_retries_only_safe_pre_response_timeout(error, attempts):
    class Client:
        calls = 0

        @asynccontextmanager
        async def stream(self, *args, **kwargs):
            self.calls += 1
            raise error("synthetic timeout")
            yield

    client = Client()
    request = {"model": "test", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 64}
    with pytest.raises(error):
        async with preview.preview_model_response(client, "http://model.invalid", {}, request, {}):
            pytest.fail("timeout must not produce a response")
    assert client.calls == attempts


async def test_cancelled_preview_line_reader_joins_pending_read():
    started = asyncio.Event()
    closed = asyncio.Event()

    class Response:
        async def aiter_lines(self):
            try:
                started.set()
                await asyncio.Event().wait()
                yield "unreachable"
            finally:
                closed.set()

    stream = preview.preview_lines_until_finish(Response(), asyncio.Event())
    task = asyncio.create_task(anext(stream))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    await stream.aclose()


async def test_finish_event_joins_pending_preview_line_read():
    started = asyncio.Event()
    closed = asyncio.Event()
    finish = asyncio.Event()

    class Response:
        async def aiter_lines(self):
            try:
                started.set()
                await asyncio.Event().wait()
                yield "unreachable"
            finally:
                closed.set()

    stream = preview.preview_lines_until_finish(Response(), finish)
    task = asyncio.create_task(anext(stream))
    await asyncio.wait_for(started.wait(), 1)
    finish.set()
    with pytest.raises(StopAsyncIteration):
        await task
    assert closed.is_set()
    await stream.aclose()


@pytest.mark.parametrize("tools_off_note", ["", "web search is off"], ids=["plain", "web_off"])
async def test_closing_ajax_turn_unwinds_preview(monkeypatch, tools_off_note):
    closed = False
    contract = resolve_full_inventory_contract(schemas=[], policy=ToolPolicy())

    async def route_contract(*args, **kwargs):
        return contract

    async def model_preview(**kwargs):
        nonlocal closed
        try:
            yield 'data: {"delta": "partial"}\n\n'
            yield 'data: [DONE]\n\n'
        finally:
            closed = True

    monkeypatch.setattr(ajax_loop, "_spec_router_contract_async", route_contract)
    monkeypatch.setattr(ajax_loop, "_configured_model_tool_surface_raw", lambda *a, **k: "spec" if tools_off_note else "compact")
    monkeypatch.setattr(ajax_loop, "is_compact_preview_contract", lambda c: True)
    monkeypatch.setattr(preview, "with_ajax_workspace_files", lambda c, *a: c)
    monkeypatch.setattr(preview, "stream_preview", model_preview)
    if tools_off_note:
        monkeypatch.setattr(ajax_loop, "_blocks_before_inference", lambda c: True)
        monkeypatch.setattr(ajax_loop, "_tools_off_note", lambda *a, **k: tools_off_note)
        monkeypatch.setattr(ajax_loop, "_without_tools_that_are_off", lambda c, u: c)
    stream = ajax_loop.stream_ajax_turn(
        endpoint_url="http://model.invalid", model="test", messages=[{"role": "user", "content": "hi"}],
        turn_contract=contract, tool_policy=ToolPolicy(),
    )
    assert "partial" in await anext(stream)
    await stream.aclose()
    assert closed


async def test_preview_reports_one_sanitized_timeout(monkeypatch):
    @asynccontextmanager
    async def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("private provider detail")
        yield

    monkeypatch.setattr(preview, "preview_model_response", timeout)
    stream = preview.stream_preview(
        endpoint_url="http://model.invalid", model="plain-test-model", headers={},
        messages=[{"role": "user", "content": "Write a long story."}],
        turn_contract=resolve_full_inventory_contract(schemas=[], policy=ToolPolicy()),
        session_id="timeout-test", owner="alice", disabled_tools=set(), tool_policy=ToolPolicy(),
    )
    events = [chunk async for chunk in stream]
    failures = [chunk for chunk in events if chunk.startswith("event: error")]
    assert len(failures) == 1
    assert '"status": 504' in failures[0]
    assert "provider_timeout" in failures[0]
    assert "private provider detail" not in "".join(events)
    assert events[-1] == failures[0]
