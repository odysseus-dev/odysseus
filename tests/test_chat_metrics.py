"""Backend-reported generation/prefill speed metrics.

llama.cpp emits a `timings` block alongside `usage` on the final stream chunk
with the TRUE decode speed (predicted_per_second) and prompt speed
(prompt_per_second). These are pure-phase numbers; the old per-message t/s was
output_tokens / wall-clock, which includes prefill + tool + network time and so
reads low (and sags as the prompt grows).

These tests lock in two things:
  1. stream_llm passes the llama.cpp `timings` through on the usage event as
     gen_tps / prefill_tps (captured-stream fixture), and omits them when the
     backend doesn't report timings (e.g. cloud APIs).
  2. The canonical engine prefers the backend gen speed over wall-clock when
     present, tags tps_source accordingly, and surfaces prefill_tps.
"""
import json
import asyncio
import time

from src import llm_core
import pytest

from src.agent_runtime.canonical_engine import event
from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import DONE, call, request, run, script


# --- captured-stream harness (mirrors test_llm_core_streaming.py) -----------

class _FakeResp:
    def __init__(self, lines):
        self._lines = lines
        self.status_code = 200

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def aread(self):
        return b""


class _FakeStreamCtx:
    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return _FakeResp(self._lines)

    async def __aexit__(self, *a):
        return False


class _FakeClient:
    def __init__(self, lines):
        self._lines = lines

    def stream(self, method, url, **kw):
        return _FakeStreamCtx(self._lines)


def _usage_event(monkeypatch, lines):
    """Drive stream_llm against canned SSE lines; return the usage event data."""
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: _FakeClient(lines))
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda u: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *a, **k: None)

    async def run():
        usage = None
        async for chunk in llm_core.stream_llm(
            "http://127.0.0.1:8081/v1/chat/completions",
            "qwen-local",
            [{"role": "user", "content": "hi"}],
        ):
            for ln in chunk.split("\n"):
                ln = ln.strip()
                if ln.startswith("data: ") and ln[6:] != "[DONE]":
                    try:
                        ev = json.loads(ln[6:])
                    except ValueError:
                        continue
                    if ev.get("type") == "usage":
                        usage = ev["data"]
        return usage

    return asyncio.run(run())


def _stream_events(monkeypatch, lines):
    """Drive stream_llm and return all JSON data events."""
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: _FakeClient(lines))
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda u: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *a, **k: None)

    async def run():
        events = []
        async for chunk in llm_core.stream_llm(
            "http://127.0.0.1:8081/v1/chat/completions",
            "openrouter/auto",
            [{"role": "user", "content": "hi"}],
        ):
            for ln in chunk.split("\n"):
                ln = ln.strip()
                if ln.startswith("data: ") and ln[6:] != "[DONE]":
                    try:
                        events.append(json.loads(ln[6:]))
                    except ValueError:
                        pass
        return events

    return asyncio.run(run())


# A real llama.cpp final chunk carries `usage` (delta empty / choices []) with a
# sibling `timings` block. The decode speed here (78.91) is far above the
# wall-clock figure the old code would have shown.
_LLAMACPP_TIMINGS_STREAM = [
    'data: ' + json.dumps({"choices": [{"index": 0, "delta": {"content": "Hi there"}}]}),
    'data: ' + json.dumps({
        "choices": [],
        "object": "chat.completion.chunk",
        "usage": {"prompt_tokens": 15, "completion_tokens": 42},
        "timings": {
            "prompt_n": 15, "prompt_per_second": 512.34,
            "predicted_n": 42, "predicted_per_second": 78.91,
        },
    }),
    "data: [DONE]",
]


def test_stream_llm_passes_through_llamacpp_timings(monkeypatch):
    usage = _usage_event(monkeypatch, _LLAMACPP_TIMINGS_STREAM)
    assert usage is not None, "no usage event was emitted"
    assert usage["input_tokens"] == 15
    assert usage["output_tokens"] == 42
    # The timings block is surfaced as gen_tps / prefill_tps (rounded to 2dp).
    assert usage["gen_tps"] == 78.91
    assert usage["prefill_tps"] == 512.34


def test_stream_llm_omits_tps_when_backend_has_no_timings(monkeypatch):
    # A backend (e.g. a cloud API) that reports usage but no `timings` block must
    # not invent gen_tps/prefill_tps — the caller then falls back to wall-clock.
    no_timings = [
        'data: ' + json.dumps({"choices": [{"index": 0, "delta": {"content": "Hi"}}]}),
        'data: ' + json.dumps({
            "choices": [],
            "usage": {"prompt_tokens": 8, "completion_tokens": 5},
        }),
        "data: [DONE]",
    ]
    usage = _usage_event(monkeypatch, no_timings)
    assert usage is not None
    assert "gen_tps" not in usage
    assert "prefill_tps" not in usage


def test_stream_llm_surfaces_provider_resolved_model(monkeypatch):
    events = _stream_events(monkeypatch, [
        'data: ' + json.dumps({
            "model": "meta-llama/llama-3.3-70b-instruct:free",
            "choices": [{"index": 0, "delta": {"content": "Hi"}}],
        }),
        'data: ' + json.dumps({
            "model": "meta-llama/llama-3.3-70b-instruct:free",
            "choices": [],
            "usage": {"prompt_tokens": 8, "completion_tokens": 5},
        }),
        "data: [DONE]",
    ])

    actual = [e for e in events if e.get("type") == "model_actual"]
    assert actual == [{
        "type": "model_actual",
        "requested_model": "openrouter/auto",
        "model": "meta-llama/llama-3.3-70b-instruct:free",
    }]
    usage = [e["data"] for e in events if e.get("type") == "usage"][0]
    assert usage["requested_model"] == "openrouter/auto"
    assert usage["model"] == "meta-llama/llama-3.3-70b-instruct:free"


@pytest.mark.parametrize("timings,expected,source", [
    ({"gen_tps": 78.91, "prefill_tps": 512.34}, 78.91, "backend"),
    ({}, 4.2, "computed"),
    ({"gen_tps": "bad", "prefill_tps": -1}, 4.2, "computed"),
])
async def test_canonical_terminal_speed(monkeypatch, security_admin, timings, expected, source):
    times = iter([1.0, 1.0, 11.0])
    monkeypatch.setattr("src.agent_runtime.canonical_engine.perf_counter", lambda: next(times))
    script(monkeypatch, [[event({"delta": "Reply."}), event({"type": "usage", "data": {
        "input_tokens": 15, "output_tokens": 42, **timings}}), DONE]])
    chunks, events = await run(request(security_admin, "main"))
    metrics = next(e["data"] for e in events if e.get("type") == "metrics")
    assert chunks.count(DONE) == 1
    assert (metrics["tokens_per_second"], metrics["tps_source"]) == (expected, source)
    assert metrics.get("prefill_tps") == (512.34 if source == "backend" else None)


@pytest.mark.parametrize("url,lines", [
    ("http://127.0.0.1:8081/v1/chat/completions", [
        {"choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0, "id": "call-1", "function": {"name": "write_file", "arguments": ""}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0, "function": {"arguments": '{"path": "a"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]),
    ("https://api.anthropic.com/v1/messages", [
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "id": "call-1", "name": "write_file", "input": {}}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": '{"path": "a"}'}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]),
])
def test_stream_llm_reports_when_tool_calls_began_streaming(monkeypatch, url, lines):
    sent = []

    class TimedResponse(_FakeResp):
        async def aiter_lines(self):
            for line in self._lines:
                sent.append(time.perf_counter())
                yield "data: " + json.dumps(line)
                yield ""
                await asyncio.sleep(0.01)
            yield "data: [DONE]"
            yield ""

    class TimedStream(_FakeStreamCtx):
        async def __aenter__(self):
            return TimedResponse(self._lines)

    client = _FakeClient(lines)
    client.stream = lambda method, target, **kw: TimedStream(lines)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda u: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *a, **k: None)

    async def collect():
        return [chunk async for chunk in llm_core.stream_llm(url, "m", [{"role": "user", "content": "hi"}])]

    events = [json.loads(c[6:]) for c in asyncio.run(collect()) if c.startswith("data: {")]
    released = next(e for e in events if e.get("type") == "tool_calls")
    assert [c["name"] for c in released["calls"]] == ["write_file"]
    assert sent[0] <= released["started_at"] <= sent[1]


async def test_canonical_speed_includes_the_time_spent_streaming_a_tool_call(monkeypatch, security_admin):
    source = security_admin / "input.txt"
    source.write_text("inert evidence")
    clock = [0.0]
    monkeypatch.setattr("src.agent_runtime.canonical_engine.perf_counter", lambda: clock[0])

    def tool_round():
        clock[0] = 5.0
        yield event({"type": "tool_calls", "started_at": 0.0,
                     "calls": [call(arguments={"path": str(source)})]})
        yield event({"type": "usage", "data": {"input_tokens": 15, "output_tokens": 480}})
        yield DONE

    script(monkeypatch, [tool_round(), [
        event({"delta": "Evidence read."}),
        event({"type": "usage", "data": {"input_tokens": 15, "output_tokens": 20}}), DONE]])
    _, events = await run(request(security_admin, "main"))
    metrics = next(e["data"] for e in events if e.get("type") == "metrics")
    assert (metrics["generation_time"], metrics["tokens_per_second"]) == (5.0, 100.0)
    assert metrics["tps_source"] == "generation"
