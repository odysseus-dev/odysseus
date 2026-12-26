"""Offline Anthropic generation outcomes gate native dispatch."""
import json

import httpx
import pytest

from tests.test_provider_protocol_compat import _stream

URL = "https://api.anthropic.com/v1"
MISSING = object()


def _blocks(arguments="{}", count=1, close=True):
    frames = []
    for index in range(count):
        frames.append({"type": "content_block_start", "index": index,
                       "content_block": {"type": "tool_use", "id": f"toolu_{index}",
                                         "name": "zero_args", "input": {}}})
        if arguments is not None:
            frames.append({"type": "content_block_delta", "index": index,
                           "delta": {"type": "input_json_delta", "partial_json": arguments}})
        if close:
            frames.append({"type": "content_block_stop", "index": index})
    return frames


def _termination(reason=MISSING):
    delta = {} if reason is MISSING else {"stop_reason": reason}
    return {"type": "message_delta", "delta": delta, "usage": {"output_tokens": 3}}


async def _run(monkeypatch, frames, failure=None):
    return await _stream(monkeypatch, ["data: " + json.dumps(f) for f in frames],
                         url=URL, failure=failure)


def _rejected(chunks, events):
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" not in chunks
    assert any(e.get("status") == 502 and e.get("fallback_eligible") is False for e in events)


@pytest.mark.parametrize("arguments", ["{}", None, '{"a":1}'])
@pytest.mark.parametrize("count", [1, 2])
async def test_valid_tool_use_releases_once_after_success(monkeypatch, arguments, count):
    chunks, events, _ = await _run(monkeypatch, _blocks(arguments, count) + [
        _termination("tool_use"), {"type": "message_stop"},
    ])
    released = [e["calls"] for e in events if e.get("type") == "tool_calls"]
    assert len(released) == 1
    assert [c["id"] for c in released[0]] == [f"toolu_{i}" for i in range(count)]
    assert all(json.loads(c["arguments"]) == ({"a": 1} if arguments == '{"a":1}' else {})
               for c in released[0])
    assert "data: [DONE]\n\n" in chunks


@pytest.mark.parametrize("reason", ["end_turn", "stop_sequence"])
async def test_normal_text_termination(monkeypatch, reason):
    chunks, events, _ = await _run(monkeypatch, [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "answer"}},
        {"type": "content_block_stop", "index": 0}, _termination(reason), {"type": "message_stop"},
    ])
    assert any(e.get("delta") == "answer" for e in events)
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" in chunks


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "pause_turn", "unknown", MISSING,
                                     None, "", 1, [], {}, False])
async def test_unsuccessful_absent_or_malformed_reason(monkeypatch, tools, reason):
    chunks, events, _ = await _run(monkeypatch, (_blocks() if tools else []) + [
        _termination(reason), {"type": "message_stop"},
    ])
    _rejected(chunks, events)


@pytest.mark.parametrize("reason", ["end_turn", "stop_sequence"])
async def test_tools_require_tool_use_reason(monkeypatch, reason):
    chunks, events, _ = await _run(monkeypatch, _blocks() + [
        _termination(reason), {"type": "message_stop"},
    ])
    _rejected(chunks, events)


@pytest.mark.parametrize("frames", [
    [_termination("tool_use"), {"type": "message_stop"}],
    _blocks("{") + [_termination("tool_use"), {"type": "message_stop"}],
    _blocks(close=False) + [_termination("tool_use"), {"type": "message_stop"}],
    _blocks() + [{"type": "message_stop"}],
    _blocks() + [_termination("tool_use")],
    _blocks() + [_termination("max_tokens"), _termination("tool_use"), {"type": "message_stop"}],
    _blocks() + [{"type": "message_delta", "delta": []}, _termination("tool_use"), {"type": "message_stop"}],
])
async def test_stop_cannot_rescue_incomplete_or_unsuccessful_generation(monkeypatch, frames):
    chunks, events, _ = await _run(monkeypatch, frames)
    _rejected(chunks, events)


async def test_usage_only_delta_does_not_erase_valid_reason(monkeypatch):
    chunks, events, _ = await _run(monkeypatch, _blocks() + [
        _termination("tool_use"), {"type": "message_delta", "usage": {"output_tokens": 7}},
        {"type": "message_stop"},
    ])
    assert any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" in chunks


async def test_transport_interruption_after_success_reason_still_withholds_calls(monkeypatch):
    chunks, events, _ = await _run(monkeypatch, _blocks() + [_termination("tool_use")],
                                  failure=httpx.RemoteProtocolError("interrupted"))
    _rejected(chunks, events)


@pytest.mark.parametrize("initial_input", [MISSING, None, False, 0, "", [], "{}"])
async def test_no_argument_deltas_require_explicit_initial_object(monkeypatch, initial_input):
    frames = _blocks(None)
    block = frames[0]["content_block"]
    if initial_input is MISSING:
        del block["input"]
    else:
        block["input"] = initial_input
    chunks, events, _ = await _run(monkeypatch, frames + [
        _termination("tool_use"), {"type": "message_stop"},
    ])
    _rejected(chunks, events)
