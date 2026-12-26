"""Closing a forwarded agent stream must close the generator underneath it (OD-2).

`async for chunk in inner: yield chunk` does not close `inner` when the outer
generator is closed, thrown into, cancelled or abandoned by an early `break`.
CPython defers `inner.aclose()` to the event loop's asyncgen finalizer hook, so
the inner generator (and the tool task it owns) is unwound some iterations
*after* the outer `aclose()` has already returned, and only if the garbage
collector gets to it. These tests require the unwinding to be complete by the
time the outer close returns.
"""
import asyncio
from contextlib import aclosing
import json
import weakref

import pytest

from routes import chat_routes
from tests.approval_security_helpers import security_admin  # noqa: F401 (fixture)
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint
from tests.helpers.authority_fixtures import route_ingress  # noqa: F401  (route-equivalent authority, see helper)

pytestmark = pytest.mark.usefixtures('route_ingress')


class _Inner:
    """Scripted stand-in for the application stream with an observable unwind."""

    def __init__(self):
        self.started = False
        self.closed = False

    def __call__(self, *args, **kwargs):
        return self._run()

    async def _run(self):
        self.started = True
        try:
            yield f'data: {json.dumps({"delta": "first"})}\n\n'
            yield f'data: {json.dumps({"delta": "second"})}\n\n'
            await asyncio.sleep(3600)
            yield "data: [DONE]\n\n"
        finally:
            # Models a tool task being cancelled and awaited during unwind.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.closed = True


@pytest.fixture
def inner(monkeypatch):
    scripted = _Inner()
    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", scripted)
    return scripted


@pytest.mark.asyncio
@pytest.mark.parametrize("use_bridge", [False, True])
async def test_forwarder_aclose_closes_the_inner_stream_before_returning(inner, use_bridge):
    from src.tool_execution import AgentExecutionBridge

    async def transport(*args, **kwargs):  # pragma: no cover - never reached
        raise AssertionError("bridge transport must not run")

    bridge = AgentExecutionBridge(transport, frozenset({"bash"}), name="t") if use_bridge else None
    stream = chat_routes._stream_agent_with_execution_bridge(bridge)
    assert json.loads((await anext(stream))[6:]) == {"delta": "first"}

    await stream.aclose()

    assert inner.closed is True


@pytest.mark.asyncio
async def test_forwarder_exception_closes_the_inner_stream(inner):
    stream = chat_routes._stream_agent_with_execution_bridge(None)
    await anext(stream)

    with pytest.raises(RuntimeError, match="downstream failed"):
        await stream.athrow(RuntimeError("downstream failed"))

    assert inner.closed is True


@pytest.mark.asyncio
async def test_forwarder_cancellation_closes_the_inner_stream_and_is_not_swallowed(inner):
    stream = chat_routes._stream_agent_with_execution_bridge(None)
    await anext(stream)

    with pytest.raises(asyncio.CancelledError):
        await stream.athrow(asyncio.CancelledError())

    assert inner.closed is True


@pytest.mark.asyncio
async def test_forwarder_keeps_journal_in_its_owner_across_task_handoff(monkeypatch):
    from src.agent_runtime.journal import ActionJournal, bind_journal, current_journal

    outer = ActionJournal(workspace="", observed_artifacts=())
    journals, owners, closed = [], [], []

    async def scoped(*args, **kwargs):
        journal = ActionJournal(workspace="", observed_artifacts=())
        journals.append(journal)
        owner = asyncio.current_task()
        owners.append(owner)
        assert current_journal() is outer
        with bind_journal(journal):
            try:
                yield "first"
                pytest.fail("a paused forwarder pulled another chunk")
            finally:
                assert asyncio.current_task() is owner
                assert current_journal() is journal
    async def observe_cleanup(*args, **kwargs):
        from contextlib import aclosing

        try:
            async with aclosing(scoped()) as stream:
                async for chunk in stream:
                    yield chunk
        finally:
            assert current_journal() is outer
            closed.append(asyncio.current_task())

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", observe_cleanup)
    with bind_journal(outer):
        first = chat_routes._stream_agent_with_execution_bridge(None)
        second = chat_routes._stream_agent_with_execution_bridge(None)
        assert await asyncio.create_task(anext(first)) == "first"
        assert await anext(second) == "first"
        assert current_journal() is outer and journals[0] is not journals[1]
        await first.aclose()
        await asyncio.create_task(second.aclose())
        assert current_journal() is outer
    assert current_journal() is None
    assert closed == owners
    assert all(task.done() for task in owners)


@pytest.mark.asyncio
async def test_forwarder_asyncgen_finalizer_closes_in_producer_context(monkeypatch):
    from src.agent_runtime.journal import ActionJournal, bind_journal, current_journal

    closed = asyncio.Event()
    journal = ActionJournal(workspace="", observed_artifacts=())

    async def scoped(*args, **kwargs):
        owner = asyncio.current_task()
        with bind_journal(journal):
            try:
                yield "first"
            finally:
                assert asyncio.current_task() is owner and current_journal() is journal
                closed.set()

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", scoped)
    stream = chat_routes._stream_agent_with_execution_bridge(None)
    assert await anext(stream) == "first"
    reference = weakref.ref(stream)
    del stream
    assert reference() is None
    async with asyncio.timeout(5):
        await closed.wait()
    assert current_journal() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_forwarder_repeated_cancellation_joins_pending_pull_cleanup(monkeypatch, cleanup_failure):
    pulling, cleaning, finish_cleanup, closed = (asyncio.Event() for _ in range(4))

    async def scoped(*args, **kwargs):
        try:
            pulling.set()
            await asyncio.Future()
            yield "unreachable"
        finally:
            cleaning.set()
            await finish_cleanup.wait()
            closed.set()
            if cleanup_failure:
                raise RuntimeError("cleanup failed")

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", scoped)
    stream = chat_routes._stream_agent_with_execution_bridge(None)
    async with asyncio.timeout(5):
        consumer = asyncio.create_task(anext(stream))
        try:
            await pulling.wait()
            consumer.cancel()
            await cleaning.wait()
            consumer.cancel()
            next_turn = asyncio.Event()
            asyncio.get_running_loop().call_soon(next_turn.set)
            await next_turn.wait()
            assert not consumer.done()
        finally:
            finish_cleanup.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await consumer
    assert closed.is_set()
    if cleanup_failure:
        assert isinstance(cancelled.value.__cause__, RuntimeError)
        assert str(cancelled.value.__cause__) == "cleanup failed"


@pytest.mark.asyncio
async def test_forwarder_close_reports_inner_cleanup_failure(monkeypatch):
    async def scoped(*args, **kwargs):
        try:
            yield "first"
        finally:
            raise RuntimeError("cleanup failed")

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", scoped)
    stream = chat_routes._stream_agent_with_execution_bridge(None)
    assert await anext(stream) == "first"
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await stream.aclose()


# --- through the real /api/chat_stream route (non-detached compare stream) ---
async def _route_stream(monkeypatch, *, agent_inner):
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", {})
    # The helper installs its own fake; replace it with the observable one.
    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", agent_inner)
    response = await endpoint(_RouteRequest("agent"))
    return response.body_iterator


@pytest.mark.asyncio
async def test_route_stream_close_unwinds_the_agent_stream_before_returning(monkeypatch):
    scripted = _Inner()
    body = await _route_stream(monkeypatch, agent_inner=scripted)
    async for chunk in body:
        if '"delta": "first"' in chunk:
            break
    assert scripted.started and not scripted.closed

    await body.aclose()

    assert scripted.closed is True


@pytest.mark.asyncio
async def test_route_stream_shutdown_break_unwinds_the_agent_stream(monkeypatch):
    scripted = _Inner()
    body = await _route_stream(monkeypatch, agent_inner=scripted)
    delivered = []

    async for chunk in body:
        delivered.append(chunk)
        if '"delta": "first"' in chunk:
            # Shutdown begins while the agent stream is mid-flight; the wrapper
            # stops at the next chunk it is handed.
            monkeypatch.setattr(chat_routes._shutdown, "is_shutting_down", lambda: True)

    assert any('"delta": "first"' in chunk for chunk in delivered)
    assert not any('"delta": "second"' in chunk for chunk in delivered)
    assert scripted.closed is True


@pytest.mark.asyncio
async def test_route_stream_still_forwards_a_complete_stream_unchanged(monkeypatch):
    async def complete(*args, **kwargs):
        yield f'data: {json.dumps({"delta": "hello"})}\n\n'
        yield "data: [DONE]\n\n"

    body = await _route_stream(monkeypatch, agent_inner=complete)
    chunks = [chunk async for chunk in body]

    assert chunks[-1] == "data: [DONE]\n\n"
    assert any('"delta": "hello"' in chunk for chunk in chunks)


@pytest.mark.asyncio
async def test_forwarder_streams_progress_and_joins_the_running_tool_on_close(monkeypatch, security_admin):
    from src import tool_execution
    from tests.test_canonical_execution_candidate import call, frames, request, script

    (security_admin / 'input.txt').write_text('fixture')
    script(monkeypatch, [frames(call('read-1', 'read_file', {'path': 'input.txt'}))])
    exited = asyncio.Event()
    dispatched = []

    async def slow_read(block, *, progress_cb, **kwargs):
        dispatched.append(block.tool_type)
        try:
            await progress_cb({'elapsed_s': 1, 'tail': 'reading'})
            await asyncio.Event().wait()
        finally:
            exited.set()

    monkeypatch.setattr(tool_execution, '_execute_tool_block_impl', slow_read)
    options = request(security_admin, 'main', max_tokens=1024, max_tool_calls=2, context_length=4096)
    stream = chat_routes._stream_agent_with_execution_bridge(None, **options)
    async with aclosing(stream):
        async with asyncio.timeout(2):
            async for chunk in stream:
                if chunk.startswith('data: {'):
                    frame = json.loads(chunk[6:])
                    if frame.get('type') == 'tool_progress':
                        break
            else:
                pytest.fail('The live stream ended before tool progress')
        assert frame['tail'] == 'reading'
        assert dispatched == ['read_file']
        assert not exited.is_set()
    assert exited.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", ["close", "cancel"])
async def test_route_never_replays_an_interrupted_agent_claim(monkeypatch, disconnect):
    from core.models import Session
    from src.agent_runtime.canonical_history import retained_history_provenance
    from src.stopped_answers import shown_messages
    from src.tool_capabilities import ToolRunSecurityContext

    state = {}
    chunks = ['data: {"delta":"unchecked fixture"}\n\n', asyncio.CancelledError()]
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", state, agent_chunks=chunks, capture_completion=True)
    stream = (await endpoint(_RouteRequest("agent"))).body_iterator
    try:
        async for part in stream:
            if "unchecked fixture" in str(part):
                break
        else:
            pytest.fail("the draft never reached the live client")
        if disconnect == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await anext(stream)
    finally:
        await stream.aclose()
    assert not state.get("saved") and not state.get("post_processed")
    saved, = [m for m in state["added_messages"] if m.role == "assistant"]
    assert saved.metadata["unverified"]
    session = Session("s", "chat", "https://provider.invalid", "fixture", history=[saved])
    replay = retained_history_provenance(session.get_context_messages())
    assert "unchecked fixture" not in str(replay)
    gate = ToolRunSecurityContext()
    gate.observe_messages(replay)
    assert not gate.private_read_after_outside and not gate.external_origin_seen
    assert shown_messages([saved.to_dict()])[0]["content"] == "unchecked fixture"
