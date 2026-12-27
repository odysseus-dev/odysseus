"""Order policy publication and real held effects on independent SQLite writers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys
import threading
from time import monotonic

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy.exc import OperationalError

from src import tool_execution
from src.agent_runtime import document_creation
from src.agent_runtime.durability.inspection import inventory, read_only_database
from src.agent_runtime.tool_policy_authority import (
    ToolAuthorizationRevokedError,
    disable_tool_in_db,
    get_tool_policy_record,
    initialize_tool_policy,
)
from tests.test_hv2_b5_l_original_owner import host, launch, reached
from tests.test_hv2_native_document_concurrency import (
    PROMPT,
    WAIT,
    counts,
    document_turn,
    native_env,
    output_ids,
    project_session,
)
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action
from tests.test_hv2_integration_canonical_runtime import DOCUMENT_ARGS, consume


@pytest.fixture
def policy_host(host, monkeypatch, tmp_path):
    environment, domain = host
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    initialize_tool_policy(environment[1].engine, settings_path=tmp_path / "absent-settings.json")
    project_session(environment, "s1", "alice", "alpha")
    return environment, domain


def _entry(store, holder):
    with store.inspect_snapshot() as raw:
        return raw.execute(
            "SELECT grant_seq, entry_seq, evidence_refs FROM b2_operations WHERE journal_invocation_id=?",
            (holder.journal_invocation_id,),
        ).fetchone()


def _disable(path):
    with closing(sqlite3.connect(path, timeout=WAIT)) as raw:
        epoch = disable_tool_in_db(raw, "create_document", disabled_by="review-admin")
        raw.commit()
        return epoch


async def test_enabled_held_exact_approval_refuses_once_without_effect(policy_host, native_env, monkeypatch):
    environment, domain = policy_host
    _, _, store, _, _ = environment
    holder, _ = document_turn(native_env, "held-unclaimed-approval", _native_arbitration=domain)
    authority = holder.authority
    approvals = ToolApprovalStore()
    pending = approvals.create(
        owner=authority.owner, session_id=authority.session_id, workspace=authority.workspace,
        origin_run_id="held-policy-refusal", tool_name="create_document", content=DOCUMENT_ARGS,
        external_untrusted_context_seen=False, capabilities=capabilities_for_action("create_document", DOCUMENT_ARGS),
        request_authority=authority, exact_only=True,
    )
    approval = approvals.consume(pending.approval_id, decision="approve",
                                 owner=authority.owner, session_id=authority.session_id)
    assert approval is not None
    starts = []
    execute = tool_execution.execute_tool_block

    async def dispatch(block, **kwargs):
        return await execute(block, exact_approval=approval, **kwargs)

    monkeypatch.setattr(tool_execution, "execute_tool_block", dispatch)
    monkeypatch.setattr(document_creation, "commit_document_creation", starts.append)
    with ThreadPoolExecutor(max_workers=1) as pool:
        chunks = await asyncio.wait_for(launch(pool, holder), WAIT)
    results = [json.loads(chunk[6:]) for chunk in chunks
               if chunk.startswith("data: {") and '"type": "tool_output"' in chunk]
    assert [result.get("failure_kind") for result in results] == ["durable_dispatch_unavailable"]
    assert not approval._claimed and not starts and not domain.arbiter.unresolved_leases
    assert _entry(store, holder) is None
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (0, 0, 0)


@pytest.mark.parametrize("publisher", ["admin-connection", "admin-subprocess"])
async def test_committed_disable_beats_entered_native_writer(policy_host, native_env, monkeypatch, publisher):
    environment, domain = policy_host
    _, _, store, evidence, path = environment
    holder, _ = document_turn(native_env, "admin-first", _native_arbitration=domain)
    entered, release = threading.Event(), threading.Event()
    real_commit = document_creation.commit_document_creation
    stale, starts, refused = [], [], []

    def commit(prepared):
        stale.append(prepared.policy_epoch)
        entered.set()
        assert release.wait(WAIT)
        try:
            return real_commit(prepared)
        except ToolAuthorizationRevokedError as exc:
            refused.append((exc.expected_epoch, exc.current_epoch))
            raise

    monkeypatch.setattr(document_creation, "commit_document_creation", commit)
    monkeypatch.setattr(document_creation, "_stage_document_creation", lambda *a, **kw: starts.append(kw))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = launch(pool, holder)
        try:
            await reached(entered.is_set)
            grant, entry, linked = _entry(store, holder)
            assert grant < entry and linked is None
            if publisher == "admin-subprocess":
                code = """
import os
import sqlite3
import sys
from contextlib import closing
from src.agent_runtime.tool_policy_authority import disable_tool_in_db
with closing(sqlite3.connect(sys.argv[1], timeout=float(sys.argv[2]))) as raw:
    epoch = disable_tool_in_db(raw, 'create_document', disabled_by='review-child')
    raw.commit()
print(os.getpid(), epoch)
"""
                child = await asyncio.to_thread(
                    subprocess.run, [sys.executable, "-B", "-c", code, str(path), str(WAIT)],
                    timeout=WAIT, capture_output=True, text=True,
                )
                assert child.returncode == 0, child.stderr
                child_pid, epoch = map(int, child.stdout.split())
                assert child_pid != os.getpid()
            else:
                epoch = _disable(path)
            with store.inspect_snapshot() as raw:
                record = get_tool_policy_record(raw, "create_document")
                assert record.is_disabled and record.global_policy_epoch == epoch == stale[0] + 1
                assert counts(raw) == (0, 0, 0)
        finally:
            release.set()
        assert not output_ids(await asyncio.wait_for(future, WAIT))
    assert refused == [(stale[0], epoch)]
    assert not starts and not holder.invocation.journal.actions[0].operation_started
    assert _entry(store, holder) == (grant, entry, None)
    assert len(domain.arbiter.unresolved_leases) == 1
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (0, 0, 0)
        operation, = inventory(raw, holder.authority, evidence)[0].operations
        assert operation.start_evidence == "entry_authorized" and operation.result_ref is None


async def test_native_writer_commits_before_waiting_admin_disable(policy_host, native_env, monkeypatch):
    environment, domain = policy_host
    _, _, store, _, path = environment
    first, _ = document_turn(native_env, "native-first", _native_arbitration=domain)
    next_holder, _ = document_turn(native_env, "native-after-revoke", _native_arbitration=domain)
    authorized, admin_begin, admin_acquired, release = (threading.Event() for _ in range(4))
    witness_seen, starts = [], []
    stage = document_creation._stage_document_creation

    def stage_while_holding_writer(*args, **kwargs):
        starts.append(kwargs["doc_id"])
        stage(*args, **kwargs)
        authorized.set()
        assert release.wait(WAIT)

    def administer():
        with closing(sqlite3.connect(path, timeout=WAIT)) as raw:
            raw.set_trace_callback(lambda sql: admin_begin.set() if sql == "BEGIN IMMEDIATE" else None)
            raw.execute("BEGIN IMMEDIATE")
            admin_acquired.set()
            witness_seen.append(counts(raw))
            epoch = disable_tool_in_db(raw, "create_document", disabled_by="ordered-admin")
            raw.commit()
            return epoch

    monkeypatch.setattr(document_creation, "_stage_document_creation", stage_while_holding_writer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        native = launch(pool, first)
        try:
            await reached(authorized.is_set)
            admin = asyncio.wrap_future(pool.submit(administer))
            await reached(admin_begin.is_set)
            assert not admin_acquired.is_set()
            assert not admin.done() and not native.done()
            with store.inspect_snapshot() as raw:
                assert counts(raw) == (0, 0, 0)
                assert not get_tool_policy_record(raw, "create_document").is_disabled
        finally:
            release.set()
        assert await asyncio.wait_for(admin, WAIT) == 2
        assert output_ids(await asyncio.wait_for(native, WAIT)) == starts
        assert not output_ids(await asyncio.wait_for(launch(pool, next_holder), WAIT))
    assert witness_seen == [(1, 1, 1)]
    assert len(starts) == 1 and _entry(store, next_holder) is None
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (1, 1, 1)
        assert get_tool_policy_record(raw, "create_document").is_disabled


async def test_twenty_contenders_bound_admission_and_sqlite_timeout(policy_host, native_env, monkeypatch, record_property):
    environment, domain = policy_host
    _, database, store, evidence, path = environment
    contenders = [
        document_turn(native_env, f"contender-{idx}", _native_arbitration=domain)
        for idx in range(20)
    ]
    holders = [holder for holder, _ in contenders]
    short, long, cancelled, _ = holders[:4]
    before_writer = {holder.authority.request_id: threading.Event() for holder in (short, long)}
    wait_begun = {key: threading.Event() for key in before_writer}
    execute, stage = document_creation.commit_document_creation, document_creation._stage_document_creation
    release, timed_out = threading.Event(), threading.Event()
    context = threading.local()
    timings, starts = [], []
    short_id = short.authority.request_id
    # Explicit per-checkout test budget. The production connection settings are unchanged.
    short_budget_ms = 125
    long_budget_ms = 3000

    def commit(prepared):
        key = prepared.authority.request_id
        if key not in before_writer:
            return execute(prepared)
        context.key = key
        try:
            before_writer[key].set()
            assert release.wait(WAIT)
            try:
                return execute(prepared)
            except OperationalError as exc:
                if key == short_id and exc.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    timings.append(monotonic() - context.begin_time)
                    timed_out.set()
                raise
        finally:
            del context.key

    def before_sql(connection, cursor, statement, *_):
        key = getattr(context, "key", None)
        if key is not None and statement == "BEGIN IMMEDIATE":
            raw = connection.connection.driver_connection
            old_budget = raw.execute("PRAGMA busy_timeout").fetchone()[0]
            cursor.execute(f"PRAGMA busy_timeout={short_budget_ms if key == short_id else long_budget_ms}")
            # Trace notification at real SQLite entry. Restore the pooled checkout
            # through its existing check-in path after the result or SQLite error.
            connection.info["f01_busy_timeout"] = old_budget
            def trace(sql):
                if sql == "BEGIN IMMEDIATE":
                    context.begin_time = monotonic()
                    wait_begun[key].set()
            raw.set_trace_callback(trace)

    def reset_sqlite(raw, connection_record):
        old_budget = connection_record.info.pop("f01_busy_timeout", None)
        if old_budget is not None:
            raw.set_trace_callback(None)
            raw.execute(f"PRAGMA busy_timeout={old_budget}")

    def record_stage(*args, **kwargs):
        starts.append(kwargs["doc_id"])
        return stage(*args, **kwargs)

    monkeypatch.setattr(document_creation, "commit_document_creation", commit)
    monkeypatch.setattr(document_creation, "_stage_document_creation", record_stage)
    sql_event.listen(database.engine, "before_cursor_execute", before_sql)
    sql_event.listen(database.engine, "checkin", reset_sqlite)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            active = [launch(pool, holder) for holder in holders[:2]]
            pending = []
            try:
                await reached(lambda: all(event.is_set() for event in before_writer.values()))
                pending = [launch(pool, holder) for holder in holders[2:4]]
                await reached(lambda: domain.arbiter.pending_count == 2)
                assert len(domain.arbiter.unresolved_leases) == 2
                denied = await asyncio.wait_for(
                    asyncio.gather(*(consume(holder, messages=PROMPT) for holder in holders[4:])), WAIT,
                )
                assert len(denied) == 16
                overload_reasons = ("Resource arbitration queue is full",
                                    "Resource arbitration submissions are full")
                assert all(any(reason in chunk for chunk in result for reason in overload_reasons)
                           and not output_ids(result) for result in denied)
                assert all(_entry(store, holder) is None for holder in holders[4:])
                task = cancelled._owner_task
                task.get_loop().call_soon_threadsafe(task.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(pending[0], WAIT)
                await reached(lambda: domain.arbiter.pending_count == 1)
                with closing(sqlite3.connect(path, timeout=WAIT)) as blocker:
                    blocker.execute("BEGIN IMMEDIATE")
                    try:
                        release.set()
                        await reached(lambda: all(event.is_set() for event in wait_begun.values()))
                        await reached(timed_out.is_set)
                    finally:
                        blocker.rollback()
                result = await asyncio.wait_for(asyncio.gather(*active, pending[1]), WAIT)
            finally:
                release.set()
                await asyncio.gather(*active, *pending, return_exceptions=True)
    finally:
        sql_event.remove(database.engine, "before_cursor_execute", before_sql)
        sql_event.remove(database.engine, "checkin", reset_sqlite)

    assert short_budget_ms / 1000 <= timings[0] < long_budget_ms / 1000
    record_property("sqlite_busy_wait_seconds", round(timings[0], 6))
    record_property("sqlite_busy_timeout_ms", short_budget_ms)
    record_property("contention_attempts", json.dumps({"active": 2, "pending": 2, "overloaded": 16}))
    assert not output_ids(result[0])
    assert len(output_ids(result[1])) == len(output_ids(result[2])) == 1
    assert set(output_ids(result[1]) + output_ids(result[2])) == set(starts)
    assert not short.invocation.journal.actions[0].operation_started
    assert not domain.arbiter.pending_count and len(domain.arbiter.unresolved_leases) == 1
    with closing(sqlite3.connect(path, timeout=WAIT)) as reopened:
        reopened.execute("BEGIN IMMEDIATE")
        assert counts(reopened) == (2, 2, 2)
        reopened.rollback()
    with read_only_database(path, allow_wal=True) as raw:
        interrupted = next(item for item in inventory(raw, short.authority, evidence)
                           if item.logical_execution_id == short.cursor.logical_execution_id)
        operation, = interrupted.operations
        assert operation.start_evidence == "entry_authorized" and operation.result_ref is None

    # Exercise the Store fence independently of the retained in-memory lease.
    duplicate, _ = document_turn(native_env, "busy-duplicate", source_id=contenders[0][1].message_id)
    duplicate_result = await consume(duplicate, messages=PROMPT)
    assert any("Unresolved durable operation conflict" in chunk for chunk in duplicate_result)
    assert not output_ids(duplicate_result)
