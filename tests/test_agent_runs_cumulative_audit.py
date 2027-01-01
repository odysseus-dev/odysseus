"""Additional cancellation and ownership checks against the cumulative OD-3 fix."""

import asyncio

import pytest

from src import agent_runs
from tests.helpers.agent_runs_harness import DONE, completed, event, managed_runs


@pytest.mark.asyncio
async def test_replacement_during_stop_cleanup_does_not_cancel_save(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        order = []

        async def old():
            try:
                yield event(0)
                entered.set()
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                order.append("saved")

        async def new():
            order.append("new")
            yield DONE

        first = h.start(old())
        await entered.wait()
        assert agent_runs.stop("test", first.run_id)
        await closing.wait()
        replacement = h.start(new())
        assert first.status == "stopped"
        assert not first.task.done()
        release.set()
        await completed(replacement.task)
        assert order == ["saved", "new"]
        assert first.buffer == [event(0)]
        assert replacement.buffer == [DONE]


@pytest.mark.asyncio
async def test_stop_cleanup_failure_is_error_and_never_publishes_success(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered = asyncio.Event()

        async def stream():
            try:
                yield event(0)
                entered.set()
                await asyncio.Event().wait()
            finally:
                raise RuntimeError("private cleanup failure")

        run = h.start(stream())
        await entered.wait()
        assert agent_runs.stop("test", run.run_id)
        await completed(run.task)
        assert run.status == "error"
        assert run.buffer[0] == event(0)
        assert run.buffer[-1] == DONE
        assert run.buffer.count(DONE) == 1
        assert "private cleanup failure" not in "".join(run.buffer)


@pytest.mark.asyncio
async def test_unstarted_stop_closes_generator_even_with_replacement(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered = []

        async def old():
            entered.append(True)
            yield event(0)

        async def new():
            yield event(1)
            yield DONE

        source = old()
        first = h.start(source)
        assert agent_runs.stop("test", first.run_id)
        second = h.start(new())
        await completed(second.task)
        assert first.status == "stopped" and source.ag_frame is None
        assert not entered
        assert await h.collect(first) == []
        assert await h.collect(second) == [event(1), DONE]
        assert agent_runs.get_run_id("test") == second.run_id


@pytest.mark.asyncio
async def test_nested_wrapper_save_and_cleanup_precede_successor(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        order = []

        async def inner():
            try:
                yield event(0)
                entered.set()
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                order.append("inner-save")

        async def wrapper():
            try:
                async for item in inner():
                    yield item
            finally:
                order.append("wrapper-cleanup")

        async def successor():
            order.append("successor")
            yield DONE

        first = h.start(wrapper())
        await entered.wait()
        agent_runs.stop("test", first.run_id)
        await closing.wait()
        agent_runs.stop("test", first.run_id)
        second = h.start(successor())
        release.set()
        await completed(second.task)
        assert order == ["inner-save", "wrapper-cleanup", "successor"]
