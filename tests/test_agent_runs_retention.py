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


@pytest.mark.asyncio
async def test_replay_budget_stops_run_with_replayable_diagnostic(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        closed = asyncio.Event()
        monkeypatch.setattr(agent_runs, "_replay_budget_bytes", lambda: 1024)

        async def source():
            try:
                for index in range(1000):
                    yield event(index)
            finally:
                closed.set()

        run = h.start(source())
        await completed(run.task)

        assert run.status == "error"
        assert closed.is_set()
        assert run.buffer[-2] == agent_runs._REPLAY_DIAGNOSTIC
        assert run.buffer[-1] == DONE
        retained = run.buffer[:-2]
        assert 0 < len(retained) < 1000
        assert retained == [event(index) for index in range(len(retained))]
        assert run.buffer_bytes == sum(agent_runs._event_bytes(item) for item in run.buffer)
        assert run.buffer_bytes <= 1024
        assert await h.collect(run) == run.buffer


@pytest.mark.asyncio
async def test_oversize_first_event_keeps_only_the_diagnostic(monkeypatch):
    async with managed_runs(monkeypatch) as h:
        closed = asyncio.Event()
        monkeypatch.setattr(agent_runs, "_replay_budget_bytes", lambda: 1024)

        async def source():
            try:
                yield "data: " + "x" * 2048 + "\n\n"
            finally:
                closed.set()

        run = h.start(source())
        await completed(run.task)

        assert closed.is_set()
        assert run.status == "error"
        assert run.buffer == [agent_runs._REPLAY_DIAGNOSTIC, DONE]
        assert await h.collect(run) == [agent_runs._REPLAY_DIAGNOSTIC, DONE]


@pytest.mark.parametrize(("value", "expected"), [
    ("missing", 4 * 1024 * 1024),
    (0, 4 * 1024 * 1024),
    (-1, 4 * 1024 * 1024),
    (True, 4 * 1024 * 1024),
    ("not-bytes", 4 * 1024 * 1024),
    (1.5, 4 * 1024 * 1024),
    (1, 1024),
    ("8192", 8192),
    (10 ** 12, 1024 * 1024 * 1024),
])
def test_replay_budget_setting_is_bounded(monkeypatch, value, expected):
    from src import settings

    def setting(key, default=None):
        return default if value == "missing" else value

    monkeypatch.setattr(settings, "get_setting", setting)
    assert agent_runs._replay_budget_bytes() == expected
