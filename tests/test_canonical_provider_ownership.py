"""Ownership and admission tests for the canonical provider pump."""
import asyncio
import json
import subprocess
import sys

import pytest
import httpx

from src import llm_core
from src.agent_runtime.canonical_provider import CandidateRound, owned_provider_round
from src.agent_runtime.invocation import (
    ExecutionInvocation,
    bind_invocation,
    current_invocation,
)
from src.agent_runtime.journal import ActionJournal, current_journal


LOCAL = "http://127.0.0.1:18403/v1"


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_LOCAL_MODEL_GATE", "true")
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    return llm_core._local_model_gate_key(LOCAL)


async def collect(url, model, *, workload="foreground"):
    async with owned_provider_round(url=url, model=model, messages=[], workload=workload) as round_task:
        chunks = []
        while (payload := await round_task.next_progress()) is not None:
            chunks.append(payload["chunk"])
        await round_task.result()
        return chunks


async def test_owned_round_fallback_is_explicit_and_runs_inside_pump(monkeypatch):
    primary = "https://primary.example.invalid/v1"
    alternate = "https://alternate.example.invalid/v1"
    seen = {}

    async def fallback_stream(candidates, messages, **kwargs):
        seen["candidates"] = candidates
        seen["messages"] = messages
        seen["kwargs"] = kwargs
        yield 'data: {"delta":"answer"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm_with_fallback", fallback_stream)
    messages = [{"role": "user", "content": "fixture"}]
    alternates = [(alternate, "model-b", {"Authorization": "fixture"})]
    async with owned_provider_round(
        url=primary, model="model-a", messages=messages,
        fallback_candidates=alternates, fallback_statuses={502, 503, 504},
    ) as task:
        chunks = []
        while (payload := await task.next_progress()) is not None:
            chunks.append(payload["chunk"])
        await task.result()

    assert chunks[-1] == "data: [DONE]\n\n"
    assert seen["candidates"] == [
        (primary, "model-a", {}), *alternates,
    ]
    assert seen["messages"] == messages
    assert seen["kwargs"]["fallback_statuses"] == {502, 503, 504}
    assert seen["kwargs"]["fallback_on_empty"] is False
    assert seen["kwargs"]["_completion"] is llm_core.StreamCompletion.STRICT


async def test_owned_round_fallback_requires_explicit_status_policy():
    with pytest.raises(ValueError, match="explicit eligible statuses"):
        async with owned_provider_round(
            url="https://primary.example.invalid/v1", model="model-a", messages=[],
            fallback_candidates=[("https://other.example.invalid/v1", "model-b", {})],
        ):
            pass


def test_candidate_round_projects_one_fallback_route():
    round_result = CandidateRound()
    frame = 'data: {"type":"fallback","answered_by":"alternate","candidate_index":1}\n\n'
    assert round_result.observe(frame) == [frame]
    assert round_result.actual_model == "alternate"
    assert round_result.fallback_route["candidate_index"] == 1
    with pytest.raises(ValueError, match="Malformed provider event"):
        round_result.observe(frame)
    round_result.observe("data: [DONE]\n\n")
    with pytest.raises(ValueError, match="after round termination"):
        round_result.observe(frame)


@pytest.mark.parametrize("barrier", [
    None,
    'data: {"type":"tool_call_delta","delta":""}\n\n',
    'data: [DONE]\n\n',
    'data: malformed payload\n\n',
])
async def test_strict_fallback_preserves_usage_and_semantic_barriers(monkeypatch, barrier):
    seen = []
    closed = []
    usage = 'data: {"type":"usage","data":{"input_tokens":3,"output_tokens":1}}\n\n'
    busy = 'event: error\ndata: {"error":"busy","status":503}\n\n'

    async def transport(url, model, messages, *, headers, _completion, **kwargs):
        assert _completion is llm_core.StreamCompletion.STRICT
        seen.append(model)
        try:
            if model == "primary":
                yield usage
                if barrier is not None:
                    yield barrier
                yield busy
            else:
                yield 'data: {"delta":"answer"}\n\n'
                yield "data: [DONE]\n\n"
        finally:
            closed.append(model)

    monkeypatch.setattr(llm_core, "stream_llm", transport)
    async with owned_provider_round(
        url="https://primary.example.invalid/v1", model="primary", messages=[],
        fallback_candidates=[("https://alternate.example.invalid/v1", "alternate", {})],
        fallback_statuses={503},
    ) as task:
        chunks = []
        while (payload := await task.next_progress()) is not None:
            chunks.append(payload["chunk"])
        await task.result()

    assert chunks[0] == usage and chunks.count(usage) == 1
    if barrier is None:
        assert seen == closed == ["primary", "alternate"]
        assert any('"answered_by": "alternate"' in chunk for chunk in chunks)
        assert busy not in chunks
        assert chunks[-1] == "data: [DONE]\n\n"
    else:
        assert seen == closed == ["primary"]
        assert chunks[1:] == [barrier, busy]


@pytest.mark.parametrize("url", ["https://cloud.example.invalid/v1", "https://other.example.invalid/v1"])
async def test_independent_cloud_requests_enter_together(monkeypatch, gate, url):
    entered = {"first": asyncio.Event(), "second": asyncio.Event()}
    release = asyncio.Event()

    async def reader(_url, model, _messages, **_kwargs):
        entered[model].set()
        await release.wait()
        yield model

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)
    requests = [asyncio.create_task(collect(url, "first")),
                asyncio.create_task(collect(url, "second"))]
    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(event.wait() for event in entered.values()))
            release.set()
            assert await asyncio.gather(*requests) == [["first"], ["second"]]
        assert llm_core._LOCAL_MODEL_LOCKS == {}
    finally:
        release.set()
        await asyncio.gather(*requests, return_exceptions=True)


async def test_local_gate_uses_origin_not_path_or_display_model(monkeypatch, gate):
    entered = {"display-one": asyncio.Event(), "display-two": asyncio.Event()}
    release_first, release_second = asyncio.Event(), asyncio.Event()
    urls = [LOCAL, "http://127.0.0.1:18403/another/path"]

    async def reader(url, model, _messages, **_kwargs):
        entered[model].set()
        await (release_first if model == "display-one" else release_second).wait()
        yield f"{url}:{model}"

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)
    first = asyncio.create_task(collect(urls[0], "display-one"))
    second = asyncio.create_task(collect(urls[1], "display-two"))
    try:
        async with asyncio.timeout(5):
            await entered["display-one"].wait()
            while llm_core._LOCAL_MODEL_WAITING_FOREGROUND.get(gate) != 1:
                await asyncio.sleep(0)
            assert llm_core._LOCAL_MODEL_WAITING_FOREGROUND[gate] == 1
            assert not entered["display-two"].is_set()
            release_first.set()
            await entered["display-two"].wait()
            release_second.set()
            results = await asyncio.gather(first, second)
        assert results == [[f"{urls[0]}:display-one"], [f"{urls[1]}:display-two"]]
    finally:
        release_first.set()
        release_second.set()
        await asyncio.gather(first, second, return_exceptions=True)


async def test_different_local_origins_enter_together(monkeypatch, gate):
    entered = {"one": asyncio.Event(), "two": asyncio.Event()}
    release = asyncio.Event()

    async def reader(_url, model, _messages, **_kwargs):
        entered[model].set()
        await release.wait()
        yield model

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)
    requests = [asyncio.create_task(collect(LOCAL, "one")),
                asyncio.create_task(collect("http://127.0.0.1:18404/v1", "two"))]
    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(event.wait() for event in entered.values()))
            release.set()
            assert await asyncio.gather(*requests) == [["one"], ["two"]]
    finally:
        release.set()
        await asyncio.gather(*requests, return_exceptions=True)


async def test_cancelling_queued_round_decrements_waiter_count(monkeypatch, gate):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def reader(_url, model, _messages, **_kwargs):
        if model == "holder":
            entered.set()
            await release.wait()
        yield model

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)
    holder = asyncio.create_task(collect(LOCAL, "holder"))

    async def cancel_queued():
        async with owned_provider_round(url=LOCAL, model="queued", messages=[]) as task:
            await task.next_progress()

    queued = None
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            queued = asyncio.create_task(cancel_queued())
            while llm_core._LOCAL_MODEL_WAITING_FOREGROUND.get(gate) != 1:
                await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            assert gate not in llm_core._LOCAL_MODEL_WAITING_FOREGROUND
            assert llm_core._LOCAL_MODEL_LOCKS[gate].locked()
            release.set()
            assert await holder == ["holder"]
    finally:
        release.set()
        await asyncio.gather(holder, *( [queued] if queued else []), return_exceptions=True)


async def test_local_queue_backpressure_is_endpoint_scoped_and_preserves_fifo(monkeypatch, gate):
    monkeypatch.setattr(llm_core.LLMConfig, "LOCAL_MODEL_QUEUE_LIMIT", 2)
    entered = asyncio.Event()
    release = asyncio.Event()
    order = []

    async def reader(_url, model, _messages, **_kwargs):
        order.append(model)
        if model == "running":
            entered.set()
            await release.wait()
        yield model

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)
    tasks = [asyncio.create_task(collect(LOCAL, "running"))]
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            for index, model in enumerate(("first", "second"), 1):
                tasks.append(asyncio.create_task(collect(LOCAL, model)))
                while llm_core._LOCAL_MODEL_WAITERS.get(gate, 0) != index:
                    await asyncio.sleep(0)
            (error,) = await collect(LOCAL, "rejected")
            failure = json.loads(error.split("data: ", 1)[1])
            assert failure == {"error": "Local model queue is full", "status": 503, "fallback_eligible": False}
            assert await collect("https://cloud.example.invalid/v1", "cloud") == ["cloud"]
            assert await collect("http://127.0.0.1:18404/v1", "other-origin") == ["other-origin"]
            release.set()
            assert await asyncio.gather(*tasks) == [["running"], ["first"], ["second"]]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert order == ["running", "cloud", "other-origin", "first", "second"]
    assert gate not in llm_core._LOCAL_MODEL_WAITERS


async def test_local_queue_timeout_keeps_running_producer_and_returns_capacity(monkeypatch, gate):
    monkeypatch.setattr(llm_core.LLMConfig, "STREAM_TIMEOUT", 0)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def reader(_url, model, _messages, **_kwargs):
        if model == "running":
            entered.set()
            await release.wait()
        yield model

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)
    running = asyncio.create_task(collect(LOCAL, "running"))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            (error,) = await collect(LOCAL, "timeout")
            assert "Local model admission timed out" in error
            assert gate not in llm_core._LOCAL_MODEL_WAITERS
            assert not running.done()
            release.set()
            assert await running == ["running"]
            assert await collect(LOCAL, "following") == ["following"]
    finally:
        release.set()
        await running


@pytest.mark.parametrize("cancel_head", [False, True])
async def test_background_queue_retains_foreground_capacity_and_fifo(monkeypatch, gate, cancel_head):
    monkeypatch.setenv("BACKGROUND_TASK_FOREGROUND_GATE", "false")
    monkeypatch.setattr(llm_core.LLMConfig, "LOCAL_MODEL_QUEUE_LIMIT", 3)
    entered, release = asyncio.Event(), asyncio.Event()
    order = []

    async def reader(_url, model, _messages, **_kwargs):
        order.append(model)
        if model == "holder":
            entered.set()
            await release.wait()
        yield model

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)
    tasks = [asyncio.create_task(collect(LOCAL, "holder"))]
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            for count, name in enumerate(("first", "second"), 1):
                tasks.append(asyncio.create_task(collect(LOCAL, name, workload="background")))
                while llm_core._LOCAL_MODEL_WAITERS.get(gate) != count:
                    await asyncio.sleep(0)
            (full,) = await collect(LOCAL, "overflow", workload="background")
            assert json.loads(full.split("data: ", 1)[1]) == {
                "error": "Local model queue is full", "status": 503, "fallback_eligible": False}
            tasks.append(asyncio.create_task(collect(LOCAL, "foreground")))
            while llm_core._LOCAL_MODEL_WAITING_FOREGROUND.get(gate) != 1:
                await asyncio.sleep(0)
            assert llm_core._LOCAL_MODEL_WAITERS[gate] == 3
            if cancel_head:
                head = tasks.pop(1)
                head.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await head
            release.set()
            await asyncio.gather(*tasks)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert order == ["holder", "foreground", *([] if cancel_head else ["first"]), "second"]
    assert gate not in llm_core._LOCAL_MODEL_BACKGROUND_QUEUE
    assert gate not in llm_core._LOCAL_MODEL_WAITERS
    assert gate not in llm_core._LOCAL_MODEL_LOCKS


def test_local_admission_retires_contended_origin_before_next_event_loop(gate):
    async def run():
        entered = asyncio.Event()

        async def follower():
            async with llm_core._local_model_slot(LOCAL, "follower"):
                entered.set()

        async with asyncio.timeout(5):
            async with llm_core._local_model_slot(LOCAL, "first"):
                queued = asyncio.create_task(follower())
                while llm_core._LOCAL_MODEL_WAITING_FOREGROUND.get(gate) != 1:
                    await asyncio.sleep(0)
                assert not entered.is_set()
            await queued
        assert entered.is_set()
        assert gate not in llm_core._LOCAL_MODEL_LOCKS

    asyncio.run(run())
    asyncio.run(run())


async def test_round_close_settles_reader_before_local_slot_release(monkeypatch, gate):
    cleanup_started, allow_cleanup = asyncio.Event(), asyncio.Event()

    async def reader(_url, _model, _messages, **_kwargs):
        try:
            yield "first chunk"
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await allow_cleanup.wait()

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)

    async def close_after_first_chunk():
        async with owned_provider_round(url=LOCAL, model="model", messages=[]) as task:
            assert (await task.next_progress())["chunk"] == "first chunk"

    owner = asyncio.create_task(close_after_first_chunk())
    try:
        async with asyncio.timeout(5):
            await cleanup_started.wait()
            assert not owner.done()
            assert llm_core._LOCAL_MODEL_LOCKS[gate].locked()
            assert llm_core._LOCAL_MODEL_CURRENT[gate]["task"] is not owner
            allow_cleanup.set()
            await owner
        assert llm_core._LOCAL_MODEL_CURRENT == {}
        assert gate not in llm_core._LOCAL_MODEL_LOCKS
    finally:
        allow_cleanup.set()
        await asyncio.gather(owner, return_exceptions=True)


class ObservedLock(llm_core._CrossLoopLock):
    def __init__(self):
        super().__init__()
        self.released = asyncio.Event()

    def release(self):
        self.released.set()
        super().release()


async def test_repeated_parent_cancel_waits_for_nested_reader_and_preserves_bindings(
        monkeypatch, gate):
    lock = ObservedLock()
    llm_core._LOCAL_MODEL_LOCKS[gate] = lock
    journal = ActionJournal()
    invocation = ExecutionInvocation(journal=journal, authority=None)
    reader_started, cleanup_started, allow_cleanup = (asyncio.Event() for _ in range(3))
    cleanup_bindings = []

    async def reader(_url, _model, _messages, **_kwargs):
        try:
            reader_started.set()
            yield "first chunk"
            await asyncio.Event().wait()
        finally:
            cleanup_bindings.append((current_invocation(), current_journal()))
            cleanup_started.set()
            await allow_cleanup.wait()

    monkeypatch.setattr(llm_core, "_stream_llm_inner", reader)

    async def consume():
        with bind_invocation(invocation):
            async with owned_provider_round(url=LOCAL, model="model", messages=[]) as task:
                assert (await task.next_progress())["chunk"] == "first chunk"
                await asyncio.Event().wait()

    parent = asyncio.create_task(consume())
    try:
        async with asyncio.timeout(5):
            await reader_started.wait()
            parent.cancel()
            await cleanup_started.wait()
            parent.cancel()
            await asyncio.sleep(0)
            assert not parent.done()
            assert lock.locked()
            assert llm_core._LOCAL_MODEL_CURRENT[gate]["task"] is not parent
            allow_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await parent
        assert cleanup_bindings == [(invocation, journal)]
        assert lock.released.is_set()
        assert llm_core._LOCAL_MODEL_CURRENT == {}
        assert current_invocation() is current_journal() is None
    finally:
        allow_cleanup.set()
        if not parent.done():
            parent.cancel()
        await asyncio.gather(parent, return_exceptions=True)


async def test_loopback_process_observes_disconnect_before_local_slot_release(monkeypatch):
    server_code = r'''import asyncio
import json

async def main():
    disconnected = asyncio.Event()
    async def handle(reader, writer):
        try:
            headers = []
            while True:
                line = await reader.readline()
                if not line or line == b"\r\n":
                    break
                headers.append(line.lower())
            length = next((int(line.split(b":", 1)[1]) for line in headers
                           if line.startswith(b"content-length:")), 0)
            if length:
                await reader.readexactly(length)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                         b"Transfer-Encoding: chunked\r\nConnection: keep-alive\r\n\r\n")
            payload = b'data: {"choices":[{"delta":{"content":"loopback"}}]}\n\n'
            writer.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
            await writer.drain()
            await reader.read()
            print("DISCONNECTED", flush=True)
            disconnected.set()
        finally:
            writer.close()
            await writer.wait_closed()
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    print(server.sockets[0].getsockname()[1], flush=True)
    async with server:
        await disconnected.wait()
asyncio.run(main())
'''
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", server_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    client = httpx.AsyncClient(trust_env=False, timeout=None)
    owner = None
    try:
        async with asyncio.timeout(8):
            assert process.stdout is not None
            port_line = await asyncio.to_thread(process.stdout.readline)
            assert port_line.strip().isdigit(), "loopback server did not report its bound port"
            port = int(port_line)
            gate = llm_core._local_model_gate_key(f"http://127.0.0.1:{port}/v1")
            monkeypatch.setenv("ODYSSEUS_LOCAL_MODEL_GATE", "true")
            monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
            monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
            monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
            monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
            monkeypatch.setattr(llm_core, "_is_host_dead", lambda _host: False)
            monkeypatch.setattr(llm_core, "_clear_host_dead", lambda _host: None)
            monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)
            first_chunk = asyncio.Event()

            async def consume():
                async with owned_provider_round(
                        url=f"http://127.0.0.1:{port}/v1", model="loopback-model",
                        messages=[{"role": "user", "content": "fixture"}]) as task:
                    payload = await task.next_progress()
                    assert payload is not None and "loopback" in payload["chunk"]
                    first_chunk.set()
                    await asyncio.Event().wait()

            owner = asyncio.create_task(consume())
            await first_chunk.wait()
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
            assert process.stdout is not None
            disconnected_line = await asyncio.to_thread(process.stdout.readline)
            assert disconnected_line.strip() == "DISCONNECTED"
            assert gate not in llm_core._LOCAL_MODEL_LOCKS
            assert llm_core._LOCAL_MODEL_CURRENT == {}
    finally:
        if owner is not None and not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        await client.aclose()
        if process.poll() is None:
            process.terminate()
        try:
            await asyncio.to_thread(process.wait, 3)
        except subprocess.TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
