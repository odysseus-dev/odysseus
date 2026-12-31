"""Bounded faults at manager, iterator and observer ownership boundaries."""

import asyncio

import pytest

from src import agent_runs
from tests.helpers.agent_runs_harness import DONE, checkpoint, completed, event, managed_runs


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["publish", "append"])
async def test_manager_failure_closes_generator_before_error_done(monkeypatch, fault):
    async with managed_runs(monkeypatch) as h:
        cleaned = asyncio.Event()
        original = agent_runs._publish

        async def source():
            try:
                yield event(0)
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        class FailingList(list):
            failed = False

            def append(self, item):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("private append fault")
                super().append(item)

        def publish(run, item):
            if item == event(0):
                raise RuntimeError("private publish fault")
            assert cleaned.is_set(), "terminal event preceded generator closure"
            original(run, item)

        if fault == "publish":
            monkeypatch.setattr(agent_runs, "_publish", publish)
        run = h.start(source())
        if fault == "append":
            run.buffer = FailingList()
        await completed(run.task)
        assert cleaned.is_set()
        assert run.status == "error"
        assert len(run.buffer) == 2 and run.buffer[-1] == DONE
        assert "private" not in "".join(run.buffer)
        assert await h.collect(run) == run.buffer


@pytest.mark.asyncio
async def test_cancelled_iterator_close_cannot_drop_predecessor_barrier(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        middle_closed = asyncio.Event()
        order = []

        async def first():
            try:
                entered.set()
                await asyncio.Event().wait()
                yield DONE
            finally:
                closing.set()
                await release.wait()
                order.append("saved")

        class CloseCancelled:
            def __aiter__(self):
                raise AssertionError("stopped iterator entered")

            async def aclose(self):
                middle_closed.set()
                raise asyncio.CancelledError

        async def last():
            order.append("last")
            yield DONE

        old = h.start(first())
        await entered.wait()
        middle = h.start(CloseCancelled())
        assert agent_runs.stop("test", middle.run_id)
        await closing.wait()
        await middle_closed.wait()
        successor = h.start(last())
        try:
            await checkpoint()
            assert order == []
        finally:
            release.set()
        await completed(successor.task)
        await completed(old.task)
        assert order == ["saved", "last"]
        assert middle.status == "stopped"


@pytest.mark.asyncio
async def test_notification_fault_recovers_complete_log_and_closes(monkeypatch):
    original_queue = asyncio.Queue
    attempted = []

    class FaultyQueue(original_queue):
        def put_nowait(self, item):
            attempted.append(item)
            if len(attempted) == 1:
                raise RuntimeError("notification failure")
            super().put_nowait(item)

    async with managed_runs(monkeypatch) as h:
        release = asyncio.Event()

        async def source():
            await release.wait()
            yield event(0)
            yield event(1)
            yield DONE

        monkeypatch.setattr(asyncio, "Queue", FaultyQueue)
        run = h.start(source())
        reader = h.task(h.collect(run))
        await checkpoint()
        assert len(run.subscribers) == 1
        release.set()
        assert await completed(reader) == [event(0), event(1), DONE]
        assert attempted and not run.subscribers


@pytest.mark.asyncio
async def test_consumer_exception_closes_body_without_stopping_run(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        release = asyncio.Event()

        async def source():
            yield event(0)
            await release.wait()
            yield event(1)
            yield DONE

        run = h.start(source())

        async def client():
            body = agent_runs.subscribe("test", run)
            try:
                async for _ in body:
                    raise ValueError("client parser failure")
            finally:
                await body.aclose()

        reader = h.task(client())
        with pytest.raises(ValueError, match="client parser failure"):
            await completed(reader)
        assert not run.subscribers and not run.task.done()
        release.set()
        await completed(run.task)
        assert await h.collect(run) == [event(0), event(1), DONE]


@pytest.mark.asyncio
@pytest.mark.parametrize("heartbeat", [False, True])
async def test_subscriber_join_during_error_cleanup_waits_for_terminal_tail(monkeypatch, heartbeat):
    async with managed_runs(monkeypatch) as h:
        closing, release = asyncio.Event(), asyncio.Event()
        order = []
        original = agent_runs._publish

        async def source():
            try:
                yield event(0)
            finally:
                closing.set()
                await release.wait()
                order.append("closed")

        def fail_once(run, item):
            if item == event(0):
                raise RuntimeError("publish fault")
            original(run, item)

        async def successor():
            order.append("successor")
            yield DONE

        monkeypatch.setattr(agent_runs, "_publish", fail_once)
        run = h.start(source())
        await closing.wait()
        original_wait = asyncio.wait_for
        timed_out = []

        async def controlled_timeout(awaitable, timeout):
            if heartbeat and timeout == 10.0 and not timed_out:
                timed_out.append(True)
                awaitable.close()
                raise asyncio.TimeoutError
            return await original_wait(awaitable, timeout)

        monkeypatch.setattr(asyncio, "wait_for", controlled_timeout)
        reader = h.task(h.collect(run))
        try:
            await checkpoint()
            assert not reader.done(), "late subscriber lost the pending terminal tail"
            assert agent_runs.stop("test", run.run_id)  # Must not interrupt error cleanup.
            last = h.start(successor())
            await checkpoint()
            assert order == []
        finally:
            release.set()
        await completed(last.task)
        events = await completed(reader)
        if heartbeat:
            assert events.pop(0) == ": heartbeat 1\n\n"
        assert len(events) == 2 and events[-1] == DONE
        assert events[0].startswith("event: error\n")
        assert order == ["closed", "successor"]


@pytest.mark.asyncio
async def test_replay_read_exception_releases_subscriber_and_allows_reconnect(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        async def source():
            yield event(0)
            yield DONE

        class FaultyReplay(list):
            failed = False

            def __getitem__(self, index):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("replay read fault")
                return super().__getitem__(index)

        run = h.start(source())
        await completed(run.task)
        run.buffer = FaultyReplay(run.buffer)
        with pytest.raises(RuntimeError, match="replay read fault"):
            await h.collect(run)
        assert not run.subscribers
        assert run.evict_task is not None
        assert run.status == "done"
        assert await h.collect(run) == [event(0), DONE]
