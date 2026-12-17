"""Identity isolation and cancellation-request versus completion invariants."""

import asyncio

import pytest

from src import agent_runs
from tests.helpers.agent_runs_harness import DONE, completed, event, managed_runs


@pytest.mark.asyncio
async def test_finish_rejected_while_cancellation_save_is_pending(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def source():
            try:
                yield event(0)
                entered.set()
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()

        run = h.start(source())
        await entered.wait()
        assert agent_runs.request_finish("test", run.run_id)
        assert agent_runs.should_finish("test")
        assert agent_runs.stop("test", run.run_id)
        await closing.wait()
        try:
            assert not agent_runs.request_finish("test", run.run_id)
            assert not agent_runs.should_finish("test")
            assert agent_runs.get_finish_event("test") is None
            assert not run.task.done()  # Stop request is not proof of persistence.
        finally:
            release.set()
        await completed(run.task)
        assert run.status == "stopped"


@pytest.mark.asyncio
async def test_expected_run_cannot_replay_another_session(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        async def source():
            yield event(99)
            yield DONE

        first = h.start(source(), "owner-a")
        await completed(first.task)
        assert await h.collect(first, "owner-a") == [event(99), DONE]
        assert await h.collect(first, "owner-b") == []
        assert not agent_runs.stop("owner-b", first.run_id)
        assert not agent_runs.request_finish("owner-b", first.run_id)


@pytest.mark.asyncio
async def test_generator_suppressing_cancellation_cannot_publish_success(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        entered = asyncio.Event()

        async def source():
            yield event(0)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
            yield DONE

        run = h.start(source())
        await entered.wait()
        assert agent_runs.stop("test", run.run_id)
        await completed(run.task)
        assert run.status == "stopped"
        assert await h.collect(run) == [event(0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["empty", "done", "duplicate", "error", "done-error"])
async def test_terminal_source_matrix(monkeypatch, ending):
    async with managed_runs(monkeypatch) as h:
        async def source():
            yield event(0)
            if ending in ("done", "duplicate", "done-error"):
                yield DONE
            if ending == "duplicate":
                yield DONE
            if ending in ("error", "done-error"):
                raise ValueError("private error")

        run = h.start(source())
        await completed(run.task)
        events = await h.collect(run)
        assert events == run.buffer
        assert run.status == ("error" if "error" in ending else "done")
        assert events.count(DONE) == (0 if ending == "empty" else 1)
        assert not agent_runs.request_finish("test", run.run_id)
        assert not agent_runs.stop("test", run.run_id)


@pytest.mark.asyncio
async def test_stale_controls_and_registry_reuse_cannot_affect_new_run(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        release = asyncio.Event()

        async def old():
            yield event(0)
            yield DONE

        async def current():
            await release.wait()
            yield event(1)
            yield DONE

        first = h.start(old())
        await completed(first.task)
        last = h.start(current())
        assert not agent_runs.stop("test", first.run_id)
        assert not agent_runs.request_finish("test", first.run_id)
        assert not agent_runs.stop("test")
        assert not agent_runs.request_finish("test")
        assert agent_runs.get_active_run("test") is last
        assert agent_runs.request_finish("test", last.run_id)
        release.set()
        await completed(last.task)
        assert first.run_id != last.run_id
        assert await h.collect(first) == [event(0), DONE]
        assert await h.collect(last) == [event(1), DONE]
