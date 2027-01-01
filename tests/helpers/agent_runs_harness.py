"""Bounded task ownership and explicit scheduling for detached-run tests."""

import asyncio
from contextlib import asynccontextmanager

from src import agent_runs


DONE = "data: [DONE]\n\n"


def event(index):
    return f'data: {{"index":{index}}}\n\n'


async def checkpoint():
    """Pass a known scheduler marker without a wall-clock sleep."""
    loop = asyncio.get_running_loop()
    reached = loop.create_future()
    loop.call_soon(reached.set_result, None)
    await reached


async def completed(task):
    done, _ = await asyncio.wait({task}, timeout=2)
    assert task in done, "owned task exceeded the two-second bound"
    return task.result()


class Harness:
    def __init__(self):
        self.runs = []
        self.tasks = []

    def start(self, stream, session="test"):
        run = agent_runs.start(session, stream)
        self.runs.append((run, stream))
        return run

    def task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def collect(self, run, session="test"):
        return [item async for item in agent_runs.subscribe(session, run)]


@asynccontextmanager
async def managed_runs(monkeypatch):
    monkeypatch.setattr(agent_runs, "_RUNS", {})
    harness = Harness()
    try:
        async with asyncio.timeout(5):
            yield harness
    finally:
        owned = harness.tasks + [run.task for run, _ in harness.runs]
        for task in owned:
            if not task.done():
                task.cancel()
        # wait() reports pending cleanup without waiting for cancellation
        # acknowledgement. Noncooperative faults require a subprocess deadline.
        if owned:
            _, pending = await asyncio.wait(set(owned), timeout=2)
            assert not pending, "owned cleanup ignored cancellation"
            await asyncio.gather(*owned, return_exceptions=True)
        timers = [run.evict_task for run, _ in harness.runs if run.evict_task]
        for task in timers:
            task.cancel()
        if timers:
            _, pending = await asyncio.wait(set(timers), timeout=2)
            assert not pending, "eviction task failed to stop"
            await asyncio.gather(*timers, return_exceptions=True)
        closes = [asyncio.create_task(stream.aclose()) for _, stream in harness.runs
                  if getattr(stream, "ag_frame", None) is not None]
        if closes:
            _, pending = await asyncio.wait(set(closes), timeout=2)
            for task in pending:
                task.cancel()
            assert not pending, "iterator close exceeded cleanup bound"
            await asyncio.gather(*closes, return_exceptions=True)
        assert all(not run.subscribers for run, _ in harness.runs)
        agent_runs._RUNS.clear()
