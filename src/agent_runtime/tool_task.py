"""Single owner of one tool call's task, progress queue and shutdown.

The agent loop runs each dispatched tool in its own asyncio task so it can
stream `tool_progress` events while the tool works. Before this module that
sequence (create queue, create task, drain queue, await result, cancel and
await on early exit) was written out twice inside `stream_agent_loop`, once for
ordinary calls and once for the exact-approved replay.

`ToolTask` owns exactly that lifecycle and nothing else. It does not decide
whether a tool may run, does not build events, and does not touch approval,
authority or journal state: the caller supplies the coroutine function that
performs the dispatch, and the dispatch itself is unchanged.

Contract
- Entering creates the task with `asyncio.create_task`, from the frame that
  entered, so the task copies that frame's contextvars (request authority,
  journal, turn contract, bridge). Bind context before entering. Anything the
  task sets stays in its own copy and is never visible to the caller.
- The progress callback handed to the dispatch coroutine queues payloads in
  arrival order. The queue is per instance; there is no module state.
- A `None` payload is the end-of-progress sentinel, posted exactly once when
  the dispatch coroutine finishes for any reason (return, raise, cancel).
  Payloads must therefore be mappings, never `None`.
- `next_progress()` returns the next payload, or `None` once the task is done.
- `result()` returns the dispatch result or raises its exception unchanged.
- Leaving the `async with` block, normally or by exception, cancels the task if
  it is still running and waits for it to unwind before the block exits. That
  includes `GeneratorExit` thrown into an enclosing async generator by
  `aclose()`, which is why callers must use `async with` rather than hold the
  task directly.
- `__aexit__` never suppresses the exception that is leaving the block. If the
  consumer is cancelled again while the task is unwinding, the wait continues
  until the task has finished and the cancellation is then re-raised.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Generic, Optional, TypeVar

T = TypeVar("T")

ProgressCallback = Callable[[Mapping[str, Any]], Awaitable[None]]
ToolDispatch = Callable[[ProgressCallback], Awaitable[T]]


class ToolTask(Generic[T]):
    """Run `dispatch(progress_cb)` as an owned task. Use as `async with`."""

    __slots__ = ("_dispatch", "_queue", "_task", "_drained", "_on_start", "_start_event",
                 "_registered_task")

    def __init__(
        self,
        dispatch: ToolDispatch,
        *,
        on_start: Optional[Callable[[asyncio.Task], None]] = None,
    ) -> None:
        self._dispatch = dispatch
        self._queue: Optional[asyncio.Queue] = None
        self._task: Optional[asyncio.Task] = None
        self._drained = False
        self._on_start = on_start
        self._start_event: Optional[asyncio.Event] = None
        self._registered_task: Optional[asyncio.Task] = None

    @property
    def registered_task(self) -> Optional[asyncio.Task]:
        """The exact child accepted by the start callback, including on cancelled entry."""
        return self._registered_task

    async def __aenter__(self) -> "ToolTask[T]":
        if self._task is not None:
            raise RuntimeError("ToolTask is single use")
        self._queue = asyncio.Queue()
        if self._on_start is not None:
            self._start_event = asyncio.Event()
        coroutine = self._run()
        try:
            self._task = asyncio.create_task(coroutine)
        except BaseException:
            coroutine.close()
            raise
        self._task.add_done_callback(self._progress_finished)
        if self._on_start is not None:
            try:
                from .runtime_hooks import _gated_dispatch_start

                with _gated_dispatch_start(self._task, self._start_event):
                    self._on_start(self._task)
                self._registered_task = self._task
                # Deliver pending owner cancellation with the child still gated,
                # including cancellation requested by the registration callback.
                await asyncio.sleep(0)
            except BaseException:
                try:
                    await self._cancel_and_join()
                except asyncio.CancelledError:
                    # Entry already failed. Keep that error after child cleanup.
                    pass
                raise
            self._start_event.set()
        return self

    async def _push(self, payload: Mapping[str, Any]) -> None:
        await self._queue.put(payload)

    async def _run(self) -> T:
        if self._start_event is not None:
            await self._start_event.wait()
        return await self._dispatch(self._push)

    def _progress_finished(self, _task: asyncio.Task) -> None:
        # Also runs if the child was cancelled before entering its coroutine.
        self._queue.put_nowait(None)

    async def next_progress(self) -> Optional[Mapping[str, Any]]:
        """Next progress payload, or None once the dispatch has finished."""
        if self._drained:
            return None
        payload = await self._queue.get()
        if payload is None:
            self._drained = True
        return payload

    async def result(self) -> T:
        # Only __aexit__ cancels the owned task, so cancellation of this wait
        # cannot replace the owner's cancellation with a child exception.
        task = self._task
        if not task.done():
            await asyncio.wait({task})
        return task.result()

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        try:
            await self._cancel_and_join()
        except asyncio.CancelledError:
            if exc is None:
                raise

    async def _cancel_and_join(self, *, cancel: bool = True) -> None:
        task = self._task
        if task is None:
            return
        if cancel and not task.done():
            task.cancel()
        interrupted = None
        while not task.done():
            try:
                # asyncio.wait, unlike awaiting the task, does not forward a
                # cancellation of this frame into the task. A second
                # cancellation must not cut a tool's cleanup (for example
                # reaping a process tree) short, so keep waiting for the unwind.
                await asyncio.wait({task})
            except asyncio.CancelledError as error:
                if interrupted is None:
                    interrupted = error
        if not task.cancelled():
            task.exception()  # the outcome of a cancelled tool is not reported
        if interrupted is not None:
            raise interrupted
