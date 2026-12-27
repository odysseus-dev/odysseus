"""Loop-owned resource arbitration and a bounded cross-loop admission bridge."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from concurrent.futures import Future
from contextvars import Context
from dataclasses import dataclass, field
from itertools import count
from threading import Lock
from typing import Literal


ResourceClaims = tuple[tuple[str, Literal["read", "write"]], ...]


def _canonical_key(value):
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()


@dataclass(frozen=True)
class LeaseOwner:
    attempt_id: str
    generation: int
    action_id: str

    def __post_init__(self):
        if (not _canonical_key(self.attempt_id) or not _canonical_key(self.action_id)
                or type(self.generation) is not int or self.generation <= 0):
            raise ValueError("Invalid resource lease owner")

    @property
    def attempt_key(self) -> tuple[str, int]:
        return self.attempt_id, self.generation


@dataclass(frozen=True)
class ArbitrationLimits:
    """Explicit fixture limits for one arbiter and each attempt generation."""

    max_active: int
    max_pending: int
    max_active_per_attempt: int
    max_pending_per_attempt: int

    def __post_init__(self):
        active = (self.max_active, self.max_active_per_attempt)
        pending = (self.max_pending, self.max_pending_per_attempt)
        if any(type(value) is not int or value <= 0 for value in active):
            raise ValueError("Active resource limits must be positive integers")
        if any(type(value) is not int or value < 0 for value in pending):
            raise ValueError("Pending resource limits must be nonnegative integers")


class ResourceArbitrationOverloaded(RuntimeError):
    """The request would need to wait and its queue has no available slot."""


class ResourceArbitrationUnavailable(RuntimeError):
    """The bridge cannot deliver an admission or settlement acknowledgment."""


@dataclass(frozen=True, eq=False)
class ResourceLease:
    owner: LeaseOwner
    descriptor_id: str
    claims: ResourceClaims
    arrival: int
    task: asyncio.Task


@dataclass(frozen=True)
class CleanupReceipt:
    """Host evidence from joining the exact task that owned this lease."""

    lease: ResourceLease
    owner: LeaseOwner
    task: asyncio.Task
    disposition: Literal["CLEAN", "FAILED", "UNKNOWN"]


@dataclass(frozen=True)
class _Waiter:
    lease: ResourceLease
    ready: asyncio.Future


def _conflicts(left: ResourceClaims, right: ResourceClaims) -> bool:
    return any(
        left_key == right_key and (left_mode == "write" or right_mode == "write")
        for left_key, left_mode in left for right_key, right_mode in right
    )


def _validate_claims(claims):
    if type(claims) is not tuple or not claims:
        raise ValueError("Invalid resource descriptor")
    keys = set()
    for claim in claims:
        if type(claim) is not tuple or len(claim) != 2:
            raise ValueError("Invalid resource claim")
        key, mode = claim
        if (not _canonical_key(key) or key in keys or type(mode) is not str
                or mode not in ("read", "write")):
            raise ValueError("Invalid or ambiguous resource claim")
        keys.add(key)


class FixedResourceArbiter:
    """Order fixture leases until exact joined cleanup is reported by the host.

    The arbiter has no durable or execution authority. Omitting limits retains
    the original unbounded fixture interface.
    """

    def __init__(self, descriptors: Mapping[str, ResourceClaims], *, limits: ArbitrationLimits | None = None):
        if not isinstance(descriptors, Mapping):
            raise ValueError("Expected a fixed resource descriptor table")
        if limits is not None and type(limits) is not ArbitrationLimits:
            raise ValueError("Expected explicit resource arbitration limits")
        self._limits = limits
        self._descriptors = {}
        for descriptor_id, claims in descriptors.items():
            if not _canonical_key(descriptor_id):
                raise ValueError("Invalid resource descriptor")
            _validate_claims(claims)
            self._descriptors[descriptor_id] = claims
        self._loop = asyncio.get_running_loop()
        self._arrivals = count(1)
        self._pending: dict[LeaseOwner, _Waiter] = {}
        self._active: dict[LeaseOwner, ResourceLease] = {}

    def _require_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Resource arbiter belongs to another event loop")

    @staticmethod
    def _at_capacity(demand, owner, maximum, per_attempt):
        return len(demand) >= maximum or sum(
            member.attempt_key == owner.attempt_key for member in demand
        ) >= per_attempt

    def _can_grant(self, lease, older_blocked):
        limits = self._limits
        if limits is not None and self._at_capacity(
            self._active, lease.owner, limits.max_active, limits.max_active_per_attempt
        ):
            return False
        return not (
            any(_conflicts(lease.claims, active.claims) for active in self._active.values())
            or any(_conflicts(lease.claims, older) for older in older_blocked)
        )

    def _grant_eligible(self):
        older_blocked = []
        for owner, waiter in tuple(self._pending.items()):
            if waiter.ready.cancelled():
                del self._pending[owner]
                continue
            if not self._can_grant(waiter.lease, older_blocked):
                older_blocked.append(waiter.lease.claims)
                continue
            del self._pending[owner]
            self._active[owner] = waiter.lease
            waiter.ready.set_result(None)

    async def acquire(self, descriptor_id: str, owner: LeaseOwner) -> ResourceLease:
        """Hand a lease only to the task that queued its exact action identity."""
        self._require_loop()
        if not _canonical_key(descriptor_id) or descriptor_id not in self._descriptors:
            raise ValueError("Unknown resource descriptor")
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Resource lease requires an owning task")
        if task.cancelling():
            raise asyncio.CancelledError
        waiter = self._enqueue(descriptor_id, self._descriptors[descriptor_id], owner, task)
        try:
            await waiter.ready
        except asyncio.CancelledError:
            self._withdraw(waiter)
            raise
        return waiter.lease

    def _enqueue(self, descriptor_id, claims, owner, task):
        self._require_loop()
        if type(owner) is not LeaseOwner or owner in self._pending or owner in self._active:
            raise ValueError("Resource lease owner already in use or invalid")
        if any(active.task is task for active in self._active.values()):
            raise ValueError("Resource task already owns a lease")
        # Account for cancellation before its queued task resumes. Give older
        # demand the first chance at any resources now available.
        self._grant_eligible()
        lease = ResourceLease(owner, descriptor_id, claims, next(self._arrivals), task)
        waiter = _Waiter(lease, self._loop.create_future())
        if self._can_grant(lease, (older.lease.claims for older in self._pending.values())):
            self._active[owner] = lease
            waiter.ready.set_result(None)
            return waiter
        limits = self._limits
        if limits is not None and self._at_capacity(
            self._pending, owner, limits.max_pending, limits.max_pending_per_attempt
        ):
            raise ResourceArbitrationOverloaded("Resource arbitration queue is full")
        self._pending[owner] = waiter
        return waiter

    def _withdraw(self, waiter):
        """Withdraw a request that never handed its grant to the consumer."""
        self._require_loop()
        owner = waiter.lease.owner
        if self._pending.get(owner) is waiter:
            del self._pending[owner]
        if self._active.get(owner) is waiter.lease:
            del self._active[owner]
        waiter.ready.cancel()
        self._grant_eligible()

    @property
    def pending_count(self) -> int:
        """Queued demand. A reserved handoff already counts as an active lease."""
        self._require_loop()
        return len(self._pending)

    @property
    def unresolved_leases(self) -> tuple[ResourceLease, ...]:
        """Current grants without confirmed joined cleanup, including running tasks."""
        self._require_loop()
        return tuple(self._active.values())

    def settle(self, lease: ResourceLease, cleanup: CleanupReceipt | None) -> bool:
        """Release on terminal joined cleanup only. Effect settlement is independent."""
        self._require_loop()
        if type(lease) is not ResourceLease or self._active.get(lease.owner) is not lease:
            raise ValueError("Exact active resource lease required")
        if cleanup is None:
            return False
        if (type(cleanup) is not CleanupReceipt or cleanup.lease is not lease
                or cleanup.owner != lease.owner or cleanup.task is not lease.task
                or type(cleanup.disposition) is not str
                or cleanup.disposition not in ("CLEAN", "FAILED", "UNKNOWN")):
            raise ValueError("Cleanup receipt does not match the resource lease")
        if cleanup.disposition == "UNKNOWN":
            return False
        if not lease.task.done():
            raise ValueError("Resource owner task has not reached terminal cleanup")
        del self._active[lease.owner]
        self._grant_eligible()
        return True


@dataclass(eq=False)
class _CrossLoopRequest:
    task: asyncio.Task
    reply: Future = field(default_factory=Future, init=False)
    abandoned: bool = False  # Protected by the bridge lock.
    waiter: _Waiter | None = field(default=None, init=False)  # Arbiter loop only.


class CrossLoopResourceArbiter:
    """Bridge one bounded arbiter without running tool code on its loop.

    The lock orders submission, acceptance and closure. The arbiter loop owns
    all queue and lease transitions. The submitting task accepts a grant only
    when acquire returns to its coroutine.
    """

    _CHECK_INTERVAL = 0.02

    def __init__(self, *, limits: ArbitrationLimits):
        if type(limits) is not ArbitrationLimits:
            raise ValueError("Cross-loop arbitration requires explicit bounds")
        self._loop = asyncio.get_running_loop()
        self._arbiter = FixedResourceArbiter({}, limits=limits)
        self._submission_limit = limits.max_active + limits.max_pending
        self._lock = Lock()
        self._closed = False
        self._requests: set[_CrossLoopRequest] = set()
        self._accepted: set[ResourceLease] = set()
        self._settling: set[ResourceLease] = set()
        self._reaper: asyncio.TimerHandle | None = None

    async def _wait_for_reply(self, reply):
        # Poll the thread-safe mailbox so even an abruptly stopped loop
        # cannot strand the caller or require a callback to the caller loop.
        while not reply.done():
            if not self._loop.is_running():
                raise ResourceArbitrationUnavailable("Resource arbiter loop stopped")
            await asyncio.sleep(self._CHECK_INTERVAL)
        return reply.result()

    def _submit(self, callback, *args):
        if not self._loop.is_running():
            raise ResourceArbitrationUnavailable("Resource arbiter loop stopped")
        try:
            self._loop.call_soon_threadsafe(callback, *args, context=Context())
        except RuntimeError as error:
            raise ResourceArbitrationUnavailable("Resource arbiter loop closed") from error

    async def acquire(self, descriptor_id: str, claims: ResourceClaims, owner: LeaseOwner) -> ResourceLease:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("Resource lease requires an owning task")
        if task.cancelling():
            raise asyncio.CancelledError
        request = _CrossLoopRequest(task)
        with self._lock:
            if self._closed:
                raise ResourceArbitrationUnavailable("Resource arbitration bridge closed")
            if not self._loop.is_running():
                raise ResourceArbitrationUnavailable("Resource arbiter loop stopped")
            if len(self._requests) >= self._submission_limit:
                raise ResourceArbitrationOverloaded("Resource arbitration submissions are full")
            self._requests.add(request)
            try:
                self._submit(self._start, request, descriptor_id, claims, owner)
            except ResourceArbitrationUnavailable:
                self._requests.remove(request)
                raise
        try:
            lease = await self._wait_for_reply(request.reply)
            with self._lock:
                if request not in self._requests or not self._loop.is_running():
                    raise ResourceArbitrationUnavailable("Resource admission was withdrawn")
                self._requests.remove(request)
                self._accepted.add(lease)
            return lease
        finally:
            with self._lock:
                request.abandoned = True

    def _start(self, request, descriptor_id, claims, owner):
        with self._lock:
            if request not in self._requests:
                return
            if request.abandoned:
                self._requests.remove(request)
                return
        try:
            if not _canonical_key(descriptor_id):
                raise ValueError("Invalid resource descriptor")
            _validate_claims(claims)
            request.waiter = self._arbiter._enqueue(descriptor_id, claims, owner, request.task)
        except Exception as error:
            with self._lock:
                self._requests.remove(request)
            request.reply.set_exception(error)
            return

        def offer(ready):
            if not ready.cancelled() and not request.reply.done():
                request.reply.set_result(request.waiter.lease)

        request.waiter.ready.add_done_callback(offer)
        if self._reaper is None:
            self._reaper = self._loop.call_later(self._CHECK_INTERVAL, self._reap)

    def _reap(self):
        self._reaper = None
        with self._lock:
            # Requests with queued start callbacks still occupy their ingress
            # slot until that callback runs.
            abandoned = {request for request in self._requests if request.waiter is not None
                         and (request.abandoned or not request.task.get_loop().is_running())}
            self._requests.difference_update(abandoned)
            waiting = bool(self._requests)
        for request in abandoned:
            self._arbiter._withdraw(request.waiter)
            if not request.reply.done():
                request.reply.set_exception(ResourceArbitrationUnavailable("Resource admission was withdrawn"))
        if waiting:
            self._reaper = self._loop.call_later(self._CHECK_INTERVAL, self._reap)

    @property
    def pending_count(self) -> int:
        return self._arbiter.pending_count

    @property
    def unresolved_leases(self) -> tuple[ResourceLease, ...]:
        return self._arbiter.unresolved_leases

    async def settle(self, lease: ResourceLease, cleanup: CleanupReceipt) -> bool:
        if (type(lease) is not ResourceLease or lease.task.get_loop() is not asyncio.get_running_loop()
                or not lease.task.done()):
            raise ValueError("Settlement requires the joined resource task on its caller loop")
        reply = Future()
        with self._lock:
            if lease not in self._accepted or lease in self._settling:
                raise ValueError("Exact accepted resource lease required")
            self._settling.add(lease)
            try:
                self._submit(self._settle, lease, cleanup, reply)
            except ResourceArbitrationUnavailable:
                self._settling.remove(lease)
                raise
        return await self._wait_for_reply(reply)

    def _settle(self, lease, cleanup, reply):
        try:
            released = self._arbiter.settle(lease, cleanup)
        except Exception as error:
            with self._lock:
                self._settling.remove(lease)
            reply.set_exception(error)
        else:
            with self._lock:
                self._settling.remove(lease)
                if released:
                    self._accepted.remove(lease)
            reply.set_result(released)

    def close(self) -> None:
        """Fail unaccepted requests before stopping the arbiter loop."""
        self._arbiter._require_loop()
        with self._lock:
            self._closed = True
            requests = tuple(self._requests)
            self._requests.clear()
        if self._reaper is not None:
            self._reaper.cancel()
            self._reaper = None
        for request in requests:
            if request.waiter is not None:
                self._arbiter._withdraw(request.waiter)
            if not request.reply.done():
                request.reply.set_exception(ResourceArbitrationUnavailable("Resource arbitration bridge closed"))
