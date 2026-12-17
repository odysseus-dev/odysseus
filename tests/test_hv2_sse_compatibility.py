"""SSE compatibility in the display-only completion mode (F-4 regression).

Uses real ``httpx.Response`` objects (MockTransport with a byte stream), so the
production ``_SSEStreamReader`` byte path is exercised.
"""
from contextlib import aclosing
import json

import httpx
import pytest

from src import llm_core

TEXT = llm_core.StreamCompletion.TEXT_COMPATIBILITY
STRICT = llm_core.StreamCompletion.STRICT
LEGACY = llm_core.StreamCompletion.LEGACY_AGENT


class Chunks(httpx.AsyncByteStream):
    def __init__(self, body: bytes, size):
        self.body, self.size = body, size

    async def __aiter__(self):
        size = self.size or len(self.body)
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    async def aclose(self):
        pass


async def run(monkeypatch, body, mode, size=None):
    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Chunks(body, size))

    monkeypatch.setattr(llm_core, "_get_http_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    kwargs = {} if mode is TEXT else {"_completion": mode}
    stream = llm_core.stream_llm("http://provider.test/v1", "fixture", [{"role": "user", "content": "x"}],
                                 timeout=5, **kwargs)
    async with aclosing(stream) as chunks:
        out = [chunk async for chunk in chunks]
    return {
        "done": out.count("data: [DONE]\n\n"),
        "errors": [json.loads(c.split("data: ", 1)[1])["error"] for c in out if c.startswith("event: error")],
        "text": "".join(json.loads(c[6:]).get("delta", "") for c in out if c.startswith("data: {") and '"delta"' in c),
        "tool_calls": sum('"type": "tool_calls"' in c for c in out),
    }


def frame(payload):
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


ANSWER = frame({"choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": "stop"}]})
DONE = b"data: [DONE]\n\n"

# The three streams independently reproduced as accepted by the base and rejected by Wave 4.
REVIEWER_CASES = {
    "event-ping": b"event: ping\ndata: {}\n\n",
    "unknown-field": b"x-vendor: 1\n",
    "bare-data-field": b"data\n",
}


@pytest.mark.parametrize("prefix", REVIEWER_CASES.values(), ids=REVIEWER_CASES.keys())
@pytest.mark.parametrize("size", [None, 1], ids=["joined", "byte"])
async def test_display_only_chat_ignores_ignorable_sse_lines(monkeypatch, prefix, size):
    result = await run(monkeypatch, prefix + ANSWER + DONE, TEXT, size)
    assert result == {"done": 1, "errors": [], "text": "hello", "tool_calls": 0}


@pytest.mark.parametrize("prefix", REVIEWER_CASES.values(), ids=REVIEWER_CASES.keys())
@pytest.mark.parametrize("mode", [STRICT, LEGACY], ids=["strict", "legacy-agent"])
async def test_execution_owning_modes_stay_fail_closed(monkeypatch, prefix, mode):
    result = await run(monkeypatch, prefix + ANSWER + DONE, mode)
    assert result["done"] == 0 and result["errors"] == ["Malformed provider event"]


async def test_ignored_trailer_lines_and_foreign_trailer_events(monkeypatch):
    trailer = (b"x-vendor: 1\n\nevent: ping\ndata: {\"late\": true}\n\n"
               b'data: {"usage": {"prompt_tokens": 1, "completion_tokens": 2}}\n\n')
    assert await run(monkeypatch, ANSWER + DONE + trailer, TEXT) == {
        "done": 1, "errors": [], "text": "hello", "tool_calls": 0}


async def test_foreign_event_payload_is_never_interpreted(monkeypatch):
    tool_payload = {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "x", "type": "function",
                    "function": {"name": "run_shell", "arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}
    body = b"event: vendor\n" + frame(tool_payload) + ANSWER + DONE
    result = await run(monkeypatch, body, TEXT)
    assert result == {"done": 1, "errors": [], "text": "hello", "tool_calls": 0}


@pytest.mark.parametrize("size", [None, 4093, 1], ids=["joined", "4093", "byte"])
async def test_ignored_field_is_charged_against_the_main_frame_bound(monkeypatch, size):
    limit = llm_core._OPENAI_MAX_STREAM_LINE_BYTES
    at_limit = b"x-vendor: " + b"a" * (limit - len(b"x-vendor: ")) + b"\n\n"
    over = b"x-vendor: " + b"a" * (limit - len(b"x-vendor: ") + 1) + b"\n\n"
    if size == 1:
        at_limit, over = at_limit[-64:], over  # byte delivery of 4 MiB is slow; keep the overflow case
    ok = await run(monkeypatch, at_limit + ANSWER + DONE, TEXT, size)
    assert ok["done"] == 1 and not ok["errors"]
    if size != 1:
        bad = await run(monkeypatch, over + ANSWER + DONE, TEXT, size)
        assert bad["done"] == 0 and bad["errors"] == ["Malformed provider event"]


async def test_ignored_trailer_field_is_charged_against_the_trailer_frame_bound(monkeypatch):
    limit = llm_core._OPENAI_MAX_TRAILER_FRAME_BYTES
    over = b"x-vendor: " + b"a" * (limit - len(b"x-vendor: ") + 1) + b"\n\n"
    result = await run(monkeypatch, ANSWER + DONE + over, TEXT)
    assert result["done"] == 0 and result["errors"] == ["Malformed provider trailer"]


async def test_ignored_lines_count_toward_the_event_line_bound(monkeypatch):
    lines = b"x-vendor: 1\n" * (llm_core._SSE_MAX_EVENT_LINES + 1) + b"\n"
    result = await run(monkeypatch, lines + ANSWER + DONE, TEXT)
    assert result["done"] == 0 and result["errors"] == ["Malformed provider event"]


async def test_partial_utf8_and_incomplete_event_still_fail_in_display_mode(monkeypatch):
    partial = await run(monkeypatch, ANSWER + DONE + "€".encode()[:2], TEXT)
    assert partial["done"] == 0 and partial["errors"] == ["Malformed provider trailer"]
