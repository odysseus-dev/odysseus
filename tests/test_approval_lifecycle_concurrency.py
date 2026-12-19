"""Deterministic races around the real store, claim and dispatcher gates."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import pickle
import threading

import pytest

from src import tool_approvals, tool_execution
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_types import ToolBlock
from tests.test_browser_resource_identity import producer, observed  # noqa: F401
from tests.approval_security_helpers import security_admin  # noqa: F401


@pytest.fixture
def case(security_admin):
    tmp_path = security_admin
    authority = RequestAuthority("lifecycle", "alice", "thread", str(tmp_path),
                                 (OperationGrant("get_workspace"),))
    return authority, "write_file", "effect.txt\nprotected"


def pending(case, store=None):
    authority, tool, content = case
    store = store or ToolApprovalStore()
    record = store.create(owner=authority.owner, session_id=authority.session_id, origin_run_id="run",
        tool_name=tool, content=content, workspace=authority.workspace, request_authority=authority,
        external_untrusted_context_seen=True, capabilities=capabilities_for_action(tool, content))
    return store, record


def consume(store, record, **kwargs):
    return store.consume(record.approval_id, owner=record.owner, session_id=record.session_id,
                         decision="approve", allow_continuation=False, **kwargs)


def exact(case):
    store, record = pending(case)
    return consume(store, record)


def match(case):
    authority, tool, content = case
    return dict(owner=authority.owner, session_id=authority.session_id, tool_name=tool,
                content=content, workspace=authority.workspace)


async def dispatch(case, grant):
    authority, tool, content = case
    return await tool_execution.execute_tool_block(ToolBlock(tool, content), owner=authority.owner,
        session_id=authority.session_id, workspace=authority.workspace, request_authority=authority,
        exact_approval=grant, security_context=ToolRunSecurityContext(external_untrusted_context_seen=True))


@pytest.mark.parametrize("operation", ["consume", "claim"])
def test_two_thread_barrier_competitors_have_one_winner(case, operation):
    store, record = pending(case)
    grant = consume(store, record) if operation == "claim" else None
    barrier = threading.Barrier(3, timeout=5)
    def compete():
        barrier.wait()
        return grant.claim(**match(case)) if grant is not None else consume(store, record)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete) for _ in range(2)]
        barrier.wait()
        results = [future.result(timeout=5) for future in futures]
    assert sum(bool(result) for result in results) == 1


async def test_competing_dispatch_while_winner_backend_is_held(case, monkeypatch):
    grant = exact(case)
    entered, release = asyncio.Event(), asyncio.Event()
    attempts = []
    async def backend(*args, **kwargs):
        attempts.append(1)
        entered.set()
        await release.wait()
        return "protected", {"exit_code": 0}
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", backend)
    winner = asyncio.create_task(dispatch(case, grant))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        _, loser = await dispatch(case, grant)
        assert loser.get("blocked") is True and attempts == [1]
        assert grant._claimed and not winner.done()
    finally:
        release.set()
        await winner
    _, replay = await dispatch(case, grant)
    assert replay.get("blocked") is True and attempts == [1]


@pytest.mark.parametrize("outcome", ["failure", "exception", "cancel"])
async def test_claim_remains_spent_after_backend_failure_or_cancellation(case, monkeypatch, outcome):
    grant = exact(case)
    entered = asyncio.Event()
    attempts = []
    async def backend(*args, **kwargs):
        attempts.append(1)
        entered.set()
        if outcome == "cancel":
            await asyncio.Future()
        if outcome == "exception":
            raise RuntimeError("controlled backend failure")
        return "failed", {"exit_code": 1, "error": "controlled failure"}
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", backend)
    task = asyncio.create_task(dispatch(case, grant))
    await asyncio.wait_for(entered.wait(), 5)
    if outcome == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome == "exception":
        with pytest.raises(RuntimeError, match="controlled backend"):
            await task
    else:
        _, result = await task
        assert result["exit_code"] == 1
    assert grant._claimed
    _, replay = await dispatch(case, grant)
    assert replay.get("blocked") is True and attempts == [1]


async def test_cancel_before_consumption_leaves_pending_decision_available(case):
    store, record = pending(case)
    ready, release = asyncio.Event(), asyncio.Event()
    async def decision():
        ready.set()
        await release.wait()
        return consume(store, record)
    task = asyncio.create_task(decision())
    await asyncio.wait_for(ready.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.peek(record.approval_id) is record
    assert consume(store, record) is not None


async def test_cancel_after_consumption_before_claim_does_not_invoke_backend(case, producer, monkeypatch):
    from src import browser_identity
    await observed(producer)
    authority = RequestAuthority("lifecycle", "alice", "thread", case[0].workspace,
                                 (OperationGrant("private_browser"),))
    browser_case = (authority, "private_browser", '{"action":"session_info"}')
    store, record = pending(browser_case)
    grant = consume(store, record)
    entered, release = asyncio.Event(), asyncio.Event()
    original = tool_execution.revalidate_browser_operation
    async def held_validation(bound):
        await original(bound)
        entered.set()
        await release.wait()
    monkeypatch.setattr(tool_execution, "revalidate_browser_operation", held_validation)
    attempts = []
    async def backend(*args, **kwargs):
        attempts.append(1)
        return "metadata", {"exit_code": 0}
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", backend)
    task = asyncio.create_task(dispatch(browser_case, grant))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.peek(record.approval_id) is None and not grant._claimed and attempts == []
    release.set()
    _, result = await dispatch(browser_case, grant)
    assert result["exit_code"] == 0 and grant._claimed and attempts == [1]


@pytest.mark.parametrize("offset", [0, 1])
def test_expired_pending_identifier_cannot_be_consumed(case, monkeypatch, offset):
    store, record = pending(case, ToolApprovalStore(ttl_seconds=1))
    monkeypatch.setattr(tool_approvals.time, "time", lambda: record.expires_at + offset)
    assert consume(store, record) is None
    assert store.peek(record.approval_id) is None


def test_pending_expiring_while_consumer_waits_for_lock_is_denied(case, monkeypatch):
    store, record = pending(case, ToolApprovalStore(ttl_seconds=1))
    clock = [record.expires_at - .25]
    monkeypatch.setattr(tool_approvals.time, "time", lambda: clock[0])
    entered, release = threading.Event(), threading.Event()
    real_lock = store._lock
    class QueuedLock:
        def __enter__(self):
            entered.set()
            assert release.wait(5), "test did not release queued consumer"
            return real_lock.__enter__()
        def __exit__(self, *args):
            return real_lock.__exit__(*args)
    # Preserve the real exclusion lock; control only time spent queued before
    # acquisition. Both old and corrected code reach the same barrier.
    store._lock = QueuedLock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(consume, store, record)
        try:
            assert entered.wait(5)
            clock[0] = record.expires_at
        finally:
            release.set()
        result = future.result(timeout=5)
    assert result is None, "expired decision was authorized using a pre-lock timestamp"


def test_pending_ttl_does_not_renew_consumed_identifiers(case, monkeypatch):
    store, record = pending(case, ToolApprovalStore(ttl_seconds=1))
    grant = consume(store, record)
    monkeypatch.setattr(tool_approvals.time, "time", lambda: record.expires_at + 1)
    assert consume(store, record) is None
    # Existing TTL is a deadline for the user's decision, not a new execution
    # deadline for the already authorized in-memory invocation.
    assert grant.claim(**match(case))
    assert not grant.claim(**match(case))


def test_similar_pending_actions_supersede_without_aliasing(case):
    store, first = pending(case)
    changed = (case[0], case[1], case[2] + "-other")
    _, second = pending(changed, store)
    assert first.approval_id != second.approval_id
    assert consume(store, first) is None
    grant = consume(store, second)
    assert not grant.claim(**match(case))
    assert grant.claim(**match(changed))


async def test_mismatch_then_valid_request_executes_once(case):
    from pathlib import Path
    tmp_path = Path(case[0].workspace)
    grant = exact(case)
    changed = (case[0], case[1], "changed.txt\nprotected")
    _, denied = await dispatch(changed, grant)
    assert denied.get("blocked") is True and not grant._claimed
    assert not (tmp_path / "changed.txt").exists()
    _, result = await dispatch(case, grant)
    assert result["exit_code"] == 0 and (tmp_path / "effect.txt").read_text().strip() == "protected"
    _, replay = await dispatch(case, grant)
    assert replay.get("blocked") is True


def test_restoring_authority_or_public_card_cannot_restore_spent_approval(case):
    store, record = pending(case)
    grant = consume(store, record)
    assert grant.claim(**match(case))
    restored = RequestAuthority.from_dict(json.loads(json.dumps(case[0].to_dict())))
    assert not grant.claim(**match((restored, case[1], case[2])))
    public = json.loads(json.dumps(record.public_payload()))
    assert store.consume(public["approval_id"], owner="alice", session_id="thread", decision="approve") is None
    with pytest.raises((TypeError, pickle.PicklingError)):
        pickle.dumps(grant)


def test_retirement_invalidates_pending_identifiers_but_not_issued_capabilities(case):
    store, record = pending(case)
    assert store.retire_for_session(owner="alice", session_id="thread")
    assert consume(store, record) is None
    store, record = pending(case)
    grant = consume(store, record)
    assert store.retire_for_session(owner="alice", session_id="thread") is False
    # Retirement currently handles pending cards only. It is not a session
    # revocation API for already-issued capabilities or active runs.
    assert grant.claim(**match(case))


def test_session_deletion_is_not_low_level_capability_revocation(case, tmp_path, monkeypatch):
    """Characterize an existing integration limit, without a fake deletion."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import core.database as database
    import core.session_manager as sessions
    engine = create_engine(f"sqlite:///{tmp_path / 'session-test.db'}")
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(sessions, "SessionLocal", factory)
    try:
        with factory() as db:
            db.add(database.Session(id="thread", owner="alice", name="disposable",
                                    endpoint_url="https://unused.invalid", model="test"))
            db.commit()
        manager = sessions.SessionManager()
        store, record = pending(case)
        assert manager.delete_session("thread")
        with pytest.raises(KeyError):
            manager.get_session("thread")
        # Session deletion has no approval-store hook. HTTP ingress checks the
        # live session first; trusted low-level callers must own cancellation.
        assert store.peek(record.approval_id) is record
        grant = consume(store, record)
        assert grant.claim(**match(case))
    finally:
        engine.dispose()
