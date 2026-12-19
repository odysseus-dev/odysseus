"""Gate 03: a native Ollama tool call without a function name is not dropped.

The adapter appended only calls that had a name, so a nameless one vanished: the
rest of the batch was released as if it were the whole batch, and a turn whose only
call was nameless ended as an ordinary answer with no tool call and no error.
A provider batch is released whole or not at all, like every other malformed shape.
"""
import json

import pytest

from tests.test_provider_protocol_compat import _stream

URL = "http://localhost:11434"


def _frame(calls, **fields):
    return json.dumps({"message": {"tool_calls": calls}, **fields})


def _good(call_id="native-a", name="web_search", arguments=None):
    return {"id": call_id, "function": {"name": name, "arguments": arguments if arguments is not None else {"q": "x"}}}


NAMELESS = {
    "empty_function": {"id": "n", "function": {}},
    "missing_function": {"id": "n"},
    "null_function": {"id": "n", "function": None},
    "null_name": {"id": "n", "function": {"name": None, "arguments": {}}},
    "empty_name": {"id": "n", "function": {"name": "", "arguments": {}}},
    "arguments_only": {"id": "n", "function": {"arguments": {"q": "x"}}},
}


def _rejected(chunks, events):
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" not in chunks
    assert any(e.get("status") == 502 and e.get("fallback_eligible") is False for e in events)


@pytest.mark.parametrize("shape", sorted(NAMELESS))
async def test_a_nameless_call_alone_is_an_incomplete_stream_not_an_answer(monkeypatch, shape):
    chunks, events, _ = await _stream(monkeypatch, [
        _frame([NAMELESS[shape]], done=True, done_reason="stop")], url=URL)

    _rejected(chunks, events)


@pytest.mark.parametrize("shape", sorted(NAMELESS))
@pytest.mark.parametrize("position", ["before", "after"])
async def test_a_nameless_call_beside_a_valid_one_rejects_the_whole_batch(monkeypatch, shape, position):
    calls = [NAMELESS[shape], _good()] if position == "before" else [_good(), NAMELESS[shape]]
    chunks, events, _ = await _stream(monkeypatch, [_frame(calls, done=True, done_reason="stop")], url=URL)

    _rejected(chunks, events)


async def test_a_nameless_call_in_a_later_frame_rejects_the_batch_already_buffered(monkeypatch):
    chunks, events, _ = await _stream(monkeypatch, [
        _frame([_good()], done=False),
        _frame([NAMELESS["empty_function"]], done=False),
        _frame([], done=True, done_reason="stop")], url=URL)

    _rejected(chunks, events)


async def test_control_a_named_batch_and_a_plain_answer_are_unchanged(monkeypatch):
    chunks, events, _ = await _stream(monkeypatch, [
        _frame([_good("a"), _good("b", "read_file", {"path": "/a"})], done=True, done_reason="stop")], url=URL)
    released = [e["calls"] for e in events if e.get("type") == "tool_calls"]
    assert [c["id"] for c in released[0]] == ["a", "b"]
    assert "data: [DONE]\n\n" in chunks

    chunks, events, _ = await _stream(monkeypatch, [
        json.dumps({"message": {"content": "Hello."}, "done": True, "done_reason": "stop"})], url=URL)
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" in chunks
