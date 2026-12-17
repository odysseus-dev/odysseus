"""B5-L-S: bounded caller-loop serving of held native turns."""

import asyncio
from contextlib import aclosing
from contextvars import ContextVar
import json
import threading
import time

import pytest

from src.agent_runtime import document_creation
from src.agent_runtime.journal import current_action_receipt
from src.agent_runtime.native_serving import (
    CallerLoopPool,
    ServingLimits,
    error_event,
)
from src.agent_runtime.resource_arbitration import ArbitrationLimits, LeaseOwner


WAIT = 10


def limits(**overrides):
    values = {"max_workers": 2, "max_waiting": 1, "max_buffered_events": 4,
              "admission_timeout": 5.0, "delivery_timeout": 5.0, **overrides}
    return ServingLimits(**values)


def caller_threads():
    return [thread for thread in threading.enumerate() if thread.name.startswith("hv2-native-caller-")]


async def reached(predicate, timeout=WAIT):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def collect(stream):
    async with aclosing(stream) as events:
        return [event async for event in events]


@pytest.fixture
async def pool():
    pool = CallerLoopPool(limits())
    pool.start()
    try:
        yield pool
    finally:
        pool.close()
        await reached(lambda: pool.alive_workers == 0)


# -- limits -----------------------------------------------------------------


@pytest.mark.parametrize("field,value", [
    ("max_workers", 0), ("max_workers", -1), ("max_workers", 1.0), ("max_waiting", -1),
    ("max_buffered_events", 0), ("admission_timeout", 0), ("admission_timeout", float("nan")),
    ("delivery_timeout", -1), ("delivery_timeout", 301), ("admission_timeout", True),
])
def test_invalid_serving_limits_are_refused(field, value):
    with pytest.raises(ValueError):
        limits(**{field: value})


def test_native_config_refuses_more_workers_than_the_bridge_admits(tmp_path):
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig

    arbitration = ArbitrationLimits(2, 1, 1, 1)
    NativeArbitrationConfig(tmp_path, arbitration, 100, limits(max_workers=3))
    with pytest.raises(ValueError, match="fit the arbitration bridge"):
        NativeArbitrationConfig(tmp_path, arbitration, 100, limits(max_workers=4))
    with pytest.raises(ValueError):
        NativeArbitrationConfig(tmp_path, arbitration, 100, {"max_workers": 2})
    default = ServingLimits.for_arbitration(arbitration)
    assert (default.max_workers, default.max_waiting) == (2, 1)


async def test_unstarted_pool_creates_no_threads_and_refuses():
    before = caller_threads()
    pool = CallerLoopPool(limits())
    assert caller_threads() == before
    events = await collect(pool.stream(lambda: _chunks(["never"])))
    assert events == [error_event("Native execution is unavailable.", 503)]
    pool.close()
    assert caller_threads() == before


async def _chunks(items, delay=0.0):
    for item in items:
        if delay:
            await asyncio.sleep(delay)
        yield item


# -- ownership and ordering -------------------------------------------------


async def test_turn_runs_on_its_own_worker_loop_with_an_isolated_context(pool):
    marker = ContextVar("marker", default="unset")
    marker.set("asgi-request")
    asgi_loop, asgi_thread = asyncio.get_running_loop(), threading.get_ident()
    seen = {}

    async def turn():
        task = asyncio.current_task()
        seen["loop"], seen["thread"], seen["task"] = task.get_loop(), threading.get_ident(), task
        seen["marker"] = marker.get()
        child = asyncio.create_task(asyncio.sleep(0, result=asyncio.current_task()))
        seen["child_loop"] = (await child).get_loop()
        yield "data: one\n\n"

    assert await collect(pool.stream(turn)) == ["data: one\n\n"]
    assert seen["loop"] is not asgi_loop and seen["thread"] != asgi_thread
    assert seen["child_loop"] is seen["loop"]
    assert seen["marker"] == "unset"
    await reached(lambda: pool.active_count == 0)
    assert pool.snapshot()["completed"] == 1


async def test_events_keep_order_and_buffering_stays_bounded(pool):
    count = 300
    received = []

    async def turn():
        for index in range(count):
            yield f"data: {index}\n\n"

    async with aclosing(pool.stream(turn)) as events:
        async for event in events:
            received.append(event)
            if len(received) % 50 == 0:
                await asyncio.sleep(0.02)  # slow consumer
    assert received == [f"data: {index}\n\n" for index in range(count)]
    await reached(lambda: pool.active_count == 0)
    assert pool.snapshot()["peak_buffered"] <= pool.limits.max_buffered_events


async def test_stalled_consumer_cancels_turn_after_delivery_timeout():
    pool = CallerLoopPool(limits(max_workers=1, max_buffered_events=2, delivery_timeout=0.2))
    pool.start()
    unwound = threading.Event()

    async def turn():
        try:
            for index in range(100):
                yield f"data: {index}\n\n"
        finally:
            unwound.set()

    try:
        stream = pool.stream(turn)
        first = await stream.__anext__()
        assert first == "data: 0\n\n"
        assert await asyncio.to_thread(unwound.wait, WAIT)
        remaining = [event async for event in stream]
        assert remaining[-1] == error_event("The held native request was cancelled.", 503)
        assert len(remaining) <= 3
        await reached(lambda: pool.active_count == 0)
        assert pool.snapshot()["cancelled"] == 1
    finally:
        pool.close()


# -- terminal outcomes ------------------------------------------------------


async def test_worker_exception_becomes_one_controlled_terminal_event(pool):
    async def turn():
        yield "data: partial\n\n"
        raise RuntimeError("provider exploded")

    events = await collect(pool.stream(turn))
    assert events == ["data: partial\n\n", error_event("The held native request could not complete.", 502)]
    await reached(lambda: pool.active_count == 0)
    snapshot = pool.snapshot()
    assert (snapshot["failed"], snapshot["completed"], snapshot["idle"]) == (1, 0, 2)


async def test_non_text_event_fails_the_turn(pool):
    async def turn():
        yield {"not": "sse"}

    events = await collect(pool.stream(turn))
    assert events == [error_event("The held native request could not complete.", 502)]


# -- admission --------------------------------------------------------------


async def test_admission_is_bounded_and_rejection_is_immediate(pool):
    release = threading.Event()
    started = []

    async def blocked():
        started.append(threading.current_thread().name)
        await asyncio.to_thread(release.wait, WAIT)
        yield "data: done\n\n"

    first = asyncio.create_task(collect(pool.stream(blocked)))
    second = asyncio.create_task(collect(pool.stream(blocked)))
    await reached(lambda: len(started) == 2)
    assert pool.snapshot()["idle"] == 0
    third = asyncio.create_task(collect(pool.stream(blocked)))
    await reached(lambda: pool.waiting_count == 1)
    began = time.monotonic()
    refused = await collect(pool.stream(blocked))
    assert time.monotonic() - began < 0.5
    assert refused == [error_event("Native execution capacity is full.", 503)]
    assert pool.waiting_count == 1 and len(caller_threads()) >= 2
    release.set()
    for task in (first, second, third):
        assert await asyncio.wait_for(task, WAIT) == ["data: done\n\n"]
    snapshot = pool.snapshot()
    assert snapshot["admitted"] == 3 and snapshot["rejected"] == 1 and snapshot["peak_waiting"] == 1
    assert len(set(started)) == 2  # the waiter reused a released worker


async def test_admission_timeout_is_deterministic():
    pool = CallerLoopPool(limits(max_workers=1, admission_timeout=0.2))
    pool.start()
    release = threading.Event()

    async def blocked():
        await asyncio.to_thread(release.wait, WAIT)
        yield "data: done\n\n"

    try:
        holder = asyncio.create_task(collect(pool.stream(blocked)))
        await reached(lambda: pool.active_count == 1)
        assert await collect(pool.stream(blocked)) == [error_event("Native execution capacity is full.", 503)]
        assert pool.snapshot()["admission_timeouts"] == 1 and pool.waiting_count == 0
        release.set()
        assert await holder == ["data: done\n\n"]
    finally:
        pool.close()


async def test_cancelled_waiter_releases_its_slot_without_running(pool):
    release = threading.Event()
    ran = []

    async def blocked():
        ran.append(1)
        await asyncio.to_thread(release.wait, WAIT)
        yield "data: done\n\n"

    holders = [asyncio.create_task(collect(pool.stream(blocked))) for _ in range(2)]
    await reached(lambda: len(ran) == 2)
    waiting = asyncio.create_task(collect(pool.stream(blocked)))
    await reached(lambda: pool.waiting_count == 1)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert pool.waiting_count == 0
    release.set()
    for task in holders:
        await asyncio.wait_for(task, WAIT)
    await reached(lambda: pool.active_count == 0)
    assert len(ran) == 2 and pool.snapshot()["idle"] == 2


# -- cancellation -----------------------------------------------------------


async def test_consumer_disconnect_cancels_turn_but_capacity_waits_for_real_exit(pool):
    in_sync_call, leave_sync_call, unwound = threading.Event(), threading.Event(), threading.Event()

    async def turn():
        try:
            yield "data: started\n\n"
            # A synchronous call cannot be interrupted by cancellation.
            in_sync_call.set()
            leave_sync_call.wait(WAIT)
            await asyncio.sleep(WAIT)
            yield "data: unreachable\n\n"
        finally:
            unwound.set()

    stream = pool.stream(turn)
    assert await stream.__anext__() == "data: started\n\n"
    assert await asyncio.to_thread(in_sync_call.wait, WAIT)
    await stream.aclose()  # the HTTP consumer leaves
    await asyncio.sleep(0.1)
    assert pool.active_count == 1, "capacity must not be released while the worker is still busy"
    leave_sync_call.set()
    assert await asyncio.to_thread(unwound.wait, WAIT)
    await reached(lambda: pool.active_count == 0)
    snapshot = pool.snapshot()
    assert snapshot["cancelled"] == 1 and snapshot["idle"] == 2


async def test_close_fails_waiters_cancels_turns_and_joins_workers():
    before = len(caller_threads())
    pool = CallerLoopPool(limits(max_workers=1))
    pool.start()
    assert len(caller_threads()) == before + 1
    cancelled = threading.Event()

    async def turn():
        try:
            yield "data: started\n\n"
            await asyncio.sleep(WAIT)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    running = pool.stream(turn)
    assert await running.__anext__() == "data: started\n\n"
    waiting = asyncio.create_task(collect(pool.stream(turn)))
    await reached(lambda: pool.waiting_count == 1)
    pool.close()
    assert await waiting == [error_event("Native execution is unavailable.", 503)]
    assert await running.__anext__() == error_event("The held native request was cancelled.", 503)
    assert cancelled.is_set()
    await reached(lambda: pool.alive_workers == 0)
    assert len(caller_threads()) == before
    assert await collect(pool.stream(turn)) == [error_event("Native execution is unavailable.", 503)]
    await running.aclose()


# -- native lifecycle integration ------------------------------------------


async def _start_lifecycle(store, serving=None):
    from src.agent_runtime.native_lifecycle import NativeArbitrationLifecycle

    lifecycle = NativeArbitrationLifecycle(store, limits=ArbitrationLimits(2, 2, 1, 1), serving=serving)
    lifecycle.serving.start()
    return lifecycle


def _native_turn(native_env, key, holders=None, **kwargs):
    """A held document turn that builds its authority on the worker after admission."""
    from tests.test_hv2_integration_canonical_runtime import consume
    from tests.test_hv2_native_document_concurrency import PROMPT, document_turn

    async def turn(binding):
        holder, _ = document_turn(native_env, key, _native_arbitration=binding, **kwargs)
        if holders is not None:
            holders[key] = holder
        for chunk in await consume(holder, messages=PROMPT):
            yield chunk

    return turn


def _user_message(native_env, session="s1", project="alpha"):
    from core.models import ChatMessage
    from tests.test_hv2_integration_canonical_runtime import DOCUMENT_REQUEST

    (manager, *_), _ = native_env
    message = ChatMessage("user", DOCUMENT_REQUEST, {"project_id": project, "trusted": True})
    manager.add_message(session, message)
    return message.metadata["_db_id"]


async def test_served_native_turns_keep_exact_owner_and_overlap_on_distinct_workers(native_env, monkeypatch):
    from tests.test_hv2_native_document_concurrency import counts, output_ids, project_session

    environment, _ = native_env
    _, _, store, _, path = environment
    project_session(environment, "s1", "alice", "alpha")
    project_session(environment, "s2", "bob", "beta")
    lifecycle = await _start_lifecycle(store)
    asgi_loop = asyncio.get_running_loop()
    inside = {"first": threading.Event(), "second": threading.Event()}
    release = threading.Event()
    owners = {}
    real_commit = document_creation.commit_document_creation

    def at_writer(prepared):
        task = asyncio.current_task()
        action = current_action_receipt()
        key = "first" if prepared.authority.owner == "alice" else "second"
        holder = holders[key]
        dispatch = holder._dispatches[action.action_id]
        lease = dispatch.arbitration_lease
        assert task is dispatch.task is prepared.task is dispatch.permit.task is lease.task
        assert lease.owner == LeaseOwner(holder.attachment.attempt_id, holder.attachment.generation,
                                         action.action_id)
        assert task.get_loop() is not asgi_loop
        assert holder._owner_task in lifecycle._owners
        owners[key] = (task.get_loop(), threading.current_thread().name, holder._owner_task)
        inside[key].set()
        assert release.wait(WAIT)
        return real_commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    holders = {}
    first_turn = _native_turn(native_env, "first", holders)
    second_turn = _native_turn(native_env, "second", holders, owner="bob", session="s2", project="beta")
    try:
        first = asyncio.create_task(collect(lifecycle.stream(first_turn)))
        second = asyncio.create_task(collect(lifecycle.stream(second_turn)))
        # Both writers are inside the native boundary at once: measured overlap.
        await reached(lambda: inside["first"].is_set() and inside["second"].is_set())
        assert len(lifecycle.binding.arbiter.unresolved_leases) == 2
        # The ASGI loop stays responsive while both workers are parked in the writer.
        began = time.monotonic()
        await asyncio.sleep(0)
        assert time.monotonic() - began < 0.05
        release.set()
        first_events, second_events = await asyncio.wait_for(asyncio.gather(first, second), WAIT)
    finally:
        release.set()
        assert await lifecycle.drain(5) == 0
    assert owners["first"][0] is not owners["second"][0]
    assert owners["first"][1] != owners["second"][1]
    assert len(output_ids(first_events)) == 1 and len(output_ids(second_events)) == 1
    assert not lifecycle.binding.arbiter.unresolved_leases
    assert lifecycle.serving.alive_workers == 0
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (2, 2, 2)


async def test_served_same_source_serializes_through_the_arbiter(native_env, monkeypatch):
    from tests.test_hv2_native_document_concurrency import counts, project_session

    environment, _ = native_env
    _, _, store, _, _ = environment
    project_session(environment, "s1", "alice", "alpha")
    lifecycle = await _start_lifecycle(store)
    entered, release = threading.Event(), threading.Event()
    writers = []
    real_commit = document_creation.commit_document_creation

    def at_writer(prepared):
        writers.append(threading.current_thread().name)
        entered.set()
        assert release.wait(WAIT)
        return real_commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    # Both turns derive from one persisted source message: an exclusive claim.
    source_id = _user_message(native_env)
    first_turn = _native_turn(native_env, "first", source_id=source_id)
    second_turn = _native_turn(native_env, "second", source_id=source_id)
    try:
        first = asyncio.create_task(collect(lifecycle.stream(first_turn)))
        await reached(entered.is_set)
        second = asyncio.create_task(collect(lifecycle.stream(second_turn)))
        await reached(lambda: lifecycle.binding.arbiter.pending_count == 1)
        assert len(lifecycle.binding.arbiter.unresolved_leases) == 1
        assert len(writers) == 1
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), WAIT)
    finally:
        release.set()
        assert await lifecycle.drain(5) == 0
    assert len(writers) == 1  # the conflicting contender never overlapped or wrote
    assert not lifecycle.binding.arbiter.unresolved_leases and lifecycle.binding.arbiter.pending_count == 0
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (1, 1, 1)


async def test_lifecycle_close_cancels_served_turn_and_drain_joins_workers(native_env, monkeypatch):
    from tests.test_hv2_native_document_concurrency import counts, project_session

    environment, _ = native_env
    _, _, store, _, _ = environment
    project_session(environment, "s1", "alice", "alpha")
    lifecycle = await _start_lifecycle(store)
    entered, release = threading.Event(), threading.Event()
    real_commit = document_creation.commit_document_creation

    def at_writer(prepared):
        entered.set()
        assert release.wait(WAIT)
        return real_commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    turn = _native_turn(native_env, "first")
    served = asyncio.create_task(collect(lifecycle.stream(turn)))
    await reached(entered.is_set)
    drain = asyncio.create_task(lifecycle.drain(5))
    await asyncio.sleep(0.1)
    # The writer is in synchronous code: drain must wait, not report success.
    assert not drain.done() and lifecycle.serving.active_count == 1
    release.set()
    assert await asyncio.wait_for(drain, WAIT) == 0
    events = await served
    # Cancellation could not interrupt the synchronous writer: the write
    # committed with its witness, yet the stream never reports success.
    assert events[-1] == error_event("The held native request was cancelled.", 503)
    assert "data: [DONE]\n\n" not in events
    assert lifecycle.serving.alive_workers == 0 and not lifecycle.binding.arbiter.unresolved_leases
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (1, 1, 1)
        (grant, entry, evidence_refs), = raw.execute(
            "SELECT grant_seq, entry_seq, evidence_refs FROM b2_operations").fetchall()
        assert grant and entry and evidence_refs


async def test_disconnect_while_queued_in_arbiter_withdraws_without_writing(native_env, monkeypatch):
    from tests.test_hv2_native_document_concurrency import counts, project_session

    environment, _ = native_env
    _, _, store, _, _ = environment
    project_session(environment, "s1", "alice", "alpha")
    lifecycle = await _start_lifecycle(store)
    entered, release = threading.Event(), threading.Event()
    writers = []
    real_commit = document_creation.commit_document_creation

    def at_writer(prepared):
        writers.append(prepared.authority.request_id)
        entered.set()
        assert release.wait(WAIT)
        return real_commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    source_id = _user_message(native_env)
    first = asyncio.create_task(collect(lifecycle.stream(_native_turn(native_env, "first", source_id=source_id))))
    await reached(entered.is_set)
    queued = lifecycle.stream(_native_turn(native_env, "second", source_id=source_id))
    pending = asyncio.create_task(queued.__anext__())
    await reached(lambda: lifecycle.binding.arbiter.pending_count == 1)
    pending.cancel()  # the HTTP consumer disconnects while the turn waits for the lease
    with pytest.raises(asyncio.CancelledError):
        await pending
    await queued.aclose()
    await reached(lambda: lifecycle.binding.arbiter.pending_count == 0)
    await reached(lambda: lifecycle.serving.active_count == 1)
    release.set()
    await asyncio.wait_for(first, WAIT)
    assert await lifecycle.drain(5) == 0
    assert len(writers) == 1
    snapshot = lifecycle.serving.snapshot()
    assert snapshot["cancelled"] == 1 and snapshot["completed"] == 1
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (1, 1, 1)
        assert raw.execute("SELECT count(*) FROM b2_operations WHERE grant_seq IS NOT NULL").fetchone() == (1,)


async def test_drain_reports_turn_that_outlives_the_deadline(native_env):
    environment, _ = native_env
    _, _, store, _, _ = environment
    lifecycle = await _start_lifecycle(store)
    blocked, release = threading.Event(), threading.Event()

    async def turn(_binding):
        blocked.set()
        release.wait(WAIT)  # synchronous: cancellation cannot interrupt it
        yield "data: late\n\n"

    served = asyncio.create_task(collect(lifecycle.stream(turn)))
    await reached(blocked.is_set)
    try:
        assert await lifecycle.drain(0.1) >= 1
        assert lifecycle.serving.alive_workers == 1
    finally:
        release.set()
    await asyncio.wait_for(served, WAIT)
    assert await lifecycle.drain(5) == 0
    assert lifecycle.serving.alive_workers == 0


from tests.test_hv2_native_document_concurrency import native_env  # noqa: E402,F401


# -- application lifespan dormancy -----------------------------------------


@pytest.mark.parametrize("configured", [False, True], ids=["dormant", "configured"])
async def test_real_lifespan_owns_workers_only_when_native_is_configured(tmp_path, monkeypatch, configured):
    from pathlib import Path

    import app as application
    from src import agent_runs, shutdown
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig
    from src.agent_tools import web_tools
    from tests.helpers.database import isolated_session_database
    from tests.test_hv2_f02_native_lifecycle import (
        _bounded_stop_runtime, _close_immediately, _inert_startup, _no_owner_work, _reset_app_native_state,
    )

    monkeypatch.setattr(application, "_startup_event", _inert_startup)
    monkeypatch.setattr(application, "_startup_tasks", [], raising=False)
    monkeypatch.setattr(application, "upload_cleanup_task", None)
    monkeypatch.setattr(application.webhook_manager, "close", _inert_startup)
    monkeypatch.setattr(application.mcp_manager, "disconnect_all", _inert_startup)
    monkeypatch.setattr(web_tools, "shutdown_private_browser_sessions", _inert_startup)
    monkeypatch.setattr(agent_runs, "stop_all_and_wait", _no_owner_work)
    monkeypatch.setattr(shutdown, "stop_runtime", _bounded_stop_runtime(shutdown.stop_runtime))
    monkeypatch.setattr(shutdown, "close_resource", _close_immediately)
    shutdown.reset()
    before = caller_threads()
    try:
        with isolated_session_database(tmp_path) as (_manager, db):
            database_path = Path(db.engine.url.database)
            effects = database_path.parent / "effects"
            effects.mkdir()
            config = NativeArbitrationConfig(effects, ArbitrationLimits(2, 2, 1, 1), 100) if configured else None
            _reset_app_native_state(monkeypatch, application.app, config)
            async with application.app.router.lifespan_context(application.app):
                native = application.app.state._native_arbitration
                with db.engine.connect() as connection:
                    tables = {row[0] for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if configured:
                    assert len(caller_threads()) == len(before) + 2
                    assert native.serving.snapshot()["idle"] == 2
                    assert "b2_executions" in tables
                else:
                    assert native is None and caller_threads() == before
                    assert not any(name.startswith("b2_") for name in tables)
            await reached(lambda: caller_threads() == before)
            assert application.app.state._native_arbitration is None
    finally:
        shutdown.reset()
