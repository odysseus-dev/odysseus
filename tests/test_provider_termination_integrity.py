"""Offline native-call release checks at provider termination boundaries."""
import json

import pytest

from src import llm_core
from tests.test_provider_protocol_compat import _call, _sse, _stream


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize("reason", ["length", "content_filter", "error", "unknown"])
async def test_unsuccessful_selected_generation_never_releases_calls(monkeypatch, reason, done):
    lines = [_sse({"tool_calls": [{**_call("a"), "index": 0}]}),
             "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": reason}]})]
    if done:
        lines.append("data: [DONE]")
    chunks, events, _ = await _stream(monkeypatch, lines)
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert any(e.get("fallback_eligible") is False and e.get("status") == 502 for e in events)
    assert "data: [DONE]\n\n" not in chunks


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize("reason", ["stop", "tool_calls", "function_call"])
async def test_successful_termination_releases_complete_calls(monkeypatch, reason, done):
    lines = [_sse({"tool_calls": [{**_call("a", arguments="{}"), "index": 0}]}),
             "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": reason}]})]
    if done:
        lines.append("data: [DONE]")
    chunks, events, _ = await _stream(monkeypatch, lines)
    assert len([e for e in events if e.get("type") == "tool_calls"]) == 1
    assert "data: [DONE]\n\n" in chunks


@pytest.mark.parametrize("done", [False, True])
async def test_other_choice_cannot_confirm_selected_generation(monkeypatch, done):
    lines = [_sse({"tool_calls": [{**_call("a"), "index": 0}]}),
             "data: " + json.dumps({"choices": [
                 {"delta": {}, "finish_reason": "length"},
                 {"delta": {}, "finish_reason": "stop"},
             ]})]
    if done:
        lines.append("data: [DONE]")
    _, events, _ = await _stream(monkeypatch, lines)
    assert not any(e.get("type") == "tool_calls" for e in events)


@pytest.mark.parametrize("arguments", [None, "", " ", "null", "{", "[]"])
async def test_incomplete_argument_serialization_is_not_zero_argument_call(monkeypatch, arguments):
    _, events, _ = await _stream(monkeypatch, [
        _sse({"tool_calls": [{**_call("a", arguments=arguments), "index": 0}]}),
        "data: [DONE]",
    ])
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert any(e.get("fallback_eligible") is False for e in events)


async def test_missing_arguments_are_not_zero_argument_call(monkeypatch):
    call = _call("a")
    del call["function"]["arguments"]
    _, events, _ = await _stream(monkeypatch, [_sse({"tool_calls": [call]}), "data: [DONE]"])
    assert not any(e.get("type") == "tool_calls" for e in events)


@pytest.mark.parametrize("arguments", [None, "", "{}"])
def test_dispatch_validator_requires_explicit_serialized_object(arguments):
    call = {"id": "a", "name": "zero_args", "arguments": arguments}
    assert llm_core._native_stream_calls_valid([call]) == (arguments == "{}")
    del call["arguments"]
    assert not llm_core._native_stream_calls_valid([call])


@pytest.mark.parametrize("done", [False, True])
async def test_later_success_does_not_erase_unsuccessful_termination(monkeypatch, done):
    lines = [_sse({"tool_calls": [{**_call("a"), "index": 0}]})]
    for reason in ["length", "tool_calls"]:
        lines.append("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": reason}]}))
    if done:
        lines.append("data: [DONE]")
    _, events, _ = await _stream(monkeypatch, lines)
    assert not any(e.get("type") == "tool_calls" for e in events)
