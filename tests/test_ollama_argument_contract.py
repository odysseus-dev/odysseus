"""Offline native Ollama argument and release contract."""
import json

import httpx
import pytest

from tests.test_provider_protocol_compat import _stream

URL = "http://localhost:11434"
MISSING = object()


def _call(arguments=MISSING, call_id="native-a"):
    function = {"name": "zero_args"}
    if arguments is not MISSING:
        function["arguments"] = arguments
    return {"id": call_id, "function": function}


def _frame(calls=(), **fields):
    return json.dumps({"message": {"tool_calls": list(calls)}, **fields})


def _rejected(chunks, events, status=502):
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" not in chunks
    assert any(e.get("status") == status for e in events)
    if status == 502:
        assert any(e.get("fallback_eligible") is False for e in events)


@pytest.mark.parametrize("arguments", [MISSING, None, [], False, 0, "", "{}", "null", [1], 1])
async def test_invalid_native_argument_containers_reject_whole_batch(monkeypatch, arguments):
    chunks, events, _ = await _stream(monkeypatch, [
        _frame([_call({}, "valid"), _call(arguments)], done=True, done_reason="stop"),
    ], url=URL)
    _rejected(chunks, events)


@pytest.mark.parametrize("same_frame", [False, True])
async def test_explicit_empty_object_and_parallel_provider_ids(monkeypatch, same_frame):
    calls = [_call({}, "native/a"), _call({"path": "/a"}, "native/b")]
    lines = ([_frame(calls, done=True, done_reason="stop")] if same_frame else
             [_frame([calls[0]], done=False), _frame([calls[1]], done=False),
              _frame(done=True, done_reason="stop")])
    chunks, events, _ = await _stream(monkeypatch, lines, url=URL)
    released = [e["calls"] for e in events if e.get("type") == "tool_calls"]
    assert len(released) == 1
    assert [c["id"] for c in released[0]] == ["native/a", "native/b"]
    assert [json.loads(c["arguments"]) for c in released[0]] == [{}, {"path": "/a"}]
    assert "data: [DONE]\n\n" in chunks


async def test_duplicate_identity_rejects_valid_native_objects(monkeypatch):
    chunks, events, _ = await _stream(monkeypatch, [
        _frame([_call({}, "dup"), _call({}, "dup")], done=True),
    ], url=URL)
    _rejected(chunks, events)


@pytest.mark.parametrize("failure", [None, httpx.ReadTimeout("interrupted"),
                                     httpx.RemoteProtocolError("interrupted")])
async def test_interrupted_generation_never_releases_complete_calls(monkeypatch, failure):
    chunks, events, _ = await _stream(monkeypatch, [_frame([_call({})], done=False)],
                                     url=URL, failure=failure)
    _rejected(chunks, events, 504 if isinstance(failure, httpx.ReadTimeout) else 502)


@pytest.mark.parametrize("reason", ["length", "error", "unknown", None, [], False])
async def test_done_with_unsuccessful_or_malformed_reason_never_releases(monkeypatch, reason):
    chunks, events, _ = await _stream(monkeypatch, [
        _frame([_call({})], done=True, done_reason=reason),
    ], url=URL)
    _rejected(chunks, events)


async def test_legacy_done_flag_with_explicit_object_still_works(monkeypatch):
    chunks, events, _ = await _stream(monkeypatch, [_frame([_call({})], done=True)], url=URL)
    assert any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" in chunks
