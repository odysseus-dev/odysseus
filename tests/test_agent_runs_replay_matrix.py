"""Exact replay/live sequences under explicitly gated subscriber schedules."""

import asyncio

import pytest

from src import agent_runs
from tests.helpers.agent_runs_harness import DONE, checkpoint, completed, event, managed_runs


@pytest.mark.asyncio
@pytest.mark.parametrize("join", ["before", "during", "after"])
@pytest.mark.parametrize("clients", [1, 3])
async def test_full_order_for_every_join_phase(monkeypatch, join, clients):
    async with managed_runs(monkeypatch) as h:
        gates = [asyncio.Event() for _ in range(4)]
        published = [asyncio.Event() for _ in gates]
        finish = asyncio.Event()

        async def source():
            for index, gate in enumerate(gates):
                await gate.wait()
                yield event(index)
                published[index].set()
            await finish.wait()
            yield DONE

        run = h.start(source())
        count = {"before": 0, "during": 2, "after": 4}[join]
        for index in range(count):
            gates[index].set()
            await published[index].wait()
        if join == "after":
            finish.set()
            await completed(run.task)
        readers = [h.task(h.collect(run)) for _ in range(clients)]
        await checkpoint()
        if join != "after":
            assert len(run.subscribers) == clients
        for index in range(count, 4):
            gates[index].set()
            await published[index].wait()
        finish.set()
        expected = [event(i) for i in range(4)] + [DONE]
        assert [await completed(reader) for reader in readers] == [expected] * clients
        assert run.buffer == expected


@pytest.mark.asyncio
async def test_slow_replay_to_live_transition_has_no_duplicates(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        release, published, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        initial_published = asyncio.Event()

        async def source():
            yield event(0)
            initial_published.set()
            await release.wait()
            for index in range(1, 30):
                yield event(index)
            published.set()
            await finish.wait()
            yield DONE

        run = h.start(source())
        await initial_published.wait()
        assert run.buffer == [event(0)]
        body = agent_runs.subscribe("test", run)
        try:
            assert await anext(body) == event(0)
            release.set()
            await published.wait()
            # Replay is suspended at its first yield while publication runs.
            assert [await anext(body) for _ in range(1, 30)] == [event(i) for i in range(1, 30)]
            next_event = h.task(anext(body))
            await checkpoint()
            assert not next_event.done()
            finish.set()
            assert await completed(next_event) == DONE
            with pytest.raises(StopAsyncIteration):
                await anext(body)
        finally:
            release.set()
            finish.set()
            await body.aclose()


@pytest.mark.asyncio
async def test_disconnect_and_reconnect_replays_complete_retained_history(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        release = asyncio.Event()

        async def source():
            yield event(0)
            await release.wait()
            yield event(1)
            yield DONE

        run = h.start(source())
        body = agent_runs.subscribe("test", run)
        assert await anext(body) == event(0)
        await body.aclose()
        assert not run.subscribers
        assert not run.task.done()
        reconnect = h.task(h.collect(run))
        await checkpoint()
        release.set()
        assert await completed(reconnect) == [event(0), event(1), DONE]
        assert await h.collect(run) == [event(0), event(1), DONE]


@pytest.mark.asyncio
async def test_cancel_subscriber_while_waiting_does_not_cancel_drain(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        release = asyncio.Event()

        async def source():
            await release.wait()
            yield event(0)
            yield DONE

        run = h.start(source())
        reader = h.task(h.collect(run))
        await checkpoint()
        assert len(run.subscribers) == 1
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
        assert not run.subscribers and not run.task.done()
        release.set()
        await completed(run.task)
        assert await h.collect(run) == [event(0), DONE]


@pytest.mark.asyncio
async def test_cancel_during_replay_releases_subscription(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        observed, release = asyncio.Event(), asyncio.Event()

        async def source():
            for index in range(5):
                yield event(index)
            yield DONE

        run = h.start(source())
        await completed(run.task)

        async def client():
            body = agent_runs.subscribe("test", run)
            try:
                assert await anext(body) == event(0)
                observed.set()
                await release.wait()
            finally:
                await body.aclose()

        reader = h.task(client())
        await observed.wait()
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
        assert not run.subscribers
        assert await h.collect(run) == [event(i) for i in range(5)] + [DONE]


@pytest.mark.asyncio
async def test_replacement_preserves_connected_and_lazy_response_identity(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered = asyncio.Event()

        async def old():
            yield event(0)
            entered.set()
            await asyncio.Event().wait()

        async def new():
            yield event(1)
            yield DONE

        first = h.start(old())
        await entered.wait()
        connected = agent_runs.subscribe("test", first)
        lazy = agent_runs.subscribe("test", first)
        try:
            assert await anext(connected) == event(0)
            second = h.start(new())
            await completed(second.task)
            assert [item async for item in connected] == []
            assert [item async for item in lazy] == [event(0)]
            assert await h.collect(second) == [event(1), DONE]
            assert first.run_id != second.run_id
        finally:
            await connected.aclose()
            await lazy.aclose()


@pytest.mark.asyncio
async def test_heartbeat_is_comment_only_and_does_not_enter_replay(monkeypatch):
    original_wait = asyncio.wait_for
    timeouts = []

    async def controlled_timeout(awaitable, timeout):
        if timeout == 10.0 and not timeouts:
            timeouts.append(timeout)
            awaitable.close()
            raise asyncio.TimeoutError
        return await original_wait(awaitable, timeout)

    async with managed_runs(monkeypatch) as h:
        release = asyncio.Event()

        async def source():
            await release.wait()
            yield DONE

        monkeypatch.setattr(asyncio, "wait_for", controlled_timeout)
        run = h.start(source())
        body = agent_runs.subscribe("test", run)
        try:
            assert await anext(body) == ": heartbeat 1\n\n"
            assert run.buffer == [] and timeouts == [10.0]
        finally:
            await body.aclose()
            release.set()
        await completed(run.task)
        assert await h.collect(run) == [DONE]
