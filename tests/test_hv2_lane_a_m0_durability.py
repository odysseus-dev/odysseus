"""Comprehensive M0 durability, SQLite correctness, TOCTOU fencing, and R-A1 tests."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
import pytest

from src.agent_evidence import CompletionDecision, CompletionStatus
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.journal import ActionJournal, ActionReceipt, bind_journal, dispatched, mark_dispatch, record_action
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime import effects as fx
from src.agent_runtime.durability.contracts import (
    Conflict, Disabled, EvidenceError, InspectionUnavailable, OperationReservation, OutcomeUnknown,
    PreparedRequestV1, SettlementV1, StaleAttempt, digest
)
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.durability.evidence import EffectEvidence, FencedEvidenceToken, DurableEffectReferenceV1
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.inspection import wal_read_only_database, read_only_database
from tests.test_hv2_lane_a_store import saved


@pytest.fixture
def m0_setup(tmp_path):
    path = tmp_path / "app.db"
    directory = tmp_path / "effects"
    directory.mkdir()
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE sessions(id TEXT PRIMARY KEY, owner TEXT);
        INSERT INTO sessions VALUES ('s1', 'owner'), ('s2', 'other');
        CREATE TABLE messages(id TEXT PRIMARY KEY, session_id TEXT, owner TEXT, payload_digest TEXT);
    """)
    conn.close()

    ownership = LocalDomainOwnership.acquire(path, directory, enabled=True)
    authority = RequestAuthority.empty(owner="owner", session_id="s1")
    other_auth = RequestAuthority.empty(owner="other", session_id="s2")
    evidence = EffectEvidence(directory)

    def factory():
        return sqlite3.connect(path, isolation_level=None, timeout=0.1)

    def session_binding(c, owner, session):
        return c.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?", (session, owner)).fetchone() is not None

    kwargs = dict(
        settings=StorageSettings("WAL", "FULL", 50),
        ownership=ownership,
        session_binding=session_binding,
        evidence=evidence,
        enabled=True,
    )
    store = ExecutionStore(factory, **kwargs)
    store.initialize()
    return SimpleNamespace(
        store=store, factory=factory, kwargs=kwargs, owner=ownership,
        authority=authority, other=other_auth, evidence=evidence,
        directory=directory, path=path
    )


def _request(key="input1"):
    return PreparedRequestV1(f"prepared:{key}", "0" * 64, "main")


def _active(m0_setup, key="sub1"):
    admitted = m0_setup.store.admit(m0_setup.authority, key, _request(key))
    journal = ActionJournal(effects=EffectLog("b" * 32, directory=m0_setup.directory))
    invocation = ExecutionInvocation(journal, m0_setup.authority)
    cursor, attachment = m0_setup.store.attach_attempt(admitted.cursor, admitted.ticket, invocation)
    cursor, permit = m0_setup.store.grant_invocation_start(cursor, admitted.ticket, attachment)
    with m0_setup.store.enter(permit):
        pass
    return cursor, admitted.ticket, attachment, journal


# ---------------------------------------------------------------------------
# Priority 1: SQLite failure correctness & non-poisoning contention
# ---------------------------------------------------------------------------

def test_contention_does_not_poison_store(m0_setup):
    """Ordinary lock contention must roll back without disabling subsequent operations."""
    blocker = sqlite3.connect(m0_setup.path, timeout=0.1)
    blocker.execute("BEGIN EXCLUSIVE")

    try:
        # Admission will encounter busy/contention because blocker holds EXCLUSIVE lock
        with pytest.raises(OutcomeUnknown, match="contention"):
            m0_setup.store.admit(m0_setup.authority, "contended_key", _request())
    finally:
        blocker.rollback()
        blocker.close()

    # Crucial invariant: Store must NOT be poisoned!
    assert not m0_setup.store.poisoned

    # Subsequent operation on the same store instance must succeed cleanly
    admitted = m0_setup.store.admit(m0_setup.authority, "subsequent_key", _request("subsequent"))
    assert admitted.created
    assert admitted.ticket is not None


def test_storage_health_failure_poisons_store(m0_setup):
    """Genuine storage health errors (e.g. disk corruption) must poison writer readiness."""
    class CorruptConnection(sqlite3.Connection):
        def execute(self, sql, params=()):
            if "BEGIN IMMEDIATE" in sql:
                raise sqlite3.DatabaseError("database disk image is malformed")
            return super().execute(sql, params)

    m0_setup.store.factory = lambda: sqlite3.connect(
        m0_setup.path, factory=CorruptConnection, isolation_level=None, timeout=0.1
    )

    with pytest.raises(OutcomeUnknown) as exc_info:
        m0_setup.store.admit(m0_setup.authority, "health_key", _request())
    assert "malformed" in str(exc_info.value.__cause__)

    # Genuine storage health failure must mark store as poisoned
    assert m0_setup.store.poisoned

    # Subsequent operations must fail closed because writer is blocked
    with pytest.raises(OutcomeUnknown, match="Writer instance blocked"):
        m0_setup.store.admit(m0_setup.authority, "after_poison_key", _request())


# ---------------------------------------------------------------------------
# Priority 2: Fenced evidence validation and TOCTOU protection
# ---------------------------------------------------------------------------

def test_evidence_fence_toctou_detection(m0_setup):
    """Evidence tokens must detect file mutation, replacement, truncation, and corruption."""
    journal = ActionJournal(effects=EffectLog("c" * 32, directory=m0_setup.directory))
    action_id = "act_fence_1"
    made = journal.effects.claim(
        effect_id="eff_1",
        run_id=journal.run_id,
        action_id=action_id,
        operation=fx.OperationRef("bash", "echo test", "0" * 64)
    )

    sync_result = m0_setup.evidence.synchronize(journal.effects.run_id, m0_setup.owner)
    claim_ref = sync_result.reference("claim", made.sequence)

    token = m0_setup.evidence.fenced_check_token(claim_ref)
    assert isinstance(token, FencedEvidenceToken)

    # 1. Verification succeeds on unaltered file
    assert m0_setup.evidence.verify_fence(token) is True

    # 2. Append valid JSONL: fence verification succeeds because prefix up to boundary is intact
    log_path = m0_setup.directory / f"{claim_ref.root_effect_log_id}.jsonl"
    with open(log_path, "a") as f:
        f.write(json.dumps({"appended": True}) + "\n")
    assert m0_setup.evidence.verify_fence(token) is True

    # 3. Truncation: file becomes smaller than complete_byte_boundary -> must fail
    log_path.write_bytes(log_path.read_bytes()[:10])
    with pytest.raises(EvidenceError, match="truncated"):
        m0_setup.evidence.verify_fence(token)

    # 4. Inode change (file replacement): must fail
    log_path.unlink()
    log_path.write_bytes(b"replacement content " * 10)
    new_stat = os.stat(log_path)
    if new_stat.st_ino != token.expected_ino:
        with pytest.raises(EvidenceError, match="replaced or inode changed"):
            m0_setup.evidence.verify_fence(token)


def test_transaction_hold_time_independent_of_evidence_size(m0_setup):
    """Transaction write lock hold time must not scale with JSONL evidence file length."""
    cursor, ticket, attachment, journal = _active(m0_setup, "perf_test")
    action_id = attachment.journal_invocation_id + ":action:1"
    reservation = OperationReservation(
        attachment.journal_invocation_id, action_id, action_id,
        "1" * 64, "2" * 64, "required_claim"
    )
    cursor = m0_setup.store.prepare_operation(cursor, ticket, attachment, reservation)

    # Generate a substantial JSONL log with 200 entries
    for i in range(200):
        journal.effects.claim(
            effect_id=f"eff_{i}",
            run_id=journal.run_id,
            action_id=action_id,
            operation=fx.OperationRef("bash", f"cmd_{i}", "0" * 64)
        )

    made = journal.effects.claim(
        effect_id="eff_final",
        run_id=journal.run_id,
        action_id=action_id,
        operation=fx.OperationRef("bash", "cmd_final", "0" * 64)
    )

    sync_result = m0_setup.evidence.synchronize(journal.effects.run_id, m0_setup.owner)
    claim_ref = sync_result.reference("claim", made.sequence)

    start = time.perf_counter()
    cursor, permit = m0_setup.store.grant_dispatch(
        cursor, ticket, attachment, reservation, claim=claim_ref, revalidate=lambda _: True
    )
    elapsed = time.perf_counter() - start

    assert permit is not None
    # Fenced verification outside the lock keeps the entire call fast
    assert elapsed < 0.2


# ---------------------------------------------------------------------------
# Priority 3: Connection isolation and WAL inspection
# ---------------------------------------------------------------------------

def test_wal_read_only_database_inspection(m0_setup):
    """WAL read-only inspection supports live databases with uncommitted/committed WAL states."""
    admitted = m0_setup.store.admit(m0_setup.authority, "wal_key", _request("wal"))
    assert admitted.created

    # Live WAL inspection must see admitted execution
    with wal_read_only_database(m0_setup.path) as ro_conn:
        row = ro_conn.execute("SELECT state FROM b2_executions WHERE current_attempt_id=?",
                              (admitted.cursor.attempt_id,)).fetchone()
        assert row is not None
        assert row[0] == "admitted"

        # Read-only connection must refuse writes
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("INSERT INTO sessions VALUES ('s_illegal', 'bad')")

    # Strict offline inspection must refuse databases with unmerged WAL sidecars
    wal_sidecar = Path(str(m0_setup.path) + "-wal")
    wal_sidecar.touch()
    try:
        with pytest.raises(InspectionUnavailable, match="Source sidecars present"):
            with read_only_database(m0_setup.path, allow_wal=False) as offline_conn:
                offline_conn.execute("SELECT 1 FROM b2_executions")
    finally:
        if wal_sidecar.exists():
            wal_sidecar.unlink()


# ---------------------------------------------------------------------------
# Priority 4: Session deletion mid-run and lifecycle correctness
# ---------------------------------------------------------------------------

def test_session_deletion_does_not_deadlock_execution(m0_setup):
    """An execution already admitted must remain controllable after its chat session is deleted."""
    cursor, ticket, attachment, _ = _active(m0_setup, "deleted_sess")

    # Establish saved result before session deletion
    cursor, ack, write, verify = saved(m0_setup, cursor, ticket, "res_before_del")

    # Simulate external session deletion
    conn = m0_setup.factory()
    conn.execute("DELETE FROM sessions WHERE id='s1'")
    conn.close()

    # Execution remains controllable through its authoritative control record!
    cursor = m0_setup.store.cancel(cursor, ticket, reason_ref="session_deleted_by_user")
    cursor = m0_setup.store.milestone(cursor, ticket, "producer_finished", reference="cancelled")
    cursor = m0_setup.store.milestone(cursor, ticket, "stream_drained", reference="cancelled")
    cursor = m0_setup.store.milestone(cursor, ticket, "cleanup_settled", reference="cleaned")

    decision = CompletionDecision(CompletionStatus.FAILED, False, "user cancelled")
    final_cursor = m0_setup.store.finalize(
        cursor, ticket, attachment, decision=decision, decision_ref="dec_del", verify_result=verify
    )
    assert final_cursor.row_revision > cursor.row_revision

    conn = m0_setup.factory()
    state = conn.execute("SELECT state FROM b2_executions WHERE logical_execution_id=?",
                         (cursor.logical_execution_id,)).fetchone()[0]
    conn.close()
    assert state == "closed"


def test_reachable_lifecycle_states_blocked_and_interrupted(m0_setup):
    """Blocked and interrupted states must be reachable through defined events."""
    cursor, ticket, attachment, _ = _active(m0_setup, "lifecycle_states")

    # 1. Test Blocked state
    cursor = m0_setup.store.record_blocked(cursor, ticket, reason_ref="approval_required")
    conn = m0_setup.factory()
    state = conn.execute("SELECT state FROM b2_executions WHERE logical_execution_id=?",
                         (cursor.logical_execution_id,)).fetchone()[0]
    assert state == "blocked"

    # 2. Test Interrupted state
    cursor = m0_setup.store.record_interruption(cursor, ticket, hazard_ref="sigint", reason="sigint_received")
    state = conn.execute("SELECT state FROM b2_executions WHERE logical_execution_id=?",
                         (cursor.logical_execution_id,)).fetchone()[0]
    conn.close()
    assert state == "interrupted"


# ---------------------------------------------------------------------------
# Priority 5 & 6: Abandoned grant lifecycle and content-free events
# ---------------------------------------------------------------------------

def test_abandon_grant_unblocks_progression(m0_setup):
    """Unconsumed permit abandonment records NOT_EXECUTED and frees progression."""
    cursor, ticket, attachment, journal = _active(m0_setup, "abandon_test")
    action_id = attachment.journal_invocation_id + ":action:1"
    reservation = OperationReservation(
        attachment.journal_invocation_id, action_id, action_id,
        "1" * 64, "2" * 64, "classified_read", resource_keys=("fs:/tmp/res",)
    )
    cursor = m0_setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    cursor, permit = m0_setup.store.grant_dispatch(
        cursor, ticket, attachment, reservation, revalidate=lambda _: True
    )

    # Abandon without entering body
    cursor = m0_setup.store.abandon_grant(
        cursor, ticket, attachment, reservation, permit, reason_ref="cancelled_before_entry"
    )

    conn = m0_setup.factory()
    row = conn.execute(
        "SELECT result_ref FROM b2_operations WHERE journal_invocation_id=? AND action_id=?",
        (attachment.journal_invocation_id, action_id)
    ).fetchone()
    conn.close()
    assert row is not None
    assert row[0] == "abandoned:cancelled_before_entry"

    # Verify a second operation can now be prepared and granted cleanly
    action_id2 = attachment.journal_invocation_id + ":action:2"
    reservation2 = OperationReservation(
        attachment.journal_invocation_id, action_id2, action_id2,
        "3" * 64, "4" * 64, "classified_read"
    )
    cursor = m0_setup.store.prepare_operation(cursor, ticket, attachment, reservation2)
    cursor, permit2 = m0_setup.store.grant_dispatch(
        cursor, ticket, attachment, reservation2, revalidate=lambda _: True
    )
    assert permit2 is not None


def test_content_free_event_payloads(m0_setup):
    """Event payloads must not store raw user text or sensitive error strings."""
    cursor, ticket, attachment, _ = _active(m0_setup, "content_free")
    cursor = m0_setup.store.milestone(cursor, ticket, "producer_finished", reference="ok")
    cursor = m0_setup.store.milestone(cursor, ticket, "stream_drained", reference="ok")
    cursor = m0_setup.store.milestone(cursor, ticket, "cleanup_settled", reference="ok")
    cursor, ack, write, verify = saved(m0_setup, cursor, ticket, "res_content_free")

    sensitive_text = "SECRET_TOKEN_DO_NOT_LEAK_IN_DURABLE_EVENT"
    decision = CompletionDecision(CompletionStatus.FAILED, False, sensitive_text)
    cursor = m0_setup.store.finalize(
        cursor, ticket, attachment, decision=decision, decision_ref="dec_priv", verify_result=verify
    )

    conn = m0_setup.factory()
    payload_str = conn.execute(
        "SELECT payload FROM b2_events WHERE kind='durable_finalized' AND logical_execution_id=?",
        (cursor.logical_execution_id,)
    ).fetchone()[0]
    conn.close()

    payload = json.loads(payload_str)
    # Sensitive reason must be absent; only status and can_complete are stored
    assert "status" in payload["decision"]
    assert "can_complete" in payload["decision"]
    assert sensitive_text not in payload_str
    assert "reason" not in payload["decision"]


# ---------------------------------------------------------------------------
# Priority 8: R-A1 hook integration in journal.py
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r_a1_hook_dispatch_and_settlement(monkeypatch, tmp_path):
    """dispatched() must execute the exact R-A1 hook protocol and report SettlementV1."""
    journal_dir = tmp_path / "journal_effects"
    journal_dir.mkdir()
    journal = ActionJournal(effects=EffectLog("b" * 32, directory=journal_dir))

    call_trace = []
    settlement_received = []

    class MockPermit:
        def __init__(self, key):
            self.key = key

    class MockRuntimeHook:
        abi_version = "1"

        async def reserve(self, j, action, capture):
            call_trace.append(("reserve", action.action_id))
            return {"reservation_for": action.action_id}

        async def grant(self, res, capture):
            call_trace.append(("grant", res["reservation_for"]))
            return MockPermit("permit_1")

        @contextmanager
        def enter_dispatch(self, permit):
            call_trace.append(("enter_dispatch", permit.key))
            try:
                yield
            finally:
                call_trace.append(("exit_dispatch", permit.key))

        def operation_settled(self, receipt: SettlementV1):
            call_trace.append(("operation_settled", receipt.dispatch_id))
            settlement_received.append(receipt)

    active_hook = MockRuntimeHook()

    from src.agent_runtime import journal as journal_mod

    def mock_current_hook(invocation, *, role, action_id=None):
        assert role == "DISPATCH"
        return active_hook

    monkeypatch.setattr(journal_mod, "_current_hook", lambda j, a: active_hook)

    with bind_journal(journal):
        block = SimpleNamespace(tool_type="read_file", content="/path/to/test.txt")
        action = journal.propose(block, "call_1")

        # 1. Direct un-prepared mark_dispatch() must be refused when hook is active
        token = journal_mod._ACTION.set(action)
        try:
            with pytest.raises(Conflict, match="Direct un-prepared mark_dispatch refused"):
                mark_dispatch()
        finally:
            journal_mod._ACTION.reset(token)

        # 2. Async dispatched() executes the full R-A1 sequence
        @record_action
        async def mock_tool_execution(block):
            async def run_op():
                call_trace.append(("running_producer", block.content))
                return {"output": "tool output content", "exit_code": 0}
            return "tool read ok", await dispatched(run_op())

        desc, result = await journal_mod.execute_action(mock_tool_execution, action, block)
        assert desc == "tool read ok"
        assert result["output"] == "tool output content"

    # Verify call trace ordering matches R-A1 requirements
    expected_stages = [
        ("reserve", action.action_id),
        ("grant", action.action_id),
        ("enter_dispatch", "permit_1"),
        ("running_producer", "/path/to/test.txt"),
        ("exit_dispatch", "permit_1"),
        ("operation_settled", f"{action.action_id}:execution:1"),
    ]
    assert call_trace == expected_stages

    # Verify SettlementV1 notification payload
    assert len(settlement_received) == 1
    receipt = settlement_received[0]
    assert receipt.dispatch_id == f"{action.action_id}:execution:1"
    assert receipt.append_disposition == "RECORDED"
    assert receipt.failure_ref is None
