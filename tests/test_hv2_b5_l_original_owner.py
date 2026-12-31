"""Bounded cross-loop arbitration through the real held document path."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
import json
import threading

import pytest
from sqlalchemy import event as sql_event

from src import tool_execution
from src.agent_runtime import document_creation
from src.agent_runtime.durability.contracts import Conflict
from src.agent_runtime.durability.inspection import inventory, read_only_database
from src.agent_runtime.invocation_holder import _NativeDocumentArbitration
from src.agent_runtime.journal import current_action_receipt
from src.agent_runtime.outcome import OutcomeReader
from src.agent_runtime.project_authority import revoke_project_member
from src.agent_runtime.resource_arbitration import (
    ArbitrationLimits,
    CleanupReceipt,
    CrossLoopResourceArbiter,
    LeaseOwner,
    ResourceArbitrationOverloaded,
    ResourceArbitrationUnavailable,
)
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action
from tests.test_hv2_integration_canonical_runtime import DOCUMENT_ARGS, DOCUMENT_BODY, consume, finalize
from tests.test_hv2_native_document_concurrency import (
    PROMPT,
    WAIT,
    counts,
    document_turn,
    native_env,
    output_ids,
    project_session,
    run_turn,
)


LIMITS = ArbitrationLimits(2, 2, 1, 1)
CLAIMS = (("shared", "write"),)


def tool_results(chunks):
    """What a turn's tools reported, or its whole stream when no tool ran."""
    return [chunk for chunk in chunks if '"type": "tool_output"' in chunk] or chunks


async def reached(predicate, *turns):
    """Wait for a state. A turn that ends before it is reported with its tool results."""
    async with asyncio.timeout(WAIT):
        while not predicate():
            for turn in turns:
                assert not turn.done(), tool_results(turn.result())
            await asyncio.sleep(0.005)


@pytest.fixture
async def host(native_env):
    environment, _ = native_env
    _, _, store, _, _ = environment
    domain = _NativeDocumentArbitration(store, limits=LIMITS)
    try:
        yield environment, domain
    finally:
        domain.arbiter.close()


def launch(pool, holder):
    return asyncio.wrap_future(pool.submit(run_turn, holder))


@asynccontextmanager
async def turn_pool(domain, workers):
    """Run held turns on worker threads and join them while this loop keeps running.

    A turn settles its lease through the arbiter on this loop, so a blocking join
    from here can never finish while one is still running. When the body fails,
    queued turns may also be waiting on leases nobody will settle: closing the
    bridge withdraws them, and the test reports its own failure.
    """
    pool = ThreadPoolExecutor(max_workers=workers)
    failed = True
    try:
        yield pool
        failed = False
    finally:
        if failed:
            domain.arbiter.close()
        join = threading.Thread(target=pool.shutdown, daemon=True)
        join.start()
        await reached(lambda: not join.is_alive())


@pytest.mark.parametrize("ordering", ["out-of-order", "sqlite-contention"])
async def test_real_native_overlap_keeps_exact_owner_and_results(native_env, host, monkeypatch, ordering):
    environment, domain = host
    manager, database, store, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    project_session(environment, "s2", "bob", "beta")
    first, _ = document_turn(native_env, "first", _native_arbitration=domain)
    second_body = "Second invocation's document"
    second, _ = document_turn(
        native_env, "second", owner="bob", session="s2", project="beta", _native_arbitration=domain,
        arguments=json.dumps({"title": "Second", "language": "markdown", "content": second_body}),
    )
    holders = {holder.authority.request_id: holder for holder in (first, second)}
    first_inside, second_inside, release_first = (threading.Event() for _ in range(3))
    second_ready, first_staged, second_lock = (threading.Event() for _ in range(3))
    writer_thread = threading.local()
    ownership, answers = {}, {}
    real_commit, real_link = document_creation.commit_document_creation, store.link_evidence

    def at_writer(prepared):
        holder = holders[prepared.authority.request_id]
        action = current_action_receipt()
        dispatch = holder._dispatches[action.action_id]
        lease = dispatch.arbitration_lease
        task = asyncio.current_task()
        assert task is dispatch.task is prepared.task is dispatch.permit.task is lease.task
        assert lease.owner == LeaseOwner(holder.attachment.attempt_id, holder.attachment.generation, action.action_id)
        assert lease.claims == tuple((key, "write") for key in prepared.conflict_keys)
        assert task is not holder._owner_task
        with store.inspect_snapshot() as raw:
            grant, entry, result = raw.execute(
                "SELECT grant_seq, entry_seq, result_ref FROM b2_operations WHERE action_id=?", (action.action_id,),
            ).fetchone()
            assert 0 < grant < entry and result is None
        ownership[holder] = prepared, task, threading.get_ident()
        writer_thread.holder = holder
        try:
            if holder is second:
                second_ready.set()
                if ordering == "sqlite-contention":
                    assert first_staged.wait(WAIT)
            return real_commit(prepared)
        finally:
            del writer_thread.holder

    def in_writer(connection, _cursor, statement, *_):
        holder = getattr(writer_thread, "holder", None)
        if statement != "BEGIN IMMEDIATE" or holder is None:
            return
        if holder is first:
            first_inside.set()
            assert (second_ready if ordering == "sqlite-contention" else release_first).wait(WAIT)
        else:
            assert first_inside.is_set() and not release_first.is_set()
            if ordering == "sqlite-contention":
                raw = connection.connection.driver_connection
                raw.set_trace_callback(lambda sql: second_inside.set() if sql == "BEGIN IMMEDIATE" else None)
            else:
                second_inside.set()

    def after_writer_sql(connection, _cursor, statement, *_):
        if ordering != "sqlite-contention":
            return
        holder = getattr(writer_thread, "holder", None)
        if holder is first and statement.startswith("INSERT INTO document_versions "):
            first_staged.set()
            assert release_first.wait(WAIT)
        elif holder is second and statement == "BEGIN IMMEDIATE":
            connection.connection.driver_connection.set_trace_callback(None)
            second_lock.set()

    def after_join(cursor, ticket, attachment, reservation, **options):
        holder = next(holder for holder in holders.values() if holder.attachment is attachment)
        state = holder._dispatches[reservation.action_id]
        assert asyncio.current_task() is holder._owner_task
        assert state.task.done() and state.exit_disposition == "CLEAN"
        return real_link(cursor, ticket, attachment, reservation, **options)

    def consume_and_finalize(holder):
        async def run():
            chunks = await consume(holder, messages=PROMPT)
            outcome = OutcomeReader()
            for chunk in chunks:
                outcome.feed(chunk)
            assert holder.completion_decision.can_complete
            answers[holder] = outcome.finish().answer
            assert answers[holder]
            await finalize(holder, manager, key=f"result-{holder.authority.owner}", content=answers[holder])
            return chunks

        return asyncio.run(run())

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    monkeypatch.setattr(store, "link_evidence", after_join)
    sql_event.listen(database.engine, "before_cursor_execute", in_writer)
    sql_event.listen(database.engine, "after_cursor_execute", after_writer_sql)
    try:
        async with turn_pool(domain, 2) as pool:
            first_result = asyncio.wrap_future(pool.submit(consume_and_finalize, first))
            try:
                await reached(first_inside.is_set)
                second_result = asyncio.wrap_future(pool.submit(consume_and_finalize, second))
                await reached(second_inside.is_set)
                if ordering == "sqlite-contention":
                    assert not second_lock.is_set() and first_staged.is_set()
                    assert not (first_result.done() or second_result.done())
                    assert len(domain.arbiter.unresolved_leases) == 2
                    with store.inspect_snapshot() as raw:
                        assert counts(raw) == (0, 0, 0)
                else:
                    await asyncio.wait_for(second_result, WAIT)
                    assert not first_result.done()
                    assert len(domain.arbiter.unresolved_leases) == 1
            finally:
                second_ready.set()
                first_staged.set()
                release_first.set()
            first_chunks = await asyncio.wait_for(first_result, WAIT)
            second_chunks = await asyncio.wait_for(second_result, WAIT)
    finally:
        sql_event.remove(database.engine, "before_cursor_execute", in_writer)
        sql_event.remove(database.engine, "after_cursor_execute", after_writer_sql)

    if ordering == "sqlite-contention":
        assert second_lock.is_set()
    assert not domain.arbiter.unresolved_leases
    assert len({row[1].get_loop() for row in ownership.values()}) == 2
    assert len({row[2] for row in ownership.values()}) == 2
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (2, 2, 2)
        for holder, chunks, body in ((first, first_chunks, DOCUMENT_BODY), (second, second_chunks, second_body)):
            prepared, _, _ = ownership[holder]
            assert output_ids(chunks) == [prepared.resource.record_id]
            assert raw.execute(
                """SELECT d.owner, d.session_id, v.id, v.version_number, v.content
                   FROM documents d JOIN document_versions v ON v.document_id=d.id WHERE d.id=?""",
                (prepared.resource.record_id,),
            ).fetchone() == (holder.authority.owner, holder.authority.session_id, prepared.resource.revision, 1, body)
            (execution,) = inventory(raw, holder.authority, evidence, verify_result=manager.verify_durable_result)
            (operation,) = execution.operations
            assert operation.action_id == holder.invocation.journal.actions[0].action_id
            assert execution.control_state == "closed" and not execution.issues
            assert operation.disposition == "linked"
            assert operation.producer_commit_ref == operation.result_ref
            assert raw.execute("SELECT session_id, content FROM chat_messages WHERE id=?",
                               (f"result-{holder.authority.owner}",)).fetchone() == (
                holder.authority.session_id, answers[holder],
            )


@pytest.mark.parametrize("outcome", ["conflict", "queued-revoke", "queued-cancel"])
async def test_same_source_waits_before_durable_grant(native_env, host, monkeypatch, outcome):
    environment, domain = host
    _, database, store, _, path = environment
    project_session(environment, "s1", "alice", "alpha", project_owner="admin")
    first, source = document_turn(native_env, "first", _native_arbitration=domain)
    second, _ = document_turn(native_env, "second", source_id=source.message_id, _native_arbitration=domain)
    entered, allow_commit, committed, release_first = (threading.Event() for _ in range(4))
    starts, caller_tasks = [], {}
    real_commit = document_creation.commit_document_creation

    def at_writer(prepared):
        starts.append(prepared.authority.request_id)
        entered.set()
        assert allow_commit.wait(WAIT)
        result = real_commit(prepared)
        committed.set()
        assert release_first.wait(WAIT)
        return result

    async def tracked_second():
        caller_tasks["second"] = asyncio.current_task()
        return await consume(second, messages=PROMPT)

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    async with turn_pool(domain, 2) as pool:
        first_result = launch(pool, first)
        try:
            await reached(entered.is_set, first_result)
            second_result = asyncio.wrap_future(pool.submit(asyncio.run, tracked_second()))
            await reached(lambda: domain.arbiter.pending_count == 1)
            with store.inspect_snapshot() as raw:
                assert raw.execute("SELECT count(*) FROM b2_operations").fetchone() == (1,)
            assert len(domain.arbiter.unresolved_leases) == 1
            if outcome == "queued-revoke":
                allow_commit.set()
                await reached(committed.is_set, first_result)
                with closing(database.engine.raw_connection()) as raw:
                    revoke_project_member(raw, "alpha", "alice")
                    raw.commit()
            if outcome == "queued-cancel":
                task = caller_tasks["second"]
                task.get_loop().call_soon_threadsafe(task.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(second_result, WAIT)
                await reached(lambda: domain.arbiter.pending_count == 0)
                assert len(domain.arbiter.unresolved_leases) == 1
        finally:
            allow_commit.set()
            release_first.set()
        first_chunks = await asyncio.wait_for(first_result, WAIT)
        assert len(output_ids(first_chunks)) == 1, tool_results(first_chunks)
        if outcome != "queued-cancel":
            chunks = await asyncio.wait_for(second_result, WAIT)
            assert not output_ids(chunks)
            if outcome == "conflict":
                assert any("already committed" in chunk for chunk in chunks)
    assert starts == [first.authority.request_id]
    assert not second.invocation.journal.actions[0].operation_started
    assert not domain.arbiter.pending_count and not domain.arbiter.unresolved_leases
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (1, 1, 1)
        assert raw.execute("SELECT count(*) FROM b2_operations").fetchone() == (1,)


@pytest.mark.parametrize("fault", ["revoked", "source-changed", "cancelled"])
async def test_after_admission_refusal_precedes_any_durable_grant(native_env, host, monkeypatch, fault):
    environment, domain = host
    _, database, _, _, path = environment
    project_session(environment, "s1", "alice", "alpha", project_owner="admin")
    holder, source = document_turn(native_env, "entry-race", _native_arbitration=domain)
    admitted, release = threading.Event(), threading.Event()
    revalidate = holder._revalidate_native_admission
    starts = []

    def after_admission(state):
        admitted.set()
        assert release.wait(WAIT)
        if fault == "cancelled":
            asyncio.current_task().cancel()
        return revalidate(state)

    monkeypatch.setattr(holder, "_revalidate_native_admission", after_admission)
    monkeypatch.setattr(document_creation, "commit_document_creation", starts.append)
    async with turn_pool(domain, 1) as pool:
        result = launch(pool, holder)
        try:
            await reached(admitted.is_set)
            assert len(domain.arbiter.unresolved_leases) == 1
            with closing(database.engine.raw_connection()) as raw:
                if fault == "revoked":
                    revoke_project_member(raw, "alpha", "alice")
                elif fault == "source-changed":
                    raw.execute("UPDATE chat_messages SET content='changed' WHERE id=?", (source.message_id,))
                raw.commit()
        finally:
            release.set()
        if fault == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(result, WAIT)
        else:
            assert not output_ids(await asyncio.wait_for(result, WAIT))
    assert not starts and not domain.arbiter.unresolved_leases
    assert not holder.invocation.journal.actions[0].operation_started
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (0, 0, 0)
        assert raw.execute("SELECT count(*) FROM b2_operations").fetchone() == (0,)


@pytest.mark.parametrize("fault", ["lost-entry", "lost-commit", "unknown-cleanup", "writer-cancel"])
async def test_uncertainty_retains_exact_lease_and_durable_conflict(native_env, host, monkeypatch, fault):
    environment, domain = host
    _, database, store, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    holder, _ = document_turn(native_env, "uncertain", _native_arbitration=domain)
    starts = []
    real_commit, real_enter = document_creation.commit_document_creation, store.enter

    def commit(prepared):
        starts.append(prepared)
        result = real_commit(prepared)
        if fault == "lost-commit":
            raise OSError("Native commit acknowledgment unavailable")
        return result

    def fail_ack(stage):
        if stage == "after_commit":
            raise OSError("Entry acknowledgment unavailable")

    @contextmanager
    def enter(permit):
        with monkeypatch.context() as fault_patch:
            if permit.key != "invocation":
                fault_patch.setattr(store, "failpoint", fail_ack)
            with real_enter(permit) as cursor:
                yield cursor

    def lose_exit(*args):
        raise OSError("Joined exit acknowledgment unavailable")

    def cancel_writer(_connection, _cursor, statement, *_):
        if statement.startswith("INSERT INTO document_versions "):
            asyncio.current_task().cancel()

    monkeypatch.setattr(document_creation, "commit_document_creation", commit)
    if fault == "lost-entry":
        monkeypatch.setattr(store, "enter", enter)
    if fault == "unknown-cleanup":
        monkeypatch.setattr(holder, "dispatch_exited", lose_exit)

    if fault == "writer-cancel":
        sql_event.listen(database.engine, "after_cursor_execute", cancel_writer)
    try:
        async with turn_pool(domain, 1) as pool:
            result = launch(pool, holder)
            if fault == "writer-cancel":
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(result, WAIT)
            else:
                assert not output_ids(await asyncio.wait_for(result, WAIT))
    finally:
        if fault == "writer-cancel":
            sql_event.remove(database.engine, "after_cursor_execute", cancel_writer)
    (lease,) = domain.arbiter.unresolved_leases
    assert lease.task.done() and lease.owner.action_id == holder.invocation.journal.actions[0].action_id
    assert len(starts) == (0 if fault == "lost-entry" else 1)
    with read_only_database(path, allow_wal=True) as raw:
        (execution,) = inventory(raw, holder.authority, evidence)
        (operation,) = execution.operations
        assert execution.resumable is False and operation.entry_seq is not None
        assert operation.result_ref is None
        committed = fault in {"lost-commit", "unknown-cleanup"}
        assert bool(operation.producer_commit_ref) == committed
        assert counts(raw) == ((1, 1, 1) if committed else (0, 0, 0))


async def test_held_gate08_refuses_exact_approval_without_claiming(native_env, host, monkeypatch):
    environment, domain = host
    project_session(environment, "s1", "alice", "alpha")
    holder, _ = document_turn(native_env, "held-approval", _native_arbitration=domain)
    authority = holder.authority
    approvals = ToolApprovalStore()
    pending = approvals.create(
        owner=authority.owner, session_id=authority.session_id, workspace=authority.workspace,
        origin_run_id="held-refusal", tool_name="create_document", content=DOCUMENT_ARGS,
        external_untrusted_context_seen=False, capabilities=capabilities_for_action("create_document", DOCUMENT_ARGS),
        request_authority=authority, exact_only=True,
    )
    approval = approvals.consume(pending.approval_id, decision="approve",
                                 owner=authority.owner, session_id=authority.session_id)
    assert approval is not None
    execute = tool_execution.execute_tool_block

    async def dispatch_with_approval(block, **kwargs):
        return await execute(block, exact_approval=approval, **kwargs)

    starts = []
    monkeypatch.setattr(tool_execution, "execute_tool_block", dispatch_with_approval)
    monkeypatch.setattr(document_creation, "commit_document_creation", starts.append)
    async with turn_pool(domain, 1) as pool:
        chunks = await asyncio.wait_for(launch(pool, holder), WAIT)
    assert any("durable_dispatch_unavailable" in chunk for chunk in chunks)
    assert not starts and not approval._claimed
    assert not domain.arbiter.pending_count and not domain.arbiter.unresolved_leases


async def test_held_runtime_bounds_and_overload(native_env, host, monkeypatch):
    environment, domain = host
    _, _, store, _, path = environment
    project_session(environment, "s1", "alice", "alpha")
    with pytest.raises(Conflict, match="already owns"):
        _NativeDocumentArbitration(store, limits=LIMITS)
    holders = [document_turn(native_env, f"attempt-{index}", _native_arbitration=domain)[0] for index in range(5)]
    marked = {holder.authority.request_id: threading.Event() for holder in holders}
    release = threading.Event()
    real_commit = document_creation.commit_document_creation

    def at_writer(prepared):
        marked[prepared.authority.request_id].set()
        assert release.wait(WAIT)
        return real_commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    async with turn_pool(domain, 4) as pool:
        try:
            futures = [launch(pool, holder) for holder in holders[:2]]
            await reached(lambda: all(marked[holder.authority.request_id].is_set() for holder in holders[:2]),
                          *futures)
            futures.extend(launch(pool, holder) for holder in holders[2:4])
            await reached(lambda: domain.arbiter.pending_count == 2)
            assert len(domain.arbiter.unresolved_leases) == 2
            denied = await consume(holders[4], messages=PROMPT)
            assert any("Resource arbitration queue is full" in chunk for chunk in denied)
            assert not output_ids(denied)
            assert not any(marked[holder.authority.request_id].is_set() for holder in holders[2:])
        finally:
            release.set()
        async with asyncio.timeout(WAIT):
            for future in futures:
                chunks = await future
                assert len(output_ids(chunks)) == 1, tool_results(chunks)
    assert not marked[holders[4].authority.request_id].is_set()
    assert not domain.arbiter.unresolved_leases and not domain.arbiter.pending_count
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (4, 4, 4)


async def test_sqlite_contention_delays_cancellation_until_actual_writer_exit(native_env, host, monkeypatch):
    environment, domain = host
    _, database, store, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    holder, _ = document_turn(native_env, "cancel-while-contended", _native_arbitration=domain)
    entered, allow_begin, waiting_on_writer, cancel_delivered = (threading.Event() for _ in range(4))
    real_commit = document_creation.commit_document_creation
    writer_thread = threading.local()

    def commit(prepared):
        writer_thread.active = True
        entered.set()
        assert allow_begin.wait(WAIT)
        try:
            return real_commit(prepared)
        finally:
            writer_thread.active = False

    def trace_begin(connection, _cursor, statement, *_):
        if statement == "BEGIN IMMEDIATE" and getattr(writer_thread, "active", False):
            raw = connection.connection.driver_connection
            raw.set_trace_callback(lambda sql: waiting_on_writer.set() if sql == "BEGIN IMMEDIATE" else None)

    def clear_trace(connection, _cursor, statement, *_):
        if statement == "BEGIN IMMEDIATE" and getattr(writer_thread, "active", False):
            connection.connection.driver_connection.set_trace_callback(None)

    def cancel_owner():
        cancel_delivered.set()
        holder._owner_task.cancel()

    monkeypatch.setattr(document_creation, "commit_document_creation", commit)
    sql_event.listen(database.engine, "before_cursor_execute", trace_begin)
    sql_event.listen(database.engine, "after_cursor_execute", clear_trace)
    try:
        async with turn_pool(domain, 1) as pool:
            result = launch(pool, holder)
            try:
                await reached(entered.is_set)
                with closing(database.engine.raw_connection()) as lock_connection:
                    lock_connection.execute("BEGIN IMMEDIATE")
                    allow_begin.set()
                    await reached(waiting_on_writer.is_set)
                    holder._owner_task.get_loop().call_soon_threadsafe(cancel_owner)
                    assert not cancel_delivered.is_set()
                    assert len(domain.arbiter.unresolved_leases) == 1 and not result.done()
                    with store.inspect_snapshot() as raw:
                        assert counts(raw) == (0, 0, 0)
                    lock_connection.rollback()
            finally:
                allow_begin.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(result, WAIT)
    finally:
        sql_event.remove(database.engine, "before_cursor_execute", trace_begin)
        sql_event.remove(database.engine, "after_cursor_execute", clear_trace)
    assert cancel_delivered.is_set() and not domain.arbiter.unresolved_leases
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (1, 1, 1)
        (execution,) = inventory(raw, holder.authority, evidence)
        (operation,) = execution.operations
        assert operation.producer_commit_ref == operation.result_ref


async def test_bridge_holds_accepted_lease_at_close_and_refuses_excess_waiters():
    bridge = CrossLoopResourceArbiter(limits=LIMITS)
    owner = LeaseOwner("first", 1, "first")
    first = await asyncio.create_task(bridge.acquire("doc", CLAIMS, owner))

    def acquire(attempt, action, claims=CLAIMS):
        return asyncio.create_task(bridge.acquire("doc", claims, LeaseOwner(attempt, 1, action)))

    other = await acquire("other", "active", (("other-key", "write"),))
    same_attempt = acquire("first", "queued", (("another-key", "write"),))
    await reached(lambda: bridge.pending_count == 1)
    with pytest.raises(ResourceArbitrationOverloaded):
        await acquire("first", "too-many", (("further-key", "write"),))
    conflict = acquire("conflict", "queued")
    await reached(lambda: bridge.pending_count == 2)
    assert len(bridge.unresolved_leases) == 2
    with pytest.raises(ResourceArbitrationOverloaded):
        await acquire("overflow", "disjoint", (("further-key", "write"),))
    with pytest.raises(ValueError, match="Invalid or ambiguous"):
        await acquire("malformed", "action", (CLAIMS[0], CLAIMS[0]))
    bridge.close()
    for pending in (same_attempt, conflict):
        with pytest.raises(ResourceArbitrationUnavailable):
            await pending
    with pytest.raises(ResourceArbitrationUnavailable):
        await acquire("closed", "action")
    assert not bridge.pending_count and len(bridge.unresolved_leases) == 2
    wrong = CleanupReceipt(first, first.owner, other.task, "CLEAN")
    with pytest.raises(ValueError, match="does not match"):
        await bridge.settle(first, wrong)
    assert await bridge.settle(first, CleanupReceipt(first, first.owner, first.task, "CLEAN"))
    assert not await bridge.settle(other, CleanupReceipt(other, other.owner, other.task, "UNKNOWN"))
    assert bridge.unresolved_leases == (other,)


async def test_bridge_refuses_cancelled_or_failed_submission_and_retains_failed_settlement(monkeypatch):
    bridge = CrossLoopResourceArbiter(limits=LIMITS)
    owner = LeaseOwner("caller", 1, "action")
    loop = asyncio.get_running_loop()
    cancelled = asyncio.create_task(bridge.acquire("doc", CLAIMS, owner))
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert not bridge.unresolved_leases

    def fail_submission(*args, **kwargs):
        raise RuntimeError("submission unavailable")

    with monkeypatch.context() as broken:
        broken.setattr(loop, "call_soon_threadsafe", fail_submission)
        with pytest.raises(ResourceArbitrationUnavailable):
            await bridge.acquire("doc", CLAIMS, owner)
    lease = await asyncio.create_task(bridge.acquire("doc", CLAIMS, owner))
    receipt = CleanupReceipt(lease, owner, lease.task, "CLEAN")
    with monkeypatch.context() as broken:
        broken.setattr(loop, "call_soon_threadsafe", fail_submission)
        with pytest.raises(ResourceArbitrationUnavailable):
            await bridge.settle(lease, receipt)
    assert bridge.unresolved_leases == (lease,)
    assert await bridge.settle(lease, receipt)
    bridge.close()


@pytest.mark.parametrize("stop_at", ["pending", "offered"])
async def test_caller_loop_stop_withdraws_only_unaccepted_request(monkeypatch, stop_at):
    bridge = CrossLoopResourceArbiter(limits=LIMITS)
    loop = asyncio.new_event_loop()
    stop_before_accept = threading.Event()
    release = threading.Event()
    original_wait = bridge._wait_for_reply

    async def stop_after_offer(reply):
        lease = await original_wait(reply)
        if stop_at == "offered" and asyncio.get_running_loop() is loop:
            loop.stop()
            await asyncio.sleep(0)
        return lease

    def run_caller():
        child = loop.create_task(bridge.acquire("doc", CLAIMS, LeaseOwner("caller", 1, "action")))
        try:
            loop.run_forever()
            stop_before_accept.set()
            assert release.wait(WAIT)
            with pytest.raises(ResourceArbitrationUnavailable, match="withdrawn"):
                loop.run_until_complete(child)
        finally:
            loop.close()

    monkeypatch.setattr(bridge, "_wait_for_reply", stop_after_offer)
    blocker = None
    if stop_at == "pending":
        blocker = await asyncio.create_task(bridge.acquire("doc", CLAIMS, LeaseOwner("active", 1, "action")))
    with ThreadPoolExecutor(max_workers=1) as pool:
        caller = asyncio.wrap_future(pool.submit(run_caller))
        try:
            if blocker is not None:
                await reached(lambda: bridge.pending_count == 1)
                loop.call_soon_threadsafe(loop.stop)
            await reached(stop_before_accept.is_set)
            if blocker is not None:
                await reached(lambda: not bridge.pending_count)
                assert bridge.unresolved_leases == (blocker,)
                assert await bridge.settle(blocker, CleanupReceipt(blocker, blocker.owner, blocker.task, "CLEAN"))
            else:
                await reached(lambda: not bridge.unresolved_leases)
            lease = await asyncio.create_task(bridge.acquire("doc", CLAIMS, LeaseOwner("next", 1, "action")))
            assert await bridge.settle(lease, CleanupReceipt(lease, lease.owner, lease.task, "CLEAN"))
        finally:
            release.set()
        await asyncio.wait_for(caller, WAIT)
    bridge.close()


async def test_bridge_bounds_submissions_before_an_occupied_owner_loop_and_reports_shutdown():
    loop = asyncio.new_event_loop()
    bridge_ready, owner_occupied, free_owner = (threading.Event() for _ in range(3))
    bridges = []

    def occupy_owner():
        owner_occupied.set()
        assert free_owner.wait(WAIT)
        loop.stop()

    async def setup():
        bridge = CrossLoopResourceArbiter(limits=LIMITS)
        bridges.append(bridge)
        bridge_ready.set()
        loop.call_soon(occupy_owner)

    def run_owner():
        loop.create_task(setup())
        try:
            loop.run_forever()
        finally:
            loop.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        host_loop = asyncio.wrap_future(pool.submit(run_owner))
        try:
            await reached(bridge_ready.is_set)
            await reached(owner_occupied.is_set)
            bridge, = bridges
            requests = [asyncio.create_task(bridge.acquire("doc", CLAIMS, LeaseOwner(str(i), 1, "action")))
                        for i in range(8)]
            await reached(lambda: sum(request.done() for request in requests) == 4)
            for request in requests[4:]:
                with pytest.raises(ResourceArbitrationOverloaded, match="submissions are full"):
                    await request
        finally:
            free_owner.set()
        await asyncio.wait_for(host_loop, WAIT)
        for request in requests[:4]:
            with pytest.raises(ResourceArbitrationUnavailable, match="arbiter loop stopped"):
                await request
        with pytest.raises(ResourceArbitrationUnavailable, match="arbiter loop stopped"):
            await bridge.acquire("doc", CLAIMS, LeaseOwner("late", 1, "action"))
