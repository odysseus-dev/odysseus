"""The public stream owns its reader until cleanup, including local retries."""
import asyncio
from contextlib import aclosing
import json

import httpx
import pytest

from src import llm_core


LOCAL = "http://127.0.0.1:18403/v1"


class ReaderFailure(Exception):
    pass


class CleanupFailure(Exception):
    pass


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_LOCAL_MODEL_GATE", "true")
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    return llm_core._local_model_gate_key(LOCAL)


class ObservedLock(llm_core._CrossLoopLock):
    """Observe the existing admission lock, without adding another gate."""

    def __init__(self, trace):
        super().__init__()
        self.trace = trace
        self.waiting = asyncio.Event()

    async def acquire(self):
        if self.locked():
            self.waiting.set()
        result = await super().acquire()
        self.trace.append("slot_enter")
        return result

    def release(self):
        self.trace.append("slot_exit")
        super().release()


async def settle_tasks(tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("ending", ["exhaustion", "close", "cancel", "failure"])
async def test_reader_settlement_precedes_same_origin_release(monkeypatch, gate, ending):
    trace = []
    lock = ObservedLock(trace)
    llm_core._LOCAL_MODEL_LOCKS[gate] = lock
    first_seen, reading = asyncio.Event(), asyncio.Event()
    cleanup_started, release_cleanup = asyncio.Event(), asyncio.Event()
    follower_entered = asyncio.Event()
    readers = []
    token = object()

    async def reader(url, model, messages, **kwargs):
        if model == "follower":
            follower_entered.set()
            yield token
            return
        try:
            yield token
            if ending == "cancel":
                reading.set()
                await asyncio.Event().wait()
            if ending == "failure":
                raise ReaderFailure("provider reader failed")
        finally:
            trace.append("reader_cleanup_start")
            cleanup_started.set()
            await release_cleanup.wait()
            trace.append("reader_cleanup_done")

    def inner(*args, **kwargs):
        result = reader(*args, **kwargs)
        readers.append(result)  # do not let GC make a missing close look correct
        return result

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)

    async def consume():
        async with aclosing(llm_core.stream_llm(LOCAL, "owner", [])) as stream:
            assert await anext(stream) is token
            first_seen.set()
            if ending != "close":
                assert [chunk async for chunk in stream] == []

    async def follow():
        return [chunk async for chunk in llm_core.stream_llm(LOCAL, "follower", [])]

    owner = asyncio.create_task(consume())
    tasks = [owner]
    try:
        async with asyncio.timeout(5):
            await first_seen.wait()
            if ending == "cancel":
                await reading.wait()
                owner.cancel()
                await cleanup_started.wait()
            assert cleanup_started.is_set(), "public close returned without closing its reader"
            assert not owner.done()
            assert lock.locked()
            assert llm_core._LOCAL_MODEL_CURRENT[gate]["task"] is owner
            follower = asyncio.create_task(follow())
            tasks.append(follower)
            await lock.waiting.wait()
            assert not follower_entered.is_set()
            assert trace == ["slot_enter", "reader_cleanup_start"]
            release_cleanup.set()
            if ending == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await owner
            elif ending == "failure":
                with pytest.raises(ReaderFailure, match="provider reader failed"):
                    await owner
            else:
                await owner
            assert await follower == [token]
            assert trace == ["slot_enter", "reader_cleanup_start", "reader_cleanup_done",
                             "slot_exit", "slot_enter", "slot_exit"]
            assert not lock.locked()
            assert llm_core._LOCAL_MODEL_CURRENT == {}
            assert gate not in llm_core._LOCAL_MODEL_WAITING_FOREGROUND
            assert all(task.done() for task in tasks)
            assert all(stream.ag_frame is None for stream in readers)
    finally:
        release_cleanup.set()
        async with asyncio.timeout(5):
            await settle_tasks(tasks)
            for stream in readers:
                await stream.aclose()


async def test_cleanup_failure_propagates_before_slot_release(monkeypatch, gate):
    trace = []
    lock = ObservedLock(trace)
    llm_core._LOCAL_MODEL_LOCKS[gate] = lock
    readers = []

    async def reader(*args, **kwargs):
        try:
            yield "delta"
        finally:
            trace.append("cleanup_failed")
            assert lock.locked()
            raise CleanupFailure("reader cleanup failed")

    def inner(*args, **kwargs):
        result = reader()
        readers.append(result)
        return result

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)
    async with asyncio.timeout(5):
        stream = llm_core.stream_llm(LOCAL, "fixture", [])
        assert await anext(stream) == "delta"
        try:
            with pytest.raises(CleanupFailure, match="reader cleanup failed"):
                await stream.aclose()
            assert trace == ["slot_enter", "cleanup_failed", "slot_exit"]
            assert not lock.locked()
            assert llm_core._LOCAL_MODEL_CURRENT == {}
        finally:
            for nested in readers:
                try:
                    await nested.aclose()
                except CleanupFailure:
                    pass


async def test_repeated_early_closes_settle_each_reader(monkeypatch, gate):
    readers, settled = [], []

    async def reader(url, model, messages, **kwargs):
        try:
            yield model
        finally:
            await asyncio.sleep(0)
            settled.append(model)

    def inner(*args, **kwargs):
        result = reader(*args, **kwargs)
        readers.append(result)
        return result

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)
    async with asyncio.timeout(5):
        try:
            for number in range(5):
                async with aclosing(llm_core.stream_llm(LOCAL, str(number), [])) as stream:
                    assert await anext(stream) == str(number)
                assert settled == [str(n) for n in range(number + 1)]
                assert gate not in llm_core._LOCAL_MODEL_LOCKS
                assert llm_core._LOCAL_MODEL_CURRENT == {}
        finally:
            for stream in readers:
                await stream.aclose()


@pytest.mark.parametrize("mode", ["distinct_local", "cloud", "disabled"])
async def test_independent_requests_keep_existing_admission(monkeypatch, gate, mode):
    first = LOCAL if mode != "cloud" else "https://provider.example.invalid/v1"
    second = "http://127.0.0.1:18404/v1" if mode == "distinct_local" else first
    if mode == "disabled":
        monkeypatch.setenv("ODYSSEUS_LOCAL_MODEL_GATE", "false")
    entered = {name: asyncio.Event() for name in ("one", "two")}
    release = asyncio.Event()
    settled = set()

    async def inner(url, model, messages, **kwargs):
        try:
            entered[model].set()
            await release.wait()
            yield model
        finally:
            settled.add(model)

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)

    async def consume(url, name):
        return [chunk async for chunk in llm_core.stream_llm(url, name, [])]

    tasks = [asyncio.create_task(consume(first, "one")),
             asyncio.create_task(consume(second, "two"))]
    try:
        async with asyncio.timeout(5):
            await entered["one"].wait()
            await entered["two"].wait()
            release.set()
            assert await asyncio.gather(*tasks) == [["one"], ["two"]]
            assert settled == {"one", "two"}
            assert llm_core._LOCAL_MODEL_CURRENT == {}
            assert all(not lock.locked() for lock in llm_core._LOCAL_MODEL_LOCKS.values())
            if mode in {"cloud", "disabled"}:
                assert llm_core._LOCAL_MODEL_LOCKS == {}
    finally:
        release.set()
        async with asyncio.timeout(5):
            await settle_tasks(tasks)


async def test_wrapper_forwards_events_and_arguments_unchanged(monkeypatch, gate):
    chunks = ["data: reasoning\n\n", "data: tools\n\n", "data: usage\n\n", "data: [DONE]\n\n"]
    messages, tools, headers = [{"role": "user", "content": "fixture"}], [], {"X-Fixture": "yes"}
    received = []

    async def inner(*args, **kwargs):
        received.append((args, kwargs))
        for chunk in chunks:
            yield chunk

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)
    kwargs = dict(temperature=0.3, max_tokens=17, headers=headers, timeout=19,
                  prompt_type="fixture", tools=tools, session_id="fixture-session",
                  tool_choice_none=True, thinking_mode="on", reasoning_effort="low")
    async with asyncio.timeout(5):
        assert [c async for c in llm_core.stream_llm(LOCAL, "fixture", messages, **kwargs)] == chunks
    assert received == [((LOCAL, "fixture", messages), kwargs)]
    assert received[0][0][2] is messages
    assert received[0][1]["tools"] is tools
    assert received[0][1]["headers"] is headers


def sse(value):
    return ("data: " + json.dumps(value) + "\n\n").encode()


class ControlledBody(httpx.AsyncByteStream):
    def __init__(self, *, ending="exhaustion", silent_timeout=False):
        self.ending, self.silent_timeout = ending, silent_timeout
        self.reading = asyncio.Event()
        self.cleanup_started, self.release_cleanup, self.cleaned = (asyncio.Event() for _ in range(3))
        self.close_count = 0

    async def __aiter__(self):
        if self.silent_timeout:
            raise httpx.ReadTimeout("fixture silent first read")
        yield sse({"choices": [{"delta": {"reasoning_content": "consider"}}]})
        if self.ending == "cancel":
            self.reading.set()
            await asyncio.Event().wait()
        if self.ending == "failure":
            raise httpx.ReadError("fixture transport failure")
        yield sse({"choices": [{"delta": {"content": "answer"}}]})
        yield sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call-1",
            "type": "function", "function": {"name": "lookup", "arguments": '{"query":"value"}'}}]},
            "finish_reason": "tool_calls"}]})
        yield sse({"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}})
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.close_count += 1
        self.cleanup_started.set()
        await self.release_cleanup.wait()
        self.cleaned.set()


@pytest.mark.parametrize("ending", ["exhaustion", "close", "cancel", "failure", "retry_close"])
async def test_actual_http_stream_settles_before_slot_release(monkeypatch, gate, ending):
    body = ControlledBody(ending=ending)
    first_body = ControlledBody(silent_timeout=True)
    first_body.release_cleanup.set()
    payloads, responses, readers = [], [], []
    native_inner = llm_core._stream_llm_inner

    def tracked_inner(*args, **kwargs):
        result = native_inner(*args, **kwargs)
        readers.append(result)
        return result

    def handle(request):
        payloads.append(json.loads(request.content))
        content = first_body if ending == "retry_close" and len(payloads) == 1 else body
        response = httpx.Response(200, stream=content)
        responses.append(response)
        return response

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    monkeypatch.setattr(llm_core, "_stream_llm_inner", tracked_inner)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda _: False)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda _: None)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "_first_token_timeout", lambda *a: 1.0)
    seen, first_seen = [], asyncio.Event()
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]

    async def consume():
        async with aclosing(llm_core.stream_llm(LOCAL, "fixture-model", [
                {"role": "user", "content": "fixture"}], tools=tools, session_id="fixture-session")) as stream:
            seen.append(await anext(stream))
            first_seen.set()
            if ending not in {"close", "retry_close"}:
                seen.extend([chunk async for chunk in stream])

    owner = asyncio.create_task(consume())
    try:
        async with asyncio.timeout(5):
            await first_seen.wait()
            if ending == "cancel":
                await body.reading.wait()
                owner.cancel()
            # MockTransport and response close are actual HTTPX boundaries.
            # On early close, a missing owner scope leaves this unset.
            if ending == "cancel":
                await body.cleanup_started.wait()
            assert body.cleanup_started.is_set(), "response cleanup did not start before public close"
            assert not owner.done()
            assert llm_core._LOCAL_MODEL_LOCKS[gate].locked()
            assert llm_core._LOCAL_MODEL_CURRENT[gate]["task"] is owner
            assert not body.cleaned.is_set()
            body.release_cleanup.set()
            if ending == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await owner
            else:
                await owner
            assert body.cleaned.is_set() and body.close_count == 1
            assert all(response.is_closed for response in responses)
            assert gate not in llm_core._LOCAL_MODEL_LOCKS
            assert llm_core._LOCAL_MODEL_CURRENT == {}
            if ending == "retry_close":
                assert first_body.cleaned.is_set() and first_body.close_count == 1
                assert len(payloads) == 2
                assert payloads[0]["session_id"] == "fixture-session"
                assert "session_id" not in payloads[1]
            elif ending == "exhaustion":
                events = [json.loads(c[6:]) for c in seen if c.startswith("data: {")]
                assert any(e.get("thinking") and e.get("delta") == "consider" for e in events)
                assert any(e.get("delta") == "answer" for e in events)
                assert next(e["calls"] for e in events if e.get("type") == "tool_calls") == [
                    {"id": "call-1", "name": "lookup", "arguments": '{"query":"value"}'}]
                assert next(e["data"] for e in events if e.get("type") == "usage") == {
                    "input_tokens": 5, "output_tokens": 3}
                assert seen[-1] == "data: [DONE]\n\n"
            elif ending == "failure":
                assert any(c.startswith("event: error") and '"status": 502' in c for c in seen)
    finally:
        body.release_cleanup.set()
        async with asyncio.timeout(5):
            await settle_tasks([owner])
            for stream in readers:
                await stream.aclose()
            await client.aclose()
