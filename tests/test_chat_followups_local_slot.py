"""Follow-up suggestions share the single local model slot with the answer.

These run the real chat route, model stream and slot against a small server on
127.0.0.1. Replacing the model call would hide a request that waits for a slot
its own turn still holds.
"""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

import routes.chat_routes as chat_routes
import src.llm_core as llm_core
from tests.helpers.authority_fixtures import route_ingress  # noqa: F401  (route-equivalent authority, see helper)
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("route_ingress")]

ANSWER = "Sourdough rises slowly because wild yeast ferments more gently."
QUESTION = "How warm should the dough be?"
SOURCES = [{"title": "Bread", "url": "https://bread.example/", "snippet": "Wild yeast is slow."}]


@asynccontextmanager
async def _model_server(hold_suggestions=None):
    """Serve OpenAI chat completions and record what each request was for."""
    seen = []

    async def handle(reader, writer):
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
                size = next((int(line.split(":")[1]) for line in head.split("\r\n") if line.startswith("content-length:")), 0)
                body = json.loads(await reader.readexactly(size) or b"{}")
                if not head.startswith("post") or "chat/completions" not in head.split("\r\n")[0]:
                    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\n\r\n{}")
                else:
                    suggesting = "follow-up questions" in json.dumps(body.get("messages"))
                    seen.append("suggestions" if suggesting else "answer")
                    if suggesting and hold_suggestions is not None:
                        await hold_suggestions.wait()
                    text = QUESTION if suggesting else ANSWER
                    if body.get("stream"):
                        kind = "text/event-stream"
                        events = [{"choices": [{"index": 0, "delta": {"content": text}}]},
                                  {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
                        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
                    else:
                        kind = "application/json"
                        data = json.dumps({"choices": [{"index": 0, "finish_reason": "stop",
                                                        "message": {"role": "assistant", "content": text}}]})
                    writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {len(data)}\r\n\r\n{data}".encode())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/chat/completions", seen
    finally:
        server.close()


def _chat(monkeypatch, url, captured, web_sources=()):
    real_stream = chat_routes.stream_llm_with_fallback
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured, endpoint_url=url)
    monkeypatch.setattr(chat_routes, "stream_llm_with_fallback", real_stream)
    monkeypatch.setenv("ODYSSEUS_LOCAL_MODEL_GATE", "true")
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUPS", "1")
    monkeypatch.setenv("ODYSSEUS_SPEC_IMAGES", "0")
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUP_TIMEOUT", "3")
    build_context = chat_routes.build_chat_context

    async def with_sources(*args, **kwargs):
        context = await build_context(*args, **kwargs)
        context.web_sources = list(web_sources)
        return context

    def save(*args, **kwargs):
        captured.setdefault("saved", []).append(args[3])
        return "message-1"

    monkeypatch.setattr(chat_routes, "build_chat_context", with_sources)
    monkeypatch.setattr(chat_routes, "save_assistant_response", save)
    monkeypatch.setattr(chat_routes, "attach_late_response_extras", lambda *args, **kwargs: None)
    return endpoint


def _position(chunks, text):
    return next((i for i, chunk in enumerate(chunks) if text in chunk), -1)


@pytest.mark.parametrize("web_sources", [(), SOURCES], ids=["without-web-search", "with-web-search"])
async def test_suggestions_arrive_between_the_saved_answer_and_done(monkeypatch, web_sources):
    captured = {}
    async with _model_server() as (url, seen):
        response = await _chat(monkeypatch, url, captured, web_sources)(_RouteRequest("chat"))
        async with asyncio.timeout(20):
            chunks = [chunk async for chunk in response.body_iterator]

    assert seen == ["answer", "suggestions"]
    assert captured["saved"] == [ANSWER]
    saved, suggested, done = (_position(chunks, text) for text in ("message_saved", QUESTION, "[DONE]"))
    assert -1 < saved < suggested < done
    assert llm_core._local_model_gate_key(url) not in llm_core._LOCAL_MODEL_CURRENT


async def test_done_does_not_wait_for_a_slot_another_chat_holds(monkeypatch):
    async with _model_server() as (url, seen):
        response = await _chat(monkeypatch, url, {})(_RouteRequest("chat"))
        release, held = asyncio.Event(), asyncio.Event()

        async def other_chat():
            async with llm_core._local_model_slot(url, "selected-model"):
                held.set()
                await release.wait()

        other = None
        chunks = []
        async with asyncio.timeout(20):
            async for chunk in response.body_iterator:
                chunks.append(chunk)
                if "message_saved" in chunk:
                    other = asyncio.create_task(other_chat())
                    await held.wait()
        assert not release.is_set()
        release.set()
        await other

    assert seen == ["answer"]
    assert _position(chunks, "message_saved") < _position(chunks, "[DONE]")


async def test_stopping_during_the_suggestions_keeps_one_answer_and_frees_the_slot(monkeypatch):
    captured, hold = {}, asyncio.Event()
    async with _model_server(hold) as (url, seen):
        response = await _chat(monkeypatch, url, captured)(_RouteRequest("chat"))

        async def read():
            async for _chunk in response.body_iterator:
                pass

        reader = asyncio.create_task(read())
        async with asyncio.timeout(20):
            while "suggestions" not in seen:
                await asyncio.sleep(0.01)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
        hold.set()

    assert captured["saved"] == [ANSWER]
    assert "added_messages" not in captured
    assert llm_core._local_model_gate_key(url) not in llm_core._LOCAL_MODEL_CURRENT


async def test_done_is_held_until_the_stream_has_closed():
    events = []

    async def upstream(error=None):
        try:
            yield "data: answer\n\n"
            yield "data: [DONE]\n\n"
            if error:
                raise error
        finally:
            events.append("closed")

    async for chunk in chat_routes._done_after_stream_closes(upstream()):
        events.append(chunk)
    assert events == ["data: answer\n\n", "closed", "data: [DONE]\n\n"]

    # A failure after the answer still reports the complete answer first.
    events.clear()
    with pytest.raises(RuntimeError):
        async for chunk in chat_routes._done_after_stream_closes(upstream(RuntimeError("late"))):
            events.append(chunk)
    assert events == ["data: answer\n\n", "closed", "data: [DONE]\n\n"]
