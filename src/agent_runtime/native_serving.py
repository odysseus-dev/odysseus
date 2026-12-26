"""Bounded caller-loop workers that serve held native turns off the ASGI loop.

Ownership
- The loop that constructs the pool (the ASGI loop) owns admission: idle
  workers, waiting admissions, active turns and counters change only there.
- Each worker thread runs one private event loop and at most one turn at a
  time. A turn's owner task is created on that loop with an empty context and
  never migrates, so tasks it creates (ToolTask children included) stay there.
- Events cross loops through a bounded channel guarded by a threading lock.
  Each side awaits only futures of its own loop and wakes the other side with
  ``call_soon_threadsafe``.
- Capacity is released by the owner task's done callback, never by the HTTP
  consumer leaving. Leaving only requests cancellation; a synchronous SQLite
  call keeps its worker until it actually returns.

The pool carries no authority. Turns resolve authorization on their worker
after admission, so waiting for capacity cannot age an authorization check.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from contextvars import Context
from dataclasses import dataclass
import json
import logging
import math
import threading
from typing import Literal

logger = logging.getLogger(__name__)

TurnFactory = Callable[[], AsyncIterator[str]]
LoopFinalizer = Callable[[], Awaitable[None]]
Outcome = Literal["COMPLETED", "FAILED", "CANCELLED"]

_END = object()
_WORKER_START_TIMEOUT = 5.0
_WORKER_JOIN_TIMEOUT = 2.0
_LOOP_FINALIZER_TIMEOUT = 1.0


@dataclass(frozen=True)
class ServingLimits:
    """Explicit bounds for workers, waiting admissions and buffered events."""

    max_workers: int
    max_waiting: int
    max_buffered_events: int
    admission_timeout: float
    delivery_timeout: float

    def __post_init__(self):
        if type(self.max_workers) is not int or self.max_workers <= 0:
            raise ValueError("Serving workers must be a positive integer")
        if type(self.max_waiting) is not int or self.max_waiting < 0:
            raise ValueError("Waiting admissions must be a nonnegative integer")
        if type(self.max_buffered_events) is not int or self.max_buffered_events <= 0:
            raise ValueError("Buffered events must be a positive integer")
        for value in (self.admission_timeout, self.delivery_timeout):
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 300:
                raise ValueError("Serving timeouts must be bounded positive seconds")

    @classmethod
    def for_arbitration(cls, limits) -> "ServingLimits":
        """One worker per grantable lease, one waiting admission per queue slot."""
        return cls(limits.max_active, limits.max_pending, 64, 10.0, 30.0)


class ServingOverloaded(RuntimeError):
    """No worker is free and the waiting admission bound is reached or timed out."""


class ServingUnavailable(RuntimeError):
    """The pool is closed or a worker loop cannot accept work."""


class ServingDeliveryStalled(RuntimeError):
    """The consumer stopped reading while the event buffer was full."""


class _ConsumerGone(Exception):
    pass


def _set_if_pending(waiter: asyncio.Future) -> None:
    if not waiter.done():
        waiter.set_result(None)


def _wake(loop: asyncio.AbstractEventLoop, waiter: asyncio.Future) -> None:
    try:
        loop.call_soon_threadsafe(_set_if_pending, waiter)
    except RuntimeError:
        pass  # A closed loop has no waiter left to wake.


def _cancel_pending(task: asyncio.Task) -> None:
    if not task.done() and not task.cancelling():
        task.cancel()


def error_event(message: str, status: int) -> str:
    payload = json.dumps({"error": message, "status": status, "fallback_eligible": False},
                         separators=(",", ":"))
    return f"event: error\ndata: {payload}\n\n"


class _EventChannel:
    """Bounded single-producer, single-consumer channel between two loops."""

    def __init__(self, capacity: int, consumer_loop: asyncio.AbstractEventLoop):
        self._lock = threading.Lock()
        self._items: deque[str] = deque()
        self._capacity = capacity
        self._consumer_loop = consumer_loop
        self._consumer_waiter: asyncio.Future | None = None
        self._producer_waiter: tuple[asyncio.AbstractEventLoop, asyncio.Future] | None = None
        self._closed = False
        self._outcome: Outcome | None = None
        self.peak = 0

    @property
    def outcome(self) -> Outcome | None:
        with self._lock:
            return self._outcome

    def _wake_consumer_locked(self):
        waiter, self._consumer_waiter = self._consumer_waiter, None
        if waiter is not None:
            _wake(self._consumer_loop, waiter)

    async def put(self, item: str, timeout: float) -> None:
        """Producer side. Waits while full; never buffers past capacity."""
        loop = asyncio.get_running_loop()
        while True:
            with self._lock:
                if self._closed:
                    raise _ConsumerGone
                if self._outcome is not None:
                    raise RuntimeError("Event channel already finished")
                if len(self._items) < self._capacity:
                    self._items.append(item)
                    self.peak = max(self.peak, len(self._items))
                    self._wake_consumer_locked()
                    return
                waiter = loop.create_future()
                self._producer_waiter = (loop, waiter)
            try:
                async with asyncio.timeout(timeout):
                    await waiter
            except TimeoutError:
                raise ServingDeliveryStalled("Served event consumer stalled") from None
            finally:
                with self._lock:
                    if self._producer_waiter is not None and self._producer_waiter[1] is waiter:
                        self._producer_waiter = None

    def finish(self, outcome: Outcome) -> None:
        """Record the single terminal outcome. Not subject to capacity."""
        with self._lock:
            if self._outcome is None:
                self._outcome = outcome
            self._wake_consumer_locked()

    async def get(self):
        """Consumer side. Returns the next item, or ``_END`` after the outcome."""
        while True:
            with self._lock:
                if self._items:
                    item = self._items.popleft()
                    producer, self._producer_waiter = self._producer_waiter, None
                    if producer is not None:
                        _wake(*producer)
                    return item
                if self._outcome is not None:
                    return _END
                waiter = self._consumer_loop.create_future()
                self._consumer_waiter = waiter
            try:
                await waiter
            finally:
                with self._lock:
                    if self._consumer_waiter is waiter:
                        self._consumer_waiter = None

    def close(self) -> None:
        """Consumer left. Drop buffered events and fail the producer's next put."""
        with self._lock:
            self._closed = True
            self._items.clear()
            producer, self._producer_waiter = self._producer_waiter, None
        if producer is not None:
            _wake(*producer)


class _Worker:
    def __init__(self, index: int, finalizers: tuple[LoopFinalizer, ...] = ()):
        self.loop: asyncio.AbstractEventLoop | None = None
        self._finalizers = finalizers
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"hv2-native-caller-{index}", daemon=True)

    def start(self) -> None:
        self.thread.start()
        if not self._ready.wait(_WORKER_START_TIMEOUT):
            raise ServingUnavailable("Caller loop worker did not start")

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self.loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                # A turn can leave child tasks behind (for example a provider
                # waiter). They still own loop resources and must finish their
                # cancellation cleanup before those resources are closed.
                loop.run_until_complete(self._settle_remaining_tasks())
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.run_until_complete(self._settle_remaining_tasks())
                # Cancellation of an awaiter does not stop its executor job.
                # Keep this worker alive, and hence the process-owned domain
                # lock held, until any such job has actually returned.
                loop.run_until_complete(loop.shutdown_default_executor())
                # Loop-owned resources (provider clients) close on their owner loop.
                for finalize in self._finalizers:
                    loop.run_until_complete(self._finalize(finalize))
                loop.run_until_complete(self._settle_remaining_tasks())
            finally:
                loop.close()

    @staticmethod
    async def _settle_remaining_tasks() -> None:
        current = asyncio.current_task()
        while pending := [task for task in asyncio.all_tasks() if task is not current and not task.done()]:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _finalize(self, finalize: LoopFinalizer) -> None:
        try:
            async with asyncio.timeout(_LOOP_FINALIZER_TIMEOUT):
                await finalize()
        except Exception as error:
            logger.warning("Caller loop finalizer failed (%s)", type(error).__name__)

    def stop(self) -> bool:
        """Stop an idle worker loop and join its thread."""
        if self.loop is not None:
            try:
                self.loop.call_soon_threadsafe(self.loop.stop)
            except RuntimeError:
                pass
        if self.thread.ident is not None:
            self.thread.join(_WORKER_JOIN_TIMEOUT)
        return not self.thread.is_alive()


class _Turn:
    """One admitted turn: its worker, its channel and its owner task."""

    def __init__(self, pool: "CallerLoopPool", worker: _Worker, factory: TurnFactory):
        self.pool = pool
        self.worker = worker
        self.factory = factory
        self.channel = _EventChannel(pool.limits.max_buffered_events, pool._loop)
        self._lock = threading.Lock()
        self._task: asyncio.Task | None = None
        self._cancel_requested = False

    def spawn(self) -> None:
        # An empty context keeps ASGI-loop state (request tasks, enrollments,
        # cancel scopes) out of the turn. Turns take explicit inputs only.
        self.worker.loop.call_soon_threadsafe(self._create, context=Context())

    def _create(self) -> None:
        task = asyncio.get_running_loop().create_task(self._own())
        with self._lock:
            self._task = task
            cancel = self._cancel_requested
        task.add_done_callback(self._finished)
        if cancel:
            task.cancel()

    async def _own(self) -> None:
        outcome: Outcome = "FAILED"
        try:
            async with aclosing(self.factory()) as stream:
                async for chunk in stream:
                    if type(chunk) is not str:
                        raise TypeError("Served turns stream SSE text")
                    await self.channel.put(chunk, self.pool.limits.delivery_timeout)
            outcome = "COMPLETED"
        except asyncio.CancelledError:
            outcome = "CANCELLED"
            raise
        except _ConsumerGone:
            outcome = "CANCELLED"
        except ServingDeliveryStalled:
            outcome = "CANCELLED"
            logger.warning("Served native turn cancelled: event consumer stalled")
        except Exception as error:
            logger.warning("Served native turn failed (%s)", type(error).__name__)
        finally:
            self.channel.finish(outcome)

    def _finished(self, task: asyncio.Task) -> None:
        # A task cancelled before its first step never runs _own's finally.
        # finish() keeps the first outcome, so turns that ran are unaffected.
        self.channel.finish("CANCELLED" if task.cancelled() else "FAILED")
        try:
            self.pool._loop.call_soon_threadsafe(self.pool._release, self)
        except RuntimeError:
            logger.warning("Served native turn finished after the serving loop closed")

    def cancel(self) -> None:
        with self._lock:
            self._cancel_requested = True
            task = self._task
        if task is not None:
            try:
                self.worker.loop.call_soon_threadsafe(_cancel_pending, task)
            except RuntimeError:
                pass

    @property
    def task(self) -> asyncio.Task | None:
        with self._lock:
            return self._task


class CallerLoopPool:
    """A fixed set of caller-loop workers with bounded admission and delivery."""

    def __init__(self, limits: ServingLimits, *, loop_finalizers: tuple[LoopFinalizer, ...] = ()):
        if type(limits) is not ServingLimits:
            raise ValueError("Caller loop pool requires explicit serving limits")
        self.limits = limits
        self._loop_finalizers = tuple(loop_finalizers)
        self._loop = asyncio.get_running_loop()
        self._workers: list[_Worker] = []
        self._idle: deque[_Worker] = deque()
        self._waiters: deque[asyncio.Future] = deque()
        self._active: dict[_Turn, _Worker] = {}
        self._started = False
        self._closed = False
        self._stats = {"admitted": 0, "rejected": 0, "admission_timeouts": 0, "completed": 0,
                       "failed": 0, "cancelled": 0, "peak_waiting": 0, "peak_buffered": 0,
                       "unjoined": 0}

    def _require_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Caller loop pool belongs to another event loop")

    def start(self) -> None:
        self._require_loop()
        if self._started or self._closed:
            raise RuntimeError("Caller loop pool is single use")
        self._started = True
        try:
            for index in range(self.limits.max_workers):
                worker = _Worker(index, self._loop_finalizers)
                self._workers.append(worker)
                worker.start()
                self._idle.append(worker)
        except BaseException:
            self.close()
            raise

    @property
    def active_count(self) -> int:
        self._require_loop()
        return len(self._active)

    @property
    def waiting_count(self) -> int:
        self._require_loop()
        return len(self._waiters)

    @property
    def alive_workers(self) -> int:
        return sum(worker.thread.is_alive() for worker in self._workers)

    def active_tasks(self) -> tuple[asyncio.Task, ...]:
        """Owner tasks of running turns, for ownership checks and evidence."""
        self._require_loop()
        return tuple(task for turn in self._active if (task := turn.task) is not None)

    def snapshot(self) -> dict:
        self._require_loop()
        return {**self._stats, "workers": len(self._workers), "alive_workers": self.alive_workers,
                "idle": len(self._idle), "active": len(self._active), "waiting": len(self._waiters),
                "closed": self._closed}

    async def _admit(self) -> _Worker:
        self._require_loop()
        if self._closed or not self._started:
            raise ServingUnavailable("Native serving is unavailable")
        if self._idle and not self._waiters:
            self._stats["admitted"] += 1
            return self._idle.popleft()
        if len(self._waiters) >= self.limits.max_waiting:
            self._stats["rejected"] += 1
            raise ServingOverloaded("Native serving capacity is full")
        waiter = self._loop.create_future()
        self._waiters.append(waiter)
        self._stats["peak_waiting"] = max(self._stats["peak_waiting"], len(self._waiters))
        try:
            async with asyncio.timeout(self.limits.admission_timeout):
                worker = await waiter
        except BaseException as error:
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                # Handed a worker this request can no longer use.
                self._hand_off(waiter.result())
            else:
                waiter.cancel()
            try:
                self._waiters.remove(waiter)
            except ValueError:
                pass
            if isinstance(error, TimeoutError):
                self._stats["admission_timeouts"] += 1
                raise ServingOverloaded("Native serving admission timed out") from None
            raise
        self._stats["admitted"] += 1
        return worker

    def _hand_off(self, worker: _Worker) -> None:
        if self._closed:
            self._retire(worker)
            return
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(worker)
                return
        self._idle.append(worker)

    def _retire(self, worker: _Worker) -> None:
        if not worker.stop():
            self._stats["unjoined"] += 1
            logger.warning("Caller loop worker %s did not stop", worker.thread.name)

    def _release(self, turn: _Turn) -> None:
        if self._active.pop(turn, None) is None:
            return
        outcome = turn.channel.outcome or "FAILED"
        self._stats[outcome.lower()] += 1
        self._stats["peak_buffered"] = max(self._stats["peak_buffered"], turn.channel.peak)
        self._hand_off(turn.worker)

    async def stream(self, factory: TurnFactory) -> AsyncIterator[str]:
        """Run ``factory()`` on a worker and yield its events on this loop.

        Ends with the turn's own events, or with exactly one error event when
        admission fails or the turn does not complete.
        """
        try:
            worker = await self._admit()
        except ServingOverloaded:
            yield error_event("Native execution capacity is full.", 503)
            return
        except ServingUnavailable:
            yield error_event("Native execution is unavailable.", 503)
            return
        turn = _Turn(self, worker, factory)
        self._active[turn] = worker
        try:
            turn.spawn()
        except RuntimeError:
            del self._active[turn]
            self._retire(worker)
            yield error_event("Native execution is unavailable.", 503)
            return
        try:
            while (item := await turn.channel.get()) is not _END:
                yield item
            outcome = turn.channel.outcome
            if outcome == "FAILED":
                yield error_event("The held native request could not complete.", 502)
            elif outcome == "CANCELLED":
                yield error_event("The held native request was cancelled.", 503)
        finally:
            if turn.channel.outcome is None:
                turn.cancel()
            turn.channel.close()

    def close(self) -> None:
        """Refuse new work, fail waiters, cancel running turns, stop idle workers."""
        self._require_loop()
        if self._closed:
            return
        self._closed = True
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_exception(ServingUnavailable("Native serving closed"))
        for turn in tuple(self._active):
            turn.cancel()
        while self._idle:
            self._retire(self._idle.popleft())
