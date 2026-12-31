"""What a client may receive of the server-only tool history fields.

``native_call`` and ``native_result`` are stored on a tool event so a later
turn can replay it to the model. They are not part of the stream contract:
the route removes them from the events it sends to the client and keeps them
on the metadata it persists. Driven through the real chat route.
"""

import json

import pytest

import routes.chat_routes as chat_routes
from src.tool_history import NATIVE_CALL_KEY, NATIVE_RESULT_KEY, REPLAY_ONLY_EVENT_KEYS, project_tool_history
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

CALL = {"id": "call-1", "name": "web_search", "arguments": '{"query": "weather Rome"}'}
RESULT = {"content": "### web_search\n```\nRome: 21 C\n```", "arms_gate": True}


def _tool_event():
    return {
        "round": 1, "tool": "web_search", "command": "weather Rome", "output": "Rome: 21 C",
        "exit_code": 0, NATIVE_CALL_KEY: dict(CALL), NATIVE_RESULT_KEY: dict(RESULT),
    }


def _sse(payload):
    return f"data: {json.dumps(payload)}\n\n"


async def _run_route(monkeypatch, chunks):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured, agent_chunks=chunks, capture_completion=True)
    response = await endpoint(_RouteRequest("agent"))
    sent = [chunk async for chunk in response.body_iterator]
    return captured, sent


def _events_of_type(sent, kind):
    events = []
    for chunk in sent:
        if isinstance(chunk, bytes):
            chunk = chunk.decode()
        if chunk.startswith("data: ") and chunk[6:].strip() != "[DONE]":
            event = json.loads(chunk[6:])
            if event.get("type") == kind:
                events.append(event)
    return events


def _saved_metrics(captured):
    assert captured.get("saved"), "the turn must be persisted"
    args, _kwargs = captured["saved"][0]
    return next(a for a in args if isinstance(a, dict) and "tool_events" in a)


@pytest.mark.asyncio
async def test_final_metrics_event_hides_replay_fields_but_persistence_keeps_them(monkeypatch):
    metrics = {"type": "metrics", "data": {"model": "selected-model", "tool_events": [_tool_event()]}}

    captured, sent = await _run_route(monkeypatch, [_sse({"delta": "It is 21 C."}), _sse(metrics), "data: [DONE]\n\n"])

    shown = _events_of_type(sent, "metrics")[0]["data"]["tool_events"][0]
    assert not set(REPLAY_ONLY_EVENT_KEYS) & set(shown)
    assert (shown["tool"], shown["command"], shown["output"], shown["exit_code"]) == (
        "web_search", "weather Rome", "Rome: 21 C", 0)
    assert not any(key in "".join(str(c) for c in sent) for key in REPLAY_ONLY_EVENT_KEYS)
    stored = _saved_metrics(captured)["tool_events"][0]
    assert stored[NATIVE_CALL_KEY] == CALL
    assert stored[NATIVE_RESULT_KEY] == RESULT


@pytest.mark.asyncio
async def test_persisted_event_still_replays_to_the_model_after_streaming(monkeypatch):
    metrics = {"type": "metrics", "data": {"model": "selected-model", "tool_events": [_tool_event()]}}

    captured, _sent = await _run_route(monkeypatch, [_sse({"delta": "It is 21 C."}), _sse(metrics), "data: [DONE]\n\n"])

    saved = {"role": "assistant", "content": "It is 21 C.", "metadata": _saved_metrics(captured)}
    replayed = project_tool_history([{"role": "user", "content": "Weather in Rome?"}, saved])
    assert replayed[1]["tool_calls"][0]["id"] == "call-1"
    assert replayed[2]["content"] == RESULT["content"]


@pytest.mark.asyncio
async def test_terminal_failure_event_hides_replay_fields_too(monkeypatch):
    terminal = {"type": "agent_terminal", "data": {
        "failed": True, "failure": {"status": 500}, "model": "selected-model", "tool_events": [_tool_event()]}}

    captured, sent = await _run_route(monkeypatch, [_sse(terminal), "data: [DONE]\n\n"])

    shown = _events_of_type(sent, "agent_terminal")[0]["data"]["tool_events"][0]
    assert not set(REPLAY_ONLY_EVENT_KEYS) & set(shown)
    assert shown["tool"] == "web_search"
    stored = _saved_metrics(captured)["tool_events"][0]
    assert stored[NATIVE_CALL_KEY] == CALL and stored[NATIVE_RESULT_KEY] == RESULT


@pytest.mark.asyncio
async def test_events_without_replay_fields_reach_the_client_unchanged(monkeypatch):
    plain = {"round": 1, "tool": "bash", "command": "ls", "output": "a\nb", "exit_code": 0}
    metrics = {"type": "metrics", "data": {"model": "selected-model", "tool_events": [plain]}}

    _captured, sent = await _run_route(monkeypatch, [_sse({"delta": "ok"}), _sse(metrics), "data: [DONE]\n\n"])

    assert _events_of_type(sent, "metrics")[0]["data"]["tool_events"] == [plain]


def test_client_event_returns_the_same_object_when_there_is_nothing_to_remove():
    state = chat_routes._AgentRenderState()
    plain = {"type": "metrics", "data": {"tool_events": [{"tool": "bash"}]}}

    assert state.client_event(plain, REPLAY_ONLY_EVENT_KEYS) is plain
    assert state.client_event({"type": "metrics", "data": {}}, REPLAY_ONLY_EVENT_KEYS) is not None
    assert state.client_event(plain, ()) is plain


def test_client_event_copies_instead_of_mutating_the_persisted_original():
    state = chat_routes._AgentRenderState()
    original = {"type": "metrics", "data": {"model": "m", "tool_events": [_tool_event(), "not-a-dict"]}}

    shown = state.client_event(original, REPLAY_ONLY_EVENT_KEYS)

    assert shown is not original
    assert shown["data"]["model"] == "m"
    assert shown["data"]["tool_events"][1] == "not-a-dict"
    assert NATIVE_CALL_KEY in original["data"]["tool_events"][0]
    assert NATIVE_RESULT_KEY in original["data"]["tool_events"][0]
