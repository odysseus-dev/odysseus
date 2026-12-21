"""Deterministic fixture arbitration with real owner tasks and receipt barriers."""

import asyncio
from dataclasses import replace

import pytest

from src.agent_runtime.resource_arbitration import (
    ArbitrationLimits,
    CleanupReceipt,
    FixedResourceArbiter,
    LeaseOwner,
    ResourceArbitrationOverloaded,
)


def owner(name):
    return LeaseOwner(f"attempt-{name}", 1, f"action-{name}")


class Action:
    def __init__(self, arbiter, descriptor, name, *, identity=None):
        self.issued = asyncio.Event()
        self.entered = asyncio.Event()
        self.finish = asyncio.Event()
        self.identity = owner(name) if identity is None else identity
        self.lease = None
        self.task = asyncio.create_task(self.run(arbiter, descriptor))

    async def run(self, arbiter, descriptor):
        self.issued_at = asyncio.get_running_loop().time()
        self.issued.set()
        self.lease = await arbiter.acquire(descriptor, self.identity)
        self.entered_at = asyncio.get_running_loop().time()
        self.entered.set()
        await self.finish.wait()
        return self.lease.owner

    async def join(self):
        self.finish.set()
        await asyncio.wait_for(self.task, 5)

    def receipt(self, disposition="CLEAN"):
        return CleanupReceipt(self.lease, self.identity, self.task, disposition)

    async def release(self, arbiter):
        await self.join()
        assert arbiter.settle(self.lease, self.receipt())


async def reached(event):
    await asyncio.wait_for(event.wait(), 5)


def arbiter(*, limits=None):
    return FixedResourceArbiter({
        "read-a": (("a", "read"),),
        "write-a": (("a", "write"),),
        "read-b": (("b", "read"),),
        "write-ab": (("a", "write"), ("b", "write")),
    }, limits=limits)


async def test_r7_shared_readers_waiting_writer_precedence_and_disjoint_bypass():
    resources = arbiter()
    read1 = Action(resources, "read-a", "reader-1")
    read2 = Action(resources, "read-a", "reader-2")
    await reached(read1.entered)
    await reached(read2.entered)
    older = Action(resources, "write-a", "older-writer")
    await reached(older.issued)
    younger = Action(resources, "read-a", "younger-reader")
    writer = Action(resources, "write-a", "younger-writer")
    disjoint = Action(resources, "read-b", "disjoint")
    await reached(younger.issued)
    await reached(writer.issued)
    await reached(disjoint.entered)
    assert not older.entered.is_set() and not younger.entered.is_set() and not writer.entered.is_set()

    await read1.release(resources)
    assert not older.entered.is_set()
    await read2.release(resources)
    await reached(older.entered)
    assert not younger.entered.is_set() and not writer.entered.is_set()
    await older.release(resources)
    await reached(younger.entered)
    assert not writer.entered.is_set()
    await younger.release(resources)
    await reached(writer.entered)
    assert disjoint.lease.arrival > writer.lease.arrival > younger.lease.arrival > older.lease.arrival
    await writer.release(resources)
    await disjoint.release(resources)
    assert resources.unresolved_leases == ()


async def test_r7_multikey_claim_has_no_partial_grant_and_excludes_both_keys():
    resources = arbiter()
    first = Action(resources, "write-a", "first")
    second = Action(resources, "read-b", "second")
    await reached(first.entered)
    await reached(second.entered)
    multi = Action(resources, "write-ab", "both")
    await reached(multi.issued)
    assert resources.unresolved_leases == (first.lease, second.lease)

    await first.release(resources)
    assert resources.unresolved_leases == (second.lease,)
    assert not multi.entered.is_set()
    await second.release(resources)
    await reached(multi.entered)
    assert multi.lease.claims == (("a", "write"), ("b", "write"))
    third = Action(resources, "read-a", "third")
    fourth = Action(resources, "read-b", "fourth")
    await reached(third.issued)
    await reached(fourth.issued)
    assert resources.unresolved_leases == (multi.lease,)

    await multi.release(resources)
    await reached(third.entered)
    await reached(fourth.entered)
    await third.release(resources)
    await fourth.release(resources)
    assert resources.unresolved_leases == ()


async def test_r7_queued_cancellation_removes_conflicting_demand():
    resources = arbiter(limits=ArbitrationLimits(2, 2, 1, 1))
    holder = Action(resources, "read-a", "existing-reader")
    await reached(holder.entered)
    withdrawn = Action(resources, "write-a", "withdrawn")
    await reached(withdrawn.issued)
    reader = Action(resources, "read-a", "new-reader")
    await reached(reader.issued)
    assert resources.unresolved_leases == (holder.lease,)
    assert resources.pending_count == 2
    assert not reader.entered.is_set()

    withdrawn.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await withdrawn.task
    await reached(reader.entered)
    assert withdrawn.lease is None
    assert resources.pending_count == 0
    assert resources.unresolved_leases == (holder.lease, reader.lease)
    await reader.release(resources)
    await holder.release(resources)


async def test_r7_cancel_between_reserved_grant_and_waiter_handoff():
    resources = arbiter(limits=ArbitrationLimits(1, 2, 1, 1))
    holder = Action(resources, "write-a", "holder")
    await reached(holder.entered)
    next_owner = Action(resources, "write-a", "reserved")
    await reached(next_owner.issued)
    following = Action(resources, "write-a", "following")
    await reached(following.issued)

    await holder.join()
    assert resources.settle(holder.lease, holder.receipt())
    # No event loop handoff occurs between the reservation and cancellation.
    reserved, = resources.unresolved_leases
    assert reserved.owner == next_owner.identity
    assert resources.pending_count == 1
    assert not next_owner.entered.is_set()
    next_owner.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await next_owner.task
    assert next_owner.lease is None
    await reached(following.entered)
    assert resources.pending_count == 0
    assert resources.unresolved_leases == (following.lease,)
    with pytest.raises(ValueError, match="Exact active"):
        resources.settle(reserved, CleanupReceipt(reserved, next_owner.identity, next_owner.task, "CLEAN"))
    await following.release(resources)


async def test_r7_running_cancel_retains_claim_until_joined_failure_receipt(record_property):
    resources = arbiter(limits=ArbitrationLimits(1, 2, 1, 1))
    running = Action(resources, "write-a", "running")
    await reached(running.entered)
    following = Action(resources, "read-a", "following")
    disjoint = Action(resources, "read-b", "disjoint")
    await reached(following.issued)
    await reached(disjoint.issued)
    cancelled_at = asyncio.get_running_loop().time()
    running.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running.task
    record_property("cancel_to_join_ms", (asyncio.get_running_loop().time() - cancelled_at) * 1000)

    assert resources.settle(running.lease, None) is False
    assert resources.settle(running.lease, running.receipt("UNKNOWN")) is False
    assert resources.unresolved_leases == (running.lease,)
    assert not following.entered.is_set()
    assert not disjoint.entered.is_set()
    assert resources.pending_count == 2
    assert resources.settle(running.lease, running.receipt("FAILED")) is True
    assert running.task.cancelled()
    await reached(following.entered)
    assert not disjoint.entered.is_set()
    await following.release(resources)
    await reached(disjoint.entered)
    await disjoint.release(resources)
    assert resources.unresolved_leases == () and resources.pending_count == 0


async def test_r7_only_exact_terminal_task_and_receipt_can_release():
    resources = arbiter()
    action = Action(resources, "write-a", "exact")
    await reached(action.entered)
    receipt = action.receipt()
    with pytest.raises(ValueError, match="terminal cleanup"):
        resources.settle(action.lease, receipt)
    with pytest.raises(ValueError, match="already in use"):
        await resources.acquire("read-b", action.identity)
    for wrong in (
        replace(receipt, task=asyncio.current_task()),
        replace(receipt, owner=replace(action.identity, attempt_id="other-attempt")),
        replace(receipt, owner=replace(action.identity, action_id="other-action")),
        replace(receipt, owner=replace(action.identity, generation=2)),
        replace(receipt, lease=replace(action.lease)),
        replace(receipt, disposition="SETTLED"),
    ):
        with pytest.raises(ValueError, match="does not match"):
            resources.settle(action.lease, wrong)
    await action.join()
    assert resources.settle(action.lease, receipt)
    successor = Action(resources, "write-a", "exact")
    await reached(successor.entered)
    assert successor.lease.arrival > action.lease.arrival
    with pytest.raises(ValueError, match="Exact active"):
        resources.settle(action.lease, receipt)
    with pytest.raises(ValueError, match="does not match"):
        resources.settle(successor.lease, receipt)
    await successor.release(resources)


async def test_r7_fixed_descriptors_are_copied_and_refuse_ambiguous_claims():
    for table in (
        {"bad": (("a", "read"), ("a", "write"))},
        {"bad": (("a", "execute"),)},
        {"bad": (("", "read"),)},
        {"bad": ((" a", "read"),)},
        {"bad": (("a", True),)},
        {"bad": [("a", "read")]},
        {"bad": ()},
    ):
        with pytest.raises(ValueError):
            FixedResourceArbiter(table)
    with pytest.raises(ValueError):
        LeaseOwner("attempt", True, "action")
    table = {"read-a": (("a", "read"),)}
    resources = FixedResourceArbiter(table)
    table["new"] = (("a", "write"),)
    table["read-a"] = (("b", "write"),)
    with pytest.raises(ValueError, match="Unknown resource descriptor"):
        await resources.acquire("new", owner("unknown"))
    action = Action(resources, "read-a", "known")
    await reached(action.entered)
    assert action.lease.claims == (("a", "read"),)
    await action.release(resources)


async def test_r7_event_loop_owns_arbitration():
    resources = arbiter()

    async def other_loop():
        with pytest.raises(RuntimeError, match="another event loop"):
            await resources.acquire("read-a", owner("wrong-loop"))

    await asyncio.to_thread(asyncio.run, other_loop())
    assert resources.unresolved_leases == ()


async def test_b5_disjoint_actions_overlap_and_never_exceed_domain_bounds(record_property):
    resources = FixedResourceArbiter(
        {key: ((key, "write"),) for key in "abcde"},
        limits=ArbitrationLimits(2, 2, 1, 1),
    )
    a, b, c, d = (Action(resources, key, key) for key in "abcd")
    await reached(a.entered)
    await reached(b.entered)
    await reached(c.issued)
    await reached(d.issued)
    overlap_observed_at = asyncio.get_running_loop().time()
    assert not a.task.done() and not b.task.done()
    assert not c.entered.is_set() and not d.entered.is_set()
    assert resources.unresolved_leases == (a.lease, b.lease)
    assert resources.pending_count == 2
    record_property("max_observed_active", len(resources.unresolved_leases))
    record_property("max_observed_queue_depth", resources.pending_count)
    record_property("first_pair_overlap_lower_bound_ms", (
        overlap_observed_at - max(a.entered_at, b.entered_at)
    ) * 1000)
    with pytest.raises(ResourceArbitrationOverloaded, match="queue is full"):
        await resources.acquire("e", owner("e"))
    assert resources.pending_count == 2

    # Finish in a different order than arrival. The next available slot is
    # granted to the oldest eligible action each time.
    await b.release(resources)
    await reached(c.entered)
    assert resources.unresolved_leases == (a.lease, c.lease)
    assert resources.pending_count == 1 and not d.entered.is_set()
    await a.release(resources)
    await reached(d.entered)
    assert resources.unresolved_leases == (c.lease, d.lease)
    assert resources.pending_count == 0
    record_property("queued_admission_latency_ms", (c.entered_at - c.issued_at) * 1000)
    await d.release(resources)
    await c.release(resources)

    retried = Action(resources, "e", "e")
    await reached(retried.entered)
    await retried.release(resources)
    assert [action.task.result() for action in (a, b, c, d, retried)] == [
        action.identity for action in (a, b, c, d, retried)
    ]
    assert resources.unresolved_leases == () and resources.pending_count == 0


async def test_b5_capacity_blocked_writer_keeps_priority_under_competing_demand():
    resources = arbiter(limits=ArbitrationLimits(3, 4, 1, 1))
    running = Action(resources, "read-b", "running")
    await reached(running.entered)
    older_id = replace(running.identity, action_id="older-writer")
    older = Action(resources, "write-a", "older", identity=older_id)
    await reached(older.issued)
    assert resources.pending_count == 1 and not older.entered.is_set()
    with pytest.raises(ResourceArbitrationOverloaded):
        await resources.acquire("read-b", replace(older_id, action_id="overloaded"))

    readers = []
    for index in range(3):
        reader = Action(resources, "read-a", f"reader-{index}")
        readers.append(reader)
        await reached(reader.issued)
        outsider = Action(resources, "read-b", "outsider", identity=replace(
            running.identity, generation=index + 2,
        ))
        await reached(outsider.entered)
        assert not reader.entered.is_set() and not older.entered.is_set()
        await outsider.release(resources)

    assert resources.pending_count == 4
    await running.release(resources)
    await reached(older.entered)
    assert all(not reader.entered.is_set() for reader in readers)
    await older.release(resources)
    for reader in readers:
        await reached(reader.entered)
    assert resources.unresolved_leases == tuple(reader.lease for reader in readers)
    for reader in readers:
        await reader.release(resources)


async def test_b5_full_queue_allows_only_immediately_eligible_bypass():
    resources = arbiter(limits=ArbitrationLimits(2, 1, 1, 1))
    reader = Action(resources, "read-a", "reader")
    await reached(reader.entered)
    writer = Action(resources, "write-a", "writer")
    await reached(writer.issued)
    with pytest.raises(ResourceArbitrationOverloaded):
        await resources.acquire("read-a", owner("younger-reader"))
    bypass = Action(resources, "read-b", "bypass")
    await reached(bypass.entered)
    assert resources.pending_count == 1 and not writer.entered.is_set()
    await reader.release(resources)
    await reached(writer.entered)
    await bypass.release(resources)
    await writer.release(resources)


@pytest.mark.parametrize("pending_limits", [(0, 2), (2, 0)])
async def test_b5_zero_queue_allows_immediate_admission_only(pending_limits):
    domain, attempt = pending_limits
    resources = arbiter(limits=ArbitrationLimits(2, domain, 1, attempt))
    a = Action(resources, "write-a", "a")
    await reached(a.entered)
    with pytest.raises(ResourceArbitrationOverloaded):
        await resources.acquire("read-a", owner("conflict"))
    b = Action(resources, "read-b", "b")
    await reached(b.entered)
    assert resources.pending_count == 0
    await b.release(resources)
    await a.release(resources)


@pytest.mark.parametrize("limits", [
    (0, 1, 1, 1), (1, -1, 1, 1), (1, 1, 0, 1), (1, 1, 1, -1),
    (True, 1, 1, 1), (1, 1.0, 1, 1), (1, 1, "1", 1), (1, 1, 1, False),
])
def test_b5_limits_reject_invalid_values(limits):
    with pytest.raises(ValueError, match="resource limits"):
        ArbitrationLimits(*limits)


async def test_b5_pending_cancellation_before_acquire_reserves_nothing():
    resources = arbiter(limits=ArbitrationLimits(1, 0, 1, 0))

    async def acquire_after_cancel():
        asyncio.current_task().cancel()
        await resources.acquire("write-a", owner("pending-cancel"))
        pytest.fail("Cancelled task was granted a lease")

    task = asyncio.create_task(acquire_after_cancel())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert resources.unresolved_leases == () and resources.pending_count == 0


async def test_b5_task_cannot_hold_and_wait_for_another_lease():
    resources = arbiter(limits=ArbitrationLimits(2, 2, 2, 2))

    async def nested():
        lease = await resources.acquire("write-a", owner("held"))
        with pytest.raises(ValueError, match="already owns a lease"):
            await resources.acquire("read-b", owner("nested"))
        return lease

    task = asyncio.create_task(nested())
    lease = await task
    assert resources.settle(lease, CleanupReceipt(lease, lease.owner, task, "CLEAN"))
    assert resources.unresolved_leases == () and resources.pending_count == 0
