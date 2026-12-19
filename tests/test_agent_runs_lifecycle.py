"""Deterministic detached-run lifecycle races, without a model or live database."""

import asyncio
import json

import pytest

from src import agent_runs


DONE = "data: [DONE]\n\n"
DELTA = 'data: {"delta":"partial"}\n\n'


@pytest.fixture
async def start_run(monkeypatch):
    monkeypatch.setattr(agent_runs, "_RUNS", {})
    owned = []

    def start(stream, session="lifecycle"):
        run = agent_runs.start(session, stream)
        owned.append((run, stream))
        return run

    yield start

    # Own every replaced run too; never leave cleanup to loop shutdown.
    tasks = []
    for run, _ in owned:
        for task in (run.task, run.evict_task):
            if task is not None:
                if not task.done():
                    task.cancel()
                tasks.append(task)
    await asyncio.gather(*tasks, return_exceptions=True)
    for run, stream in owned:
        if not getattr(run, "drain_started", False):
            await stream.aclose()


async def collect(run, session="lifecycle"):
    return [event async for event in agent_runs.subscribe(session, run)]


async def settle(task):
    # asyncio.wait doesn't inject an extra cancellation if a regression hangs.
    done, _ = await asyncio.wait({task}, timeout=1)
    assert task in done, "owned task did not settle"
    return await task


@pytest.mark.asyncio
async def test_immediate_stop_terminalizes_without_entering_generator(start_run):
    entered = []

    async def stream():
        entered.append(True)
        yield DONE

    run = start_run(stream())
    # There is deliberately no await between start and stop.
    assert agent_runs.stop("lifecycle", run.run_id)
    await asyncio.gather(run.task, return_exceptions=True)

    assert entered == []
    assert run.status == "stopped"
    assert agent_runs.get_active_run("lifecycle") is None
    assert not agent_runs.is_active("lifecycle")
    assert not agent_runs.request_finish("lifecycle", run.run_id)
    assert run.buffer == []  # Cancellation has always closed by EOF, not DONE.
    assert run.evict_task is not None
    assert await asyncio.wait_for(collect(run), 1) == []


@pytest.mark.asyncio
async def test_stop_before_first_yield_wakes_all_early_subscribers(start_run):
    async def stream():
        yield DONE

    run = start_run(stream())
    queues = [asyncio.Queue(), asyncio.Queue()]
    run.subscribers.update(queues)
    subscriptions = [asyncio.create_task(collect(run)) for _ in range(3)]
    try:
        assert agent_runs.stop("lifecycle", run.run_id)
        await asyncio.gather(run.task, return_exceptions=True)
        assert [q.qsize() for q in queues] == [1, 1]
        assert [q.get_nowait() for q in queues] == [(None, None)] * 2
        assert await asyncio.wait_for(asyncio.gather(*subscriptions), 1) == [[], [], []]
        assert run.subscribers == set(queues)
    finally:
        for task in subscriptions:
            task.cancel()
        await asyncio.gather(*subscriptions, return_exceptions=True)
        run.subscribers.clear()


@pytest.mark.asyncio
async def test_live_subscribers_get_identical_order_after_cleanup(start_run):
    release = asyncio.Event()
    cleaned = asyncio.Event()

    async def stream():
        yield DELTA
        await release.wait()
        yield DONE
        await asyncio.sleep(0)
        cleaned.set()

    run = start_run(stream())
    bodies = [agent_runs.subscribe("lifecycle", run) for _ in range(3)]
    try:
        assert await asyncio.gather(*(anext(body) for body in bodies)) == [DELTA] * 3
        assert len(run.subscribers) == 3
        release.set()

        async def tail(body):
            result = []
            async for event in body:
                assert cleaned.is_set()
                result.append(event)
            return result

        assert await asyncio.wait_for(asyncio.gather(*(tail(body) for body in bodies)), 1) == [[DONE]] * 3
        await settle(run.task)
        assert run.status == "done"
        assert run.buffer == [DELTA, DONE]
        assert not run.subscribers
        assert run.evict_task is not None
    finally:
        release.set()
        for body in bodies:
            await body.aclose()


@pytest.mark.asyncio
async def test_repeated_stop_does_not_interrupt_partial_save(start_run):
    entered = asyncio.Event()
    closing = asyncio.Event()
    release_save = asyncio.Event()
    saves = []

    async def stream():
        try:
            yield DELTA
            entered.set()
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release_save.wait()
            saves.append("partial")

    run = start_run(stream())
    await entered.wait()
    q = asyncio.Queue()
    run.subscribers.add(q)
    try:
        assert agent_runs.stop("lifecycle", run.run_id)
        await closing.wait()
        # Duplicate Stop must not cancel the cancellation handler's save.
        agent_runs.stop("lifecycle", run.run_id)
        await asyncio.sleep(0)
        assert not run.task.done()
        assert q.empty()  # EOF follows persistence for an explicit Stop.
    finally:
        release_save.set()
    await settle(run.task)
    assert saves == ["partial"]
    assert q.qsize() == 1
    assert q.get_nowait() == (None, None)
    assert run.buffer == [DELTA]
    assert run.status == "stopped"
    assert not agent_runs.stop("lifecycle", run.run_id)
    run.subscribers.clear()


@pytest.mark.asyncio
async def test_stop_after_done_yield_waits_for_cleanup_without_publishing_done(start_run):
    closing = asyncio.Event()
    cleaned = []

    async def stream():
        try:
            yield DELTA
            yield DONE
            closing.set()
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)

    run = start_run(stream())
    await closing.wait()
    assert run.buffer == [DELTA]
    assert agent_runs.stop("lifecycle", run.run_id)
    await settle(run.task)
    assert cleaned == [True]
    assert await asyncio.wait_for(collect(run), 1) == [DELTA]
    assert run.status == "stopped"


@pytest.mark.asyncio
async def test_prestart_stop_closes_owned_iterator_once_and_retires_buffer(start_run, monkeypatch):
    monkeypatch.setattr(agent_runs, "_EVICT_GRACE_S", 0)

    class OwnedStream:
        def __init__(self):
            self.entered = 0
            self.closed = 0

        def __aiter__(self):
            self.entered += 1
            return self

        async def __anext__(self):
            raise AssertionError("stopped iterator must never be consumed")

        async def aclose(self):
            self.closed += 1

    stream = OwnedStream()
    run = start_run(stream)
    q = asyncio.Queue()
    run.subscribers.add(q)
    assert agent_runs.stop("lifecycle", run.run_id)
    assert agent_runs.stop("lifecycle", run.run_id)
    await asyncio.gather(run.task, return_exceptions=True)
    assert stream.entered == 0
    assert stream.closed == 1
    agent_runs._wake_run_subscribers(run)
    assert q.qsize() == 1
    assert q.get_nowait() == (None, None)
    run.subscribers.clear()
    agent_runs._schedule_evict("lifecycle", run)
    assert run.evict_task is not None
    await settle(run.evict_task)
    assert agent_runs.get_status("lifecycle") is None
    assert not agent_runs.stop("lifecycle", run.run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("middle_started", [False, True])
async def test_replacement_chain_retains_save_barrier(start_run, middle_started):
    entered = asyncio.Event()
    closing = asyncio.Event()
    release_save = asyncio.Event()
    order = []

    async def first_stream():
        try:
            entered.set()
            await asyncio.Event().wait()
            yield DONE
        finally:
            closing.set()
            await release_save.wait()
            order.append("first-saved")

    async def middle_stream():
        order.append("middle-started")
        yield DONE

    async def last_stream():
        order.append("last-started")
        yield DONE

    first = start_run(first_stream())
    await entered.wait()
    middle = start_run(middle_stream())
    if middle_started:
        await closing.wait()
    # For False, both replacements occur in the same event-loop turn.
    last = start_run(last_stream())
    try:
        await closing.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        assert order == []
        assert first.status == middle.status == "stopped"
        assert agent_runs.get_active_run("lifecycle") is last
        assert await asyncio.wait_for(collect(middle), 1) == []
    finally:
        release_save.set()
    await asyncio.gather(first.task, middle.task, last.task, return_exceptions=True)
    assert order == ["first-saved", "last-started"]
    assert last.status == "done"
    assert not first.subscribers and not middle.subscribers


@pytest.mark.asyncio
async def test_repeated_stop_on_replaced_barrier_cannot_release_successor(start_run):
    entered = asyncio.Event()
    closing = asyncio.Event()
    release_save = asyncio.Event()
    order = []

    async def first_stream():
        try:
            entered.set()
            await asyncio.Event().wait()
            yield DONE
        finally:
            closing.set()
            await release_save.wait()
            order.append("saved")

    async def waiting_stream():
        order.append("unexpected-middle")
        yield DONE

    async def last_stream():
        order.append("last")
        yield DONE

    first = start_run(first_stream())
    await entered.wait()
    middle = start_run(waiting_stream())
    await closing.wait()
    assert agent_runs.stop("lifecycle", middle.run_id)
    await asyncio.sleep(0)  # middle enters its cancellation barrier
    agent_runs.stop("lifecycle", middle.run_id)
    last = start_run(last_stream())
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert order == []
    finally:
        release_save.set()
    await asyncio.gather(first.task, middle.task, last.task, return_exceptions=True)
    assert order == ["saved", "last"]


@pytest.mark.asyncio
async def test_eviction_cannot_drop_pending_persistence_barrier(start_run, monkeypatch):
    monkeypatch.setattr(agent_runs, "_EVICT_GRACE_S", 0)
    entered = asyncio.Event()
    closing = asyncio.Event()
    release_save = asyncio.Event()
    order = []

    async def first_stream():
        try:
            entered.set()
            await asyncio.Event().wait()
            yield DONE
        finally:
            closing.set()
            await release_save.wait()
            order.append("saved")

    async def middle_stream():
        raise AssertionError("cancelled middle must not start")
        yield DONE

    async def last_stream():
        order.append("last")
        yield DONE

    first = start_run(first_stream())
    await entered.wait()
    middle = start_run(middle_stream())
    await closing.wait()
    assert agent_runs.stop("lifecycle", middle.run_id)
    await asyncio.sleep(0)
    try:
        assert await asyncio.wait_for(collect(middle), 1) == []
        await settle(middle.evict_task)
        assert agent_runs._RUNS.get("lifecycle") is middle
        assert not middle.task.done()
        last = start_run(last_stream())
        for _ in range(5):
            await asyncio.sleep(0)
        assert order == []
    finally:
        release_save.set()
    await asyncio.gather(first.task, middle.task, last.task, return_exceptions=True)
    assert order == ["saved", "last"]
    await settle(last.evict_task)
    assert agent_runs.get_status("lifecycle") is None


@pytest.mark.asyncio
async def test_error_terminal_events_follow_cleanup_and_are_published_once(start_run):
    cleaned = []

    async def stream():
        try:
            yield DELTA
            yield DONE
            raise RuntimeError("private failure")
        finally:
            cleaned.append(True)

    run = start_run(stream())
    events = await asyncio.wait_for(collect(run), 1)
    await settle(run.task)
    assert cleaned == [True]
    assert run.status == "error"
    assert events[0] == DELTA and events[-1] == DONE
    assert events.count(DONE) == 1
    assert len(events) == 3
    assert json.loads(events[1].split("data: ", 1)[1]) == {
        "error": "Agent run failed before completion.", "status": 500,
    }
    assert not run.subscribers
    assert run.evict_task is not None


@pytest.mark.asyncio
async def test_eviction_waits_for_last_subscriber_and_checks_run_identity(start_run, monkeypatch):
    monkeypatch.setattr(agent_runs, "_EVICT_GRACE_S", 0)

    async def stream():
        yield DELTA
        yield DONE

    first = start_run(stream())
    body = agent_runs.subscribe("lifecycle", first)
    assert await anext(body) == DELTA
    await settle(first.task)
    stale_timer = first.evict_task
    await settle(stale_timer)
    assert agent_runs._RUNS["lifecycle"] is first
    await body.aclose()
    assert first.evict_task is not stale_timer
    await settle(first.evict_task)
    assert agent_runs.get_status("lifecycle") is None

    first = start_run(stream())
    await settle(first.task)
    # Retain a stale bound subscriber across replacement and disconnect it.
    body = agent_runs.subscribe("lifecycle", first)
    assert await anext(body) == DELTA
    release = asyncio.Event()

    async def last_stream():
        await release.wait()
        yield DONE

    last = start_run(last_stream())
    try:
        await body.aclose()
        for _ in range(3):
            await asyncio.sleep(0)
        assert agent_runs._RUNS.get("lifecycle") is last
        assert last.evict_task is None
    finally:
        release.set()
    await settle(last.task)
    await settle(last.evict_task)
    assert agent_runs.get_status("lifecycle") is None
