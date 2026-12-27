"""Regression for P2: completed startup task with exception counted as unfinished cleanup.

A startup task that completed before stop_runtime was called (with an exception
from an earlier startup failure) must not cause stop_runtime to report unfinished
cleanup when all three shutdown owners complete successfully.

This defect caused _shutdown_application to skip browser, webhook and MCP closure
even when no actual runtime cleanup was pending.
"""
import asyncio

import pytest

from src import shutdown


class _Owner:
    """Minimal shutdown owner that reports completion."""
    def __init__(self, name):
        self._name = name
        self.called = False

    async def stop(self, timeout=10):
        self.called = True
        return 0

    async def shutdown(self, timeout=10):
        self.called = True
        return 0


@pytest.fixture(autouse=True)
def reset_flag():
    shutdown.reset()
    yield
    shutdown.reset()


async def test_failed_startup_task_does_not_block_transport_closure():
    """P2 regression: a startup task that raised during startup is not an
    unfinished shutdown owner.  stop_runtime must return 0 when all three
    real owners complete, even if a startup task already holds an exception.
    """
    async def failing_startup():
        raise RuntimeError("startup configuration failed")

    # Simulate a startup task that already completed with an exception.
    task = asyncio.create_task(failing_startup())
    await asyncio.sleep(0)          # let it run to completion
    assert task.done()
    assert task.exception() is not None

    scheduler = _Owner("scheduler")
    research = _Owner("research")

    # Pre-failed startup task must NOT cause stop_runtime to report unfinished.
    result = await shutdown.stop_runtime(
        scheduler=scheduler,
        research_handler=research,
        startup_tasks=[task],
        timeout=2,
    )
    assert result == 0, (
        "stop_runtime counted a pre-failed startup task as unfinished cleanup; "
        "this causes _shutdown_application to skip browser/webhook/MCP closure"
    )
    assert scheduler.called
    assert research.called


async def test_failed_shutdown_owner_is_reported_as_unfinished():
    """A shutdown owner that itself raises must still be counted as unfinished."""
    async def bad_owner():
        raise RuntimeError("shutdown owner failed")

    class _BadScheduler:
        async def stop(self, timeout=10):
            raise RuntimeError("scheduler stop failed")

    class _GoodResearch:
        async def shutdown(self, timeout=10):
            return 0

    result = await shutdown.stop_runtime(
        scheduler=_BadScheduler(),
        research_handler=_GoodResearch(),
        startup_tasks=[],
        timeout=2,
    )
    assert result > 0, (
        "A failed shutdown owner should be reported as unfinished"
    )


async def test_pending_shutdown_owner_is_reported_as_unfinished():
    """A shutdown owner that does not finish within the timeout is unfinished."""
    class _StuckScheduler:
        async def stop(self, timeout=10):
            await asyncio.sleep(100)  # never finishes within timeout
            return 0

    class _GoodResearch:
        async def shutdown(self, timeout=10):
            return 0

    result = await shutdown.stop_runtime(
        scheduler=_StuckScheduler(),
        research_handler=_GoodResearch(),
        startup_tasks=[],
        timeout=0.05,
    )
    assert result > 0, (
        "A pending shutdown owner should be reported as unfinished"
    )


async def test_failed_startup_task_with_failed_owner_counts_only_owner():
    """When both a startup task fails and a shutdown owner fails, only the
    owner contributes to the unfinished count (startup failure is a startup
    accounting matter, not shutdown accounting).
    """
    async def failing_startup():
        raise RuntimeError("startup failed")

    task = asyncio.create_task(failing_startup())
    await asyncio.sleep(0)
    assert task.done() and task.exception() is not None

    class _BadScheduler:
        async def stop(self, timeout=10):
            raise RuntimeError("scheduler stop failed")

    class _GoodResearch:
        async def shutdown(self, timeout=10):
            return 0

    result = await shutdown.stop_runtime(
        scheduler=_BadScheduler(),
        research_handler=_GoodResearch(),
        startup_tasks=[task],
        timeout=2,
    )
    # Exactly the one failed owner, not two (startup + owner).
    assert result == 1, (
        f"Expected exactly 1 unfinished (failed owner only), got {result}"
    )


async def test_normally_completed_startup_task_does_not_block():
    """A startup task that completed successfully is ignored by stop_runtime."""
    async def successful_startup():
        return "done"

    task = asyncio.create_task(successful_startup())
    await asyncio.sleep(0)
    assert task.done() and not task.cancelled()
    # result() should not raise
    task.result()

    scheduler = _Owner("scheduler")
    research = _Owner("research")

    result = await shutdown.stop_runtime(
        scheduler=scheduler,
        research_handler=research,
        startup_tasks=[task],
        timeout=2,
    )
    assert result == 0
