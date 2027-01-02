"""Regression coverage for releasing a chat provider on disconnect."""

import asyncio

import pytest

import routes.chat_routes as chat_routes
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint
from tests.helpers.authority_fixtures import route_ingress  # noqa: F401

pytestmark = pytest.mark.usefixtures("route_ingress")


@pytest.mark.asyncio
async def test_request_owned_chat_close_releases_provider_and_saves_partial(monkeypatch):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured)
    provider_closed = False

    async def provider(*args, **kwargs):
        nonlocal provider_closed
        try:
            yield 'data: {"delta": "partial answer"}\n\n'
            yield 'data: {"delta": "unseen"}\n\n'
        finally:
            provider_closed = True

    monkeypatch.setattr(chat_routes, "stream_llm_with_fallback", provider)
    response = await endpoint(_RouteRequest("chat"))
    iterator = response.body_iterator
    async for chunk in iterator:
        if 'partial answer' in chunk:
            break
    else:
        pytest.fail("provider text was not forwarded")

    await iterator.aclose()

    assert provider_closed
    messages = captured.get("added_messages", [])
    assert len(messages) == 1
    assert messages[0].role == "assistant"
    assert messages[0].content == "partial answer"
    assert messages[0].metadata["stopped"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "agent"])
@pytest.mark.parametrize("done", [False, True])
async def test_detached_timeout_leaves_one_safe_failure(monkeypatch, mode, done):
    from src import agent_runs

    monkeypatch.setattr(agent_runs, "_RUNS", {})
    monkeypatch.setattr(agent_runs, "_schedule_evict", lambda *args, **kwargs: None)
    captured = {}
    error = 'event: error\ndata: {"status": 504, "error": "private provider detail"}\n\n'
    chunks = [error] + (["data: [DONE]\n\n"] if done else [])
    endpoint = _chat_stream_endpoint(
        monkeypatch, mode, captured, chat_chunks=chunks, agent_chunks=chunks, capture_completion=True,
    )
    request = _RouteRequest(mode)
    request._form["compare_mode"] = "false"
    response = await endpoint(request)
    events = [chunk async for chunk in response.body_iterator]
    assert error in events
    assert "data: [DONE]\n\n" not in events
    assert not agent_runs.is_active("session-1")
    assert "post_processed" not in captured
    assert len(captured.get("saved", [])) == 1
    args, _ = captured["saved"][0]
    assert "HTTP 504" in args[3]
    assert args[4]["failed"] is True
    assert args[4]["failure"]["status"] == 504
    assert "private provider detail" not in str(args[3:5])


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [False, True])
async def test_detached_agent_done_requires_recovery_after_provider_error(monkeypatch, recovered):
    from src import agent_runs

    monkeypatch.setattr(agent_runs, "_RUNS", {})
    monkeypatch.setattr(agent_runs, "_schedule_evict", lambda *args, **kwargs: None)
    captured = {}
    error = 'event: error\ndata: {"status": 504, "error": "Read timeout"}\n\n'
    done = "data: [DONE]\n\n"
    chunks = ['data: {"delta": "Partial answer"}\n\n', error]
    if recovered:
        chunks.append('data: {"type": "final_response", "content": "Recovered answer"}\n\n')
    chunks.append(done)
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, agent_chunks=chunks, capture_completion=True,
    )
    request = _RouteRequest("agent")
    request._form["compare_mode"] = "false"
    response = await endpoint(request)
    events = [chunk async for chunk in response.body_iterator]

    [(args, _)] = captured["saved"]
    if recovered:
        assert args[3] == "Recovered answer"
        assert not args[4].get("failed")
        assert done in events
    else:
        assert args[3] == "Partial answer\n\n[Agent stopped: Model request failed (HTTP 504)]"
        assert args[4]["failed"] is True
        assert done not in events
        assert "post_processed" not in captured


@pytest.mark.asyncio
async def test_stop_during_reasoning_separates_interrupted_request_from_next_turn(monkeypatch):
    from src.stopped_answers import DRAFT_KEY, NOTICE

    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured,
        agent_chunks=['data: {"delta":"private reasoning","thinking":true}\n\n', asyncio.CancelledError()],
    )
    response = await endpoint(_RouteRequest("agent"))
    with pytest.raises(asyncio.CancelledError):
        async for _ in response.body_iterator:
            pass

    saved, = captured.get("added_messages", [])
    assert saved.role == "assistant" and saved.content == NOTICE
    assert saved.metadata["stopped"] and saved.metadata["unverified"]
    assert DRAFT_KEY not in saved.metadata
    assert "private reasoning" not in str(saved.metadata)
    assert saved.metadata["stopped_before_answer"] is True


@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("stored", [True, False])
def test_preview_only_replays_cancelled_empty_turn_on_resume(resume, stored):
    from types import SimpleNamespace

    from src.clean_agent_preview import conversation
    from src.stopped_answers import NOTICE
    from src.tool_approval_scopes import sanitize_client_message_metadata

    marker = {"stopped_before_answer": True}
    assert not sanitize_client_message_metadata(marker.copy())
    prior = [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi"}]
    stopped = [{"role": "user", "content": "List cities"},
               {"role": "assistant", "content": NOTICE, "metadata": marker}]
    current = {"role": "user", "content": "Continue from where you left off." if resume else "Reply ready"}
    history = prior + stopped + ([current] if stored else [])
    result = conversation(SimpleNamespace(history=history), [current])
    assert [m["content"] for m in result] == ["Hello", "Hi", *(["List cities", NOTICE] if resume else []), current["content"]]
    assert history[2]["content"] == "List cities"


def test_takeover_stop_during_reasoning_keeps_saved_student_turn_in_conversation():
    from types import SimpleNamespace

    from src.clean_agent_preview import conversation

    state = chat_routes._AgentRenderState(takeover={"from": "student", "to": "teacher"}, earlier_sources=["tool result: web_search"])
    state.reasoning = "thinking before answering"
    _, metadata = state.interrupted({})
    assert "stopped_before_answer" not in metadata

    # Even if a second assistant message carried stopped_before_answer, conversation()
    # must never drop an earlier saved student response on the same user turn.
    history_session = SimpleNamespace(history=[
        {"role": "user", "content": "Summarize the page."},
        {"role": "assistant", "content": "Student partial answer", "metadata": {}},
        {"role": "assistant", "content": "[Interrupted]", "metadata": {"stopped_before_answer": True}},
    ])
    messages = conversation(history_session, [{"role": "user", "content": "Next question."}])
    contents = [m.get("content", "") for m in messages]
    assert "Student partial answer" in contents
