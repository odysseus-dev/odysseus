"""Served-turn cancellation accounting (F-3 regression).

A turn cancelled before its owner task first runs must still produce exactly
one terminal outcome, be counted as cancelled, and release its worker.
"""
import asyncio
import threading
import time

from src.agent_runtime.native_serving import CallerLoopPool, ServingLimits

WAIT = 5.0


async def reached(predicate, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


def park(pool, index=0):
    """Occupy a worker loop so a newly admitted turn's owner task is created late."""
    parked, release = threading.Event(), threading.Event()

    def gate():
        parked.set()
        release.wait(WAIT)

    pool._workers[index].loop.call_soon_threadsafe(gate)
    return parked, release


def single_pool():
    pool = CallerLoopPool(ServingLimits(1, 1, 4, 5, 5))
    pool.start()
    return pool


async def test_close_before_first_step_reports_one_cancelled_terminal():
    pool = single_pool()
    invoked = []

    async def factory():
        invoked.append(True)
        yield "data: unexpected\n\n"

    parked, release = park(pool)
    stream = pool.stream(factory)
    read = asyncio.create_task(anext(stream))
    try:
        await reached(parked.is_set)
        await reached(lambda: pool.active_count == 1)
        pool.close()
        release.set()
        first = await asyncio.wait_for(read, WAIT)
        assert '"status":503' in first and "cancelled" in first
        rest = [item async for item in stream]
        assert rest == []
        await reached(lambda: pool.alive_workers == 0)
        snap = pool.snapshot()
        assert not invoked
        assert (snap["cancelled"], snap["failed"], snap["completed"]) == (1, 0, 0)
        assert snap["active"] == 0
    finally:
        release.set()
        pool.close()
        await stream.aclose()


async def test_disconnect_before_first_step_is_cancelled_and_frees_the_worker():
    pool = single_pool()
    invoked = []

    async def factory():
        invoked.append(True)
        yield "data: unexpected\n\n"

    parked, release = park(pool)
    stream = pool.stream(factory)
    read = asyncio.create_task(anext(stream))
    try:
        await reached(parked.is_set)
        await reached(lambda: pool.active_count == 1)
        read.cancel()
        await asyncio.gather(read, return_exceptions=True)
        await stream.aclose()
        release.set()
        await reached(lambda: pool.active_count == 0)
        snap = pool.snapshot()
        assert not invoked
        assert (snap["cancelled"], snap["failed"]) == (1, 0)

        async def ok():
            yield "data: ok\n\n"

        assert [item async for item in pool.stream(ok)] == ["data: ok\n\n"]
        # The consumer ends when the channel finishes; the worker's release (which
        # updates the counters) is posted to this loop by the owner task's done callback.
        await reached(lambda: pool.active_count == 0)
        assert pool.snapshot()["completed"] == 1
    finally:
        release.set()
        pool.close()
        await reached(lambda: pool.alive_workers == 0)


async def test_cancellation_during_execution_has_one_terminal_and_releases_capacity():
    pool = single_pool()
    entered, finished = threading.Event(), threading.Event()

    async def factory():
        yield "data: started\n\n"
        entered.set()
        try:
            await asyncio.sleep(WAIT)
            yield "data: unexpected\n\n"
        finally:
            finished.set()

    try:
        stream = pool.stream(factory)
        assert await anext(stream) == "data: started\n\n"
        await reached(entered.is_set)
        pool.close()
        tail = [item async for item in stream]
        assert len(tail) == 1 and '"status":503' in tail[0]
        assert finished.is_set()
        await reached(lambda: pool.alive_workers == 0)
        snap = pool.snapshot()
        assert (snap["cancelled"], snap["failed"], snap["active"]) == (1, 0, 0)
    finally:
        pool.close()


async def test_completed_and_failed_turns_keep_their_own_outcomes():
    pool = CallerLoopPool(ServingLimits(1, 0, 4, 5, 5))
    pool.start()
    try:
        async def ok():
            yield "data: ok\n\n"

        async def broken():
            yield "data: partial\n\n"
            raise RuntimeError("boom")

        assert [item async for item in pool.stream(ok)] == ["data: ok\n\n"]
        await reached(lambda: pool.active_count == 0)
        failed = [item async for item in pool.stream(broken)]
        assert failed[0] == "data: partial\n\n" and '"status":502' in failed[1] and len(failed) == 2
        await reached(lambda: pool.active_count == 0)
        snap = pool.snapshot()
        assert (snap["completed"], snap["failed"], snap["cancelled"]) == (1, 1, 0)
    finally:
        pool.close()
        await reached(lambda: pool.alive_workers == 0)
