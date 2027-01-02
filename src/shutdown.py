"""Process-wide shutdown signalling for graceful restarts.

Server-Sent-Events / streaming responses never complete on their own, so
uvicorn's graceful shutdown would wait for an open browser stream up to the
full ``timeout_graceful_shutdown`` window before exiting. A SIGTERM/SIGINT
handler marks shutdown and starts coordinated cancellation before uvicorn
waits for requests. Existing execution owners retain cleanup responsibility;
request-owned streams receive cancellation even while their provider blocks.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import logging
import signal
import threading
from types import FrameType

from uvicorn.server import HANDLED_SIGNALS

logger = logging.getLogger(__name__)

_SHUTTING_DOWN = threading.Event()


def is_shutting_down() -> bool:
    """True once a shutdown (SIGTERM/SIGINT) has been requested."""
    return _SHUTTING_DOWN.is_set()


def request_shutdown() -> None:
    """Mark the process as shutting down (idempotent)."""
    if not _SHUTTING_DOWN.is_set():
        _SHUTTING_DOWN.set()
        logger.info("shutdown requested; streaming responses will end promptly")


def reset() -> None:
    """Clear the flag (for tests)."""
    _SHUTTING_DOWN.clear()


@contextmanager
def on_stop_signal(begin: Callable[[], object]) -> Iterator[None]:
    """Call ``begin`` on the loop as soon as the server is told to stop.

    uvicorn waits for open streams before it ends the lifespan, so the lifespan
    itself is too late. Its own handlers still run, and are put back on exit.
    """
    loop = asyncio.get_running_loop()
    previous = {}

    def handle(signum: int, frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(begin)
        previous[signum](signum, frame)

    if threading.current_thread() is threading.main_thread():
        for sig in HANDLED_SIGNALS:
            if callable(handler := signal.getsignal(sig)):
                previous[sig] = handler
                signal.signal(sig, handle)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


async def cancel_when_requested(owner: asyncio.Task) -> None:
    """Notify a request-owned stream even while its provider awaits a chunk.

    The response owns this notifier and cancels/awaits it on exit. It does not
    register another run or take ownership of provider/tool execution.
    """
    while not is_shutting_down():
        await asyncio.sleep(0.05)
    if not owner.done() and not owner.cancelling():
        owner.cancel()


async def stop_runtime(*, scheduler, research_handler, startup_tasks=(),
                       drain_native=None, timeout: float = 10) -> int:
    """Stop application producers and existing execution owners together.

    The signal path starts this before uvicorn waits for streaming requests.
    Lifespan shutdown awaits the same task before closing shared transports.
    A deadline limits the application wait, without a second cancellation of
    tool cleanup or partial persistence. Pending work is reported, not success.
    Intentionally restart-surviving detached jobs are owned by their supervisor.

    Startup tasks are cancelled and awaited but are not counted as shutdown
    owners. A startup task that completed with an exception before shutdown was
    requested is a startup failure, not an unfinished cleanup operation.
    Native admission, when configured, is closed by the application before
    this task starts. Its drain result contributes to the unfinished count.
    """
    from src import agent_runs
    request_shutdown()
    # Cancel any still-running startup tasks; do not count their earlier
    # failures or successful completions as shutdown accounting.
    all_tasks: set[asyncio.Task] = set(startup_tasks)
    for task in all_tasks:
        if not task.done() and not task.cancelling():
            task.cancel()
    # Shutdown owners are tracked separately so only their outcomes determine
    # whether shared transports may close.
    owner_tasks: set[asyncio.Task] = {
        asyncio.create_task(agent_runs.stop_all_and_wait(timeout)),
        asyncio.create_task(scheduler.stop(timeout=timeout)),
        asyncio.create_task(research_handler.shutdown(timeout=timeout)),
    }
    native_task = None
    if drain_native is not None:
        native_task = asyncio.create_task(drain_native(timeout))
        owner_tasks.add(native_task)
    all_tasks.update(owner_tasks)
    done, pending = await asyncio.wait(all_tasks, timeout=max(0, timeout))
    # Count only owner tasks that are still pending or failed; pending startup
    # tasks after the deadline are uncooperative cancellations (reported but
    # not counted as shutdown-owner failures).
    unfinished = len(pending & owner_tasks)
    if pending - owner_tasks:
        logger.warning(
            'Startup task cancellation did not complete within the shutdown deadline'
        )
    for task in done & owner_tasks:
        if task.cancelled():
            if task is native_task:
                unfinished += 1
            continue
        error = task.exception()
        if error is not None:
            logger.warning('Runtime shutdown owner failed: %s', error)
            unfinished += 1
        elif isinstance(task.result(), int):
            unfinished += task.result()
    if unfinished:
        logger.warning('Runtime shutdown left %s cleanup operation(s) unfinished', unfinished)
    return unfinished


async def close_resource(awaitable, *, timeout: float = 5) -> bool:
    """Bound a supporting transport's close, including a stalled cancellation."""
    task = asyncio.create_task(awaitable)
    done, _ = await asyncio.wait({task}, timeout=max(0, timeout))
    if not done:
        task.cancel()
        # Retrieve a later exception without extending the shutdown deadline.
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        logger.warning('Resource close exceeded its shutdown deadline')
        return False
    task.result()
    return True
