"""Lossless queue retention checks for stalled detached-run observers."""

import asyncio

import pytest

from src import agent_runs
from tests.helpers.agent_runs_harness import DONE, checkpoint, completed, event, managed_runs


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["done", "error", "stopped"])
async def test_stalled_clients_keep_one_notification_and_all_replay(monkeypatch, terminal):
    async with managed_runs(monkeypatch) as h:
        release, published = asyncio.Event(), asyncio.Event()
        first_event = asyncio.Event()

        async def source():
            await first_event.wait()
            yield event(0)
            await release.wait()
            for index in range(1, 1000):
                yield event(index)
            published.set()
            if terminal == "done":
                yield DONE
            elif terminal == "error":
                raise RuntimeError("scripted error")
            else:
                await asyncio.Event().wait()

        run = h.start(source())
        bodies = [agent_runs.subscribe("test", run) for _ in range(4)]
        try:
            first_reads = [h.task(anext(body)) for body in bodies]
            await checkpoint()
            assert len(run.subscribers) == 4 and run.buffer == []
            first_event.set()
            assert await asyncio.gather(*first_reads) == [event(0)] * 4
            release.set()
            await published.wait()
            if terminal == "stopped":
                assert agent_runs.stop("test", run.run_id)
            await completed(run.task)
            assert len(run.subscribers) == 4
            assert [q.qsize() for q in run.subscribers] == [1] * 4
            assert [q.maxsize for q in run.subscribers] == [1] * 4
            expected = run.buffer[1:]
            assert len(run.buffer) >= 1000
            for body in bodies:
                assert [item async for item in body] == expected
            assert not run.subscribers
            assert run.buffer[:1000] == [event(i) for i in range(1000)]
            assert run.status == terminal
        finally:
            first_event.set()
            release.set()
            for body in bodies:
                await body.aclose()


@pytest.mark.asyncio
async def test_large_event_retained_exactly_without_truncation(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        large = "data: " + "x" * (2 * 1024 * 1024) + "\n\n"

        async def source():
            yield large
            yield DONE

        run = h.start(source())
        await completed(run.task)
        assert await h.collect(run) == [large, DONE]
        assert run.buffer[0] is large
