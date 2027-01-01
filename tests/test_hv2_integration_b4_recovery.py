"""B4 Recovery integration test suite.

Validates:
1. All 10 failure/interruption points identified in the B4 audit.
2. Safe restart reconciliation without semantic replay.
3. Preservation of authoritative commit witnesses.
4. Auto-reconciliation on restart so executions do not stay permanently active.
5. Idempotent reconciliation and acknowledgment.
"""
from __future__ import annotations

import os
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import pytest
from starlette.requests import Request

from core.database import Base
from core.models import ChatMessage
from src.agent_evidence import CompletionDecision, CompletionStatus
from src.agent_runtime import effects as fx
from src.agent_runtime.authority import RequestAuthority, request_authority_for_http
from src.agent_runtime.durability.contracts import Conflict, OperationReservation, OutcomeUnknown, PreparedRequestV1, digest
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.inspection import inventory, lookup_result_ack, read_only_database
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.sources import read_context_snapshot, read_source_reference
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.journal import ActionJournal
from tests.test_hv2_lane_a_store import claim, operation, request, saved


@pytest.fixture
def b4_env(tmp_path):
    db_path = tmp_path / "b4_test.db"
    effects_dir = tmp_path / "effects"
    effects_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE sessions(id TEXT PRIMARY KEY, owner TEXT);
        INSERT INTO sessions VALUES ('s1', 'alice');
        CREATE TABLE chat_messages(
            id TEXT PRIMARY KEY,
            session_id TEXT,
            owner TEXT,
            role TEXT,
            content TEXT,
            metadata TEXT
        );
        CREATE TABLE documents(
            id TEXT PRIMARY KEY,
            title TEXT,
            path TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE document_versions(
            id TEXT PRIMARY KEY,
            document_id TEXT,
            version_number INTEGER,
            content TEXT,
            created_at TEXT
        );
    """)
    conn.close()

    ownership = LocalDomainOwnership.acquire(db_path, effects_dir, enabled=True)
    evidence = EffectEvidence(effects_dir)
    store = ExecutionStore(
        lambda: sqlite3.connect(db_path, isolation_level=None),
        settings=StorageSettings("WAL", "FULL", 100),
        ownership=ownership,
        evidence=evidence,
        session_binding=lambda c, o, s: c.execute("SELECT 1 FROM sessions WHERE owner=? AND id=?", (o, s)).fetchone() is not None,
        enabled=True,
    )
    store.initialize()
    authority = RequestAuthority.empty(owner="alice", session_id="s1")
    return db_path, effects_dir, ownership, evidence, store, authority


def test_b4_changed_proof_does_not_reconcile_live_execution(b4_env):
    """Changing an opaque proof does not prove the held executor died."""
    db_path, effects_dir, ownership, evidence, store, authority = b4_env

    prep = PreparedRequestV1("prep-prior", "0" * 64, "main")
    admission = store.admit(authority, "sub-prior", prep)
    cursor, ticket = admission.cursor, admission.ticket

    with sqlite3.connect(db_path) as raw:
        raw.execute("UPDATE b2_attempts SET owner_proof_ref = 'prior-dead-proof' WHERE logical_execution_id = ?",
                    (cursor.logical_execution_id,))
        raw.commit()

    prep2 = PreparedRequestV1("prep-new", "1" * 64, "main")
    with pytest.raises(Conflict, match="ownership evidence"):
        store.admit(authority, "sub-new", prep2)

    with store.inspect_snapshot() as snapshot:
        inv = inventory(snapshot, authority, evidence)
        inv_by_id = {item.logical_execution_id: item for item in inv}
        prior_item = inv_by_id[cursor.logical_execution_id]
        assert prior_item.control_state == "admitted"
        assert prior_item.failure_ref is None
        assert len(inv) == 1


def test_b4_duplicate_admission_with_corrupt_proof_has_no_ticket(b4_env):
    """Corrupt ownership evidence cannot authorize replay or interruption."""
    db_path, effects_dir, ownership, evidence, store, authority = b4_env

    prep = PreparedRequestV1("prep-dup", "0" * 64, "main")
    admission = store.admit(authority, "sub-dup", prep)
    cursor = admission.cursor

    with sqlite3.connect(db_path) as raw:
        raw.execute("UPDATE b2_attempts SET owner_proof_ref = 'prior-dead-proof' WHERE logical_execution_id = ?",
                    (cursor.logical_execution_id,))
        raw.commit()

    with pytest.raises(Conflict, match="ownership evidence"):
        store.admit(authority, "sub-dup", prep)

    # Verify inventory state
    with store.inspect_snapshot() as snapshot:
        inv = inventory(snapshot, authority, evidence)
        (item,) = inv
        assert item.control_state == "admitted"
        assert item.failure_ref is None


def test_b4_bulk_reconcile_rejects_corrupt_owner_proofs(b4_env):
    """A bulk request must leave corrupt live attempts unchanged."""
    db_path, effects_dir, ownership, evidence, store, authority = b4_env

    # Create 3 admissions
    cursors = []
    for i in range(3):
        prep = PreparedRequestV1(f"prep-{i}", "0" * 64, "main")
        adm = store.admit(authority, f"sub-batch-{i}", prep)
        cursors.append(adm.cursor)

    with sqlite3.connect(db_path) as raw:
        raw.execute("UPDATE b2_attempts SET owner_proof_ref = 'prior-dead-1' WHERE logical_execution_id = ?",
                    (cursors[0].logical_execution_id,))
        raw.execute("UPDATE b2_attempts SET owner_proof_ref = 'prior-dead-2' WHERE logical_execution_id = ?",
                    (cursors[1].logical_execution_id,))
        raw.commit()

    with pytest.raises(Conflict, match="ownership evidence"):
        store.reconcile_prior_executions(authority)
    with store.inspect_snapshot() as snapshot:
        inv = inventory(snapshot, authority, evidence)
        assert len(inv) == 3
        assert all(item.control_state == "admitted" for item in inv)


def test_b4_authoritative_commit_witness_survives_corrupt_proof(b4_env):
    """Corrupt proof cannot rewrite a committed effect or authorize replay."""
    db_path, effects_dir, ownership, evidence, store, authority = b4_env

    prep = PreparedRequestV1("prep-witness", "0" * 64, "main")
    admission = store.admit(authority, "sub-witness", prep)
    cursor, ticket = admission.cursor, admission.ticket

    journal = ActionJournal(effects=EffectLog("a" * 32, directory=effects_dir))
    cursor, attachment = store.attach_attempt(cursor, ticket, ExecutionInvocation(journal, authority))
    cursor, body_permit = store.grant_invocation_start(cursor, ticket, attachment)

    with store.enter(body_permit):
        reservation = operation(attachment)
        action_id = reservation.action_id
        cursor = store.prepare_operation(cursor, ticket, attachment, reservation)
        made = claim(SimpleNamespace(), journal, reservation)
        ref = evidence.synchronize(journal.effects.run_id, ownership).reference("claim", made.sequence)
        cursor, permit = store.grant_dispatch(cursor, ticket, attachment, reservation, claim=ref, revalidate=lambda _: True)

        # Simulate producer committing document and recording witness
        with sqlite3.connect(db_path) as raw:
            raw.execute("INSERT INTO documents(id, title) VALUES ('doc-1', 'Test Document')")
            raw.execute("INSERT INTO document_versions(id, document_id, version_number, content) VALUES ('ver-1', 'doc-1', 1, 'Hello')")
            raw.execute("""INSERT INTO b2_document_creations(
                journal_invocation_id, action_id, dispatch_id, grant_seq,
                operation_digest, binding_digest, owner, session_id,
                source_id, input_digest, document_id, version_id, content_digest)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (attachment.journal_invocation_id, action_id, "disp-1", 1,
                 reservation.operation_digest, reservation.binding_digest,
                 "alice", "s1", "src-1", "0" * 64, "doc-1", "ver-1", "0" * 64))
            raw.commit()

    with sqlite3.connect(db_path) as raw:
        raw.execute("UPDATE b2_attempts SET owner_proof_ref = 'dead-executor' WHERE logical_execution_id = ?",
                    (cursor.logical_execution_id,))
        raw.commit()

    with pytest.raises(Conflict, match="ownership evidence"):
        store.reconcile_interrupted_execution(authority, cursor.logical_execution_id)

    # Verify inventory: document remains committed, witness exists, no replay
    with store.inspect_snapshot() as snapshot:
        inv = inventory(snapshot, authority, evidence)
        (item,) = inv
        assert item.control_state == "active"
        with sqlite3.connect(db_path) as raw:
            assert raw.execute("SELECT COUNT(*) FROM documents").fetchone() == (1,)
            assert raw.execute("SELECT COUNT(*) FROM document_versions").fetchone() == (1,)
        # Resubmission cannot replay
        with pytest.raises(Conflict, match="ownership evidence"):
            store.admit(authority, "sub-witness", prep)


CRASH_SCRIPT = r'''
import os, sqlite3, sys
from pathlib import Path
from types import SimpleNamespace
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import ActionJournal
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_evidence import CompletionDecision, CompletionStatus
from tests.test_hv2_lane_a_store import request, operation, claim, saved
from src.agent_runtime import effects as fx

root, stage = Path(sys.argv[1]), sys.argv[2]
path = root / 'app.db'
directory = root / 'effects'
directory.mkdir(exist_ok=True)
conn = sqlite3.connect(path, isolation_level=None)
conn.executescript("CREATE TABLE sessions(id TEXT PRIMARY KEY, owner TEXT); INSERT INTO sessions VALUES ('s1', 'owner'); CREATE TABLE messages(id TEXT PRIMARY KEY, session_id TEXT, owner TEXT, payload_digest TEXT);")
conn.close()
ownership = LocalDomainOwnership.acquire(path, directory, enabled=True)
factory = lambda: sqlite3.connect(path, isolation_level=None)
binding = lambda c, o, s: c.execute('SELECT 1 FROM sessions WHERE id=? AND owner=?', (s, o)).fetchone() is not None
evidence = EffectEvidence(directory)
store = ExecutionStore(factory, settings=StorageSettings('DELETE', 'FULL', 100), ownership=ownership, session_binding=binding, evidence=evidence, enabled=True)
store.initialize()
authority = RequestAuthority.empty(owner='owner', session_id='s1')

def cut(name):
    if stage == name:
        os._exit(42)

admission = store.admit(authority, 'submit1', request())
cursor, ticket = admission.cursor, admission.ticket
cut('admit')
journal = ActionJournal(effects=EffectLog('a' * 32, directory=directory))
cursor, attachment = store.attach_attempt(cursor, ticket, ExecutionInvocation(journal, authority))
cut('attach')
if stage == 'cancelled_before_start':
    store.cancel(cursor, ticket, reason_ref='cancelled-before-start')
    cut('cancelled_before_start')
cursor, body = store.grant_invocation_start(cursor, ticket, attachment)
cut('body_grant')
with store.enter(body):
    reservation = operation(attachment)
    cursor = store.prepare_operation(cursor, ticket, attachment, reservation)
    cut('prepare')
    made = claim(SimpleNamespace(), journal, reservation)
    ref = evidence.synchronize(journal.effects.run_id, ownership).reference('claim', made.sequence)
    cut('claim')
    cursor, permit = store.grant_dispatch(cursor, ticket, attachment, reservation, claim=ref, revalidate=lambda _: True)
    cut('dispatch_grant')
    with store.enter(permit):
        with (root / 'producer-ledger').open('ab') as stream:
            stream.write(b'producer-entered\n')
            stream.flush()
            os.fsync(stream.fileno())
        cut('producer')
        journal.effects.outcome(effect_id=made.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS, impact=fx.Impact.POSSIBLE, execution_id=reservation.action_id + ":execution:1")
    refs = evidence.synchronize(journal.effects.run_id, ownership)
    cursor = store.link_evidence(cursor, ticket, attachment, reservation, references=[refs.reference('outcome', 2)], result_ref='actual:result', action_dispatch_id=reservation.action_id + ":execution:1")
    cut('link')
for kind in ('producer_finished', 'stream_drained', 'cleanup_settled'):
    cursor = store.milestone(cursor, ticket, kind, reference='actual:' + kind)
cursor, ack, write, verify = saved(SimpleNamespace(store=store), cursor, ticket)
cut('save')
cursor = store.finalize(cursor, ticket, attachment, decision=CompletionDecision(CompletionStatus.UNVERIFIED, True, 'canonical unverified'), decision_ref='decision1', verify_result=verify)
cut('finalize')
raise AssertionError('unknown cut')
'''


def test_b4_two_living_executors_after_lock_replacement_are_fenced(tmp_path):
    """A second lock inode cannot turn a live first executor into an orphan."""
    live_script = CRASH_SCRIPT.replace(
        "cut('admit')",
        "print('READY', flush=True)\nsys.stdin.readline()\n"
        "try:\n    store.admit(authority, 'second-submit', request())\n"
        "except Exception as error:\n    print(type(error).__name__, flush=True)\n"
        "    os._exit(0)\nos._exit(3)",
    )
    child = subprocess.Popen([sys.executable, "-B", "-c", live_script, str(tmp_path), "none"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True)
    try:
        assert select.select([child.stdout], [], [], 20)[0], child.poll()
        assert child.stdout.readline().strip() == "READY"
        db_path, effects_dir = tmp_path / "app.db", tmp_path / "effects"
        with pytest.raises(BlockingIOError):
            LocalDomainOwnership.acquire(db_path, effects_dir, enabled=True)
        os.unlink(effects_dir / ".executor.lock")
        ownership = LocalDomainOwnership.acquire(db_path, effects_dir, enabled=True)
        store = ExecutionStore(
            lambda: sqlite3.connect(db_path, isolation_level=None),
            settings=StorageSettings("DELETE", "FULL", 100), ownership=ownership,
            session_binding=lambda c, o, s: c.execute(
                "SELECT 1 FROM sessions WHERE id=? AND owner=?", (s, o)).fetchone() is not None,
            evidence=EffectEvidence(effects_dir), enabled=True,
        )
        store.initialize()
        authority = RequestAuthority.empty(owner="owner", session_id="s1")
        with pytest.raises(Conflict, match="ownership evidence"):
            store.admit(authority, "new-submit", request())
        with store.inspect_snapshot() as snapshot:
            (item,) = inventory(snapshot, authority, EffectEvidence(effects_dir))
            assert item.control_state == "admitted"
        child.stdin.write("continue\n")
        child.stdin.flush()
        stdout, stderr = child.communicate(timeout=20)
        assert child.returncode == 0, stderr
        assert "Conflict" in stdout
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=20)


def _restart_after_admit_crash(tmp_path):
    child = subprocess.run([sys.executable, "-B", "-c", CRASH_SCRIPT, str(tmp_path), "admit"],
                           capture_output=True, timeout=20)
    assert child.returncode == 42, child.stderr.decode()
    db_path = tmp_path / "app.db"
    effects_dir = tmp_path / "effects"
    ownership = LocalDomainOwnership.acquire(db_path, effects_dir, enabled=True)
    evidence = EffectEvidence(effects_dir)
    store = ExecutionStore(
        lambda: sqlite3.connect(db_path, isolation_level=None),
        settings=StorageSettings("DELETE", "FULL", 1000), ownership=ownership,
        session_binding=lambda c, o, s: c.execute(
            "SELECT 1 FROM sessions WHERE id=? AND owner=?", (s, o)).fetchone() is not None,
        evidence=evidence, enabled=True,
    )
    store.initialize()
    authority = RequestAuthority.empty(owner="owner", session_id="s1")
    with store.inspect_snapshot() as snapshot:
        (prior,) = inventory(snapshot, authority, evidence)
    return db_path, store, authority, prior.logical_execution_id


def test_b4_missing_prior_owner_evidence_remains_unresolved(tmp_path):
    db_path, store, authority, execution_id = _restart_after_admit_crash(tmp_path)
    with sqlite3.connect(db_path) as raw:
        raw.execute("""UPDATE b2_attempts SET request_envelope =
            json_remove(request_envelope, '$.owner_lock_identity')
            WHERE logical_execution_id=?""", (execution_id,))
    with pytest.raises(Conflict, match="ownership evidence"):
        store.reconcile_interrupted_execution(authority, execution_id)
    with pytest.raises(Conflict, match="ownership evidence"):
        store.admit(authority, "successor", request())
    with store.inspect_snapshot() as snapshot:
        (item,) = inventory(snapshot, authority, EffectEvidence(tmp_path / "effects"))
        assert item.control_state == "admitted"
        assert not snapshot.execute("SELECT 1 FROM b2_executions WHERE submission_key='successor'").fetchone()


def test_b4_concurrent_reconciliation_is_single_event_and_terminal_idempotent(tmp_path):
    db_path, store, authority, execution_id = _restart_after_admit_crash(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store.reconcile_interrupted_execution, authority, execution_id)
        second = pool.submit(store.reconcile_interrupted_execution, authority, execution_id)
        assert first.result(timeout=10) == second.result(timeout=10)
    with sqlite3.connect(db_path) as raw:
        assert raw.execute("""SELECT count(*) FROM b2_events
            WHERE logical_execution_id=? AND event_key='restart_interruption'""",
            (execution_id,)).fetchone() == (1,)
        raw.execute("UPDATE b2_attempts SET executor_pid=? WHERE logical_execution_id=?",
                    (os.getpid(), execution_id))
    assert store.reconcile_interrupted_execution(authority, execution_id) == first.result()


@pytest.mark.parametrize("stage", ["admit", "attach", "body_grant", "prepare", "claim",
                                   "dispatch_grant", "producer", "link", "save", "finalize"])
def test_b4_subprocess_death_reconciliation_across_all_stages(tmp_path, stage):
    """Crash at each of the 10 failure points is reconciled cleanly without replay."""
    child = subprocess.run([sys.executable, "-c", CRASH_SCRIPT, str(tmp_path), stage],
                           capture_output=True, timeout=20)
    assert child.returncode == 42, child.stderr.decode()

    # Restart executor in parent process
    db_path = tmp_path / "app.db"
    effects_dir = tmp_path / "effects"
    ownership = LocalDomainOwnership.acquire(db_path, effects_dir, enabled=True)
    evidence = EffectEvidence(effects_dir)
    store = ExecutionStore(
        lambda: sqlite3.connect(db_path, isolation_level=None),
        settings=StorageSettings("DELETE", "FULL", 100),
        ownership=ownership,
        session_binding=lambda c, o, s: c.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?", (s, o)).fetchone() is not None,
        evidence=evidence,
        enabled=True,
    )
    store.initialize()
    authority = RequestAuthority.empty(owner="owner", session_id="s1")

    # Reconcile all prior executions for the session
    reconciled = store.reconcile_prior_executions(authority)
    if stage == "finalize":
        # Finalize had committed, so state was already closed
        assert len(reconciled) == 0
    else:
        assert len(reconciled) == 1
        assert reconciled[0].row_revision > 0

    # Verify inventory state
    with store.inspect_snapshot() as snapshot:
        inv = inventory(snapshot, authority, evidence)
        assert len(inv) == 1
        item = inv[0]
        started = stage not in {"admit", "attach"}
        assert item.body_start_granted is started
        assert item.post_start_status == ("inspection_only" if started else None)
        assert not item.resumable
        if stage == "finalize":
            assert item.control_state == "closed"
        else:
            assert item.control_state == "interrupted"
            assert item.failure_ref == "prior_executor_exited"

    # Resubmission cannot replay
    dup = store.admit(authority, "submit1", request())
    assert dup.ticket is None


def open_after_crash(tmp_path, stage):
    child = subprocess.run([sys.executable, "-B", "-c", CRASH_SCRIPT, str(tmp_path), stage],
                           capture_output=True, text=True, timeout=20)
    assert child.returncode == 42, child.stderr
    path, directory = tmp_path / "app.db", tmp_path / "effects"
    ownership = LocalDomainOwnership.acquire(path, directory, enabled=True)
    store = ExecutionStore(
        lambda: sqlite3.connect(path, isolation_level=None),
        settings=StorageSettings("DELETE", "FULL", 100), ownership=ownership,
        session_binding=lambda c, o, s: c.execute(
            "SELECT 1 FROM sessions WHERE id=? AND owner=?", (s, o)).fetchone() is not None,
        evidence=EffectEvidence(directory), enabled=True,
    )
    store.initialize()
    authority = RequestAuthority.empty(owner="owner", session_id="s1")
    return store, authority


def recover_after_crash(tmp_path, stage):
    store, authority = open_after_crash(tmp_path, stage)
    (interrupted,) = store.reconcile_prior_executions(authority)
    return store, authority, interrupted


def authenticated_request(owner):
    ingress = Request({"type": "http", "headers": []})
    ingress.state.current_user = owner
    return ingress


@pytest.mark.parametrize("stage,coalesce", [("admit", True), ("attach", False)])
def test_explicit_resume_allocates_exactly_one_successor_for_an_unstarted_attempt(tmp_path, stage, coalesce):
    store, authority, interrupted = recover_after_crash(tmp_path, stage)
    ingress = authenticated_request(authority.owner)
    with pytest.raises(Conflict, match="original prepared"):
        store.resume_unstarted(authority, interrupted, replace(request(), max_tool_calls=1), request=ingress)
    with pytest.raises(Conflict, match="authenticated owner"):
        store.resume_unstarted(authority, interrupted, request(), request=authenticated_request("internal-tool"))

    with ThreadPoolExecutor(2) as pool:
        attempts = [pool.submit(store.resume_unstarted, authority, interrupted, request(), request=ingress)
                    for _ in range(2)]
        successors = [future.result(timeout=5) for future in attempts]
    created, = [item for item in successors if item.created]
    duplicate, = [item for item in successors if not item.created]
    assert duplicate.ticket is None
    assert duplicate.cursor == created.cursor
    assert created.cursor.logical_execution_id == interrupted.logical_execution_id
    assert created.cursor.generation == interrupted.generation + 1
    assert created.cursor.attempt_id != interrupted.attempt_id
    if stage == "attach":
        old_root = EffectLog("a" * 32, directory=store.evidence.directory)
        with pytest.raises(Conflict, match="fresh journal"):
            store.attach_attempt(created.cursor, created.ticket, ExecutionInvocation(ActionJournal(effects=old_root), authority))

    invocation = ExecutionInvocation(ActionJournal(effects=EffectLog("b" * 32, directory=store.evidence.directory)), authority)
    if coalesce:
        _, _, permit = store.attach_and_start(created.cursor, created.ticket, invocation)
    else:
        attached, attachment = store.attach_attempt(created.cursor, created.ticket, invocation)
        _, permit = store.grant_invocation_start(attached, created.ticket, attachment)
    with store.enter(permit):
        with pytest.raises(Conflict, match="One-use"):
            with store.enter(permit):
                pytest.fail("successor permit was reused")
    assert not store.admit(authority, "submit1", request()).created
    assert not store.resume_unstarted(authority, interrupted, request(), request=ingress).created
    with store.inspect_snapshot() as snapshot:
        (item,) = inventory(snapshot, authority, store.evidence)
        assert item.control_state == "active" and item.generation == 2
        assert item.failure_ref is None and item.event_kinds.count("invocation_start_granted") == 1
        assert item.body_start_granted and item.post_start_status == "inspection_only"
    assert not (tmp_path / "producer-ledger").exists()


@pytest.mark.parametrize(("stage", "reason"), [("body_grant", "body-start"),
                                                  ("producer", "body-start"),
                                                  ("cancelled_before_start", "without cancellation")])
def test_prebody_resume_refuses_started_or_cancelled_work(tmp_path, stage, reason):
    store, authority, interrupted = recover_after_crash(tmp_path, stage)
    with pytest.raises(Conflict, match=reason):
        store.resume_unstarted(authority, interrupted, request(), request=authenticated_request(authority.owner))
    assert store.reconcile_interrupted_execution(authority, interrupted.logical_execution_id) == interrupted


def test_lost_resume_acknowledgment_issues_no_replacement_ticket(tmp_path):
    store, authority, interrupted = recover_after_crash(tmp_path, "attach")
    ingress = authenticated_request(authority.owner)

    def lose_ack(stage):
        if stage == "after_commit":
            raise OSError("lost recovery acknowledgment")

    store.failpoint = lose_ack
    with pytest.raises(OutcomeUnknown, match="COMMIT acknowledgment unknown"):
        store.resume_unstarted(authority, interrupted, request(), request=ingress)
    reopened = ExecutionStore(store.factory, settings=store.settings, ownership=store.ownership,
                              session_binding=store.session_binding, evidence=store.evidence, enabled=True)
    retry = reopened.resume_unstarted(authority, interrupted, request(), request=ingress)
    assert retry.cursor.generation == 2 and not retry.created and retry.ticket is None


def test_exact_claim_acknowledgment_is_idempotent_and_keeps_unknown_effect(tmp_path):
    store, authority, interrupted = recover_after_crash(tmp_path, "producer")
    with store.inspect_snapshot() as snapshot:
        (before,) = inventory(snapshot, authority, store.evidence)
        (operation,) = before.operations
    ingress = authenticated_request(authority.owner)
    assert operation.disposition == "outcome_unknown" and not operation.interruption_acknowledged
    for action_id, claim_ref in [("unrelated-action", operation.claim.effect_id), (operation.action_id, "wrong-claim")]:
        with pytest.raises(Conflict, match="unresolved"):
            store.acknowledge_interruption(authority, interrupted.logical_execution_id, request=ingress,
                                           action_id=action_id, claim_ref=claim_ref)
    ack = store.acknowledge_interruption(authority, interrupted.logical_execution_id, request=ingress,
                                         action_id=operation.action_id, claim_ref=operation.claim.effect_id)
    assert ack.row_revision == interrupted.row_revision + 1
    assert store.acknowledge_interruption(authority, interrupted.logical_execution_id, request=ingress,
                                           action_id=operation.action_id, claim_ref=operation.claim.effect_id) == ack
    with store.inspect_snapshot() as snapshot:
        (after,) = inventory(snapshot, authority, store.evidence)
        assert inventory(snapshot, authority, store.evidence) == (after,)
    assert after.control_state == "interrupted"
    assert before.body_start_granted and after.body_start_granted and not after.resumable
    assert before.post_start_status == after.post_start_status == "inspection_only"
    assert after.operations == (replace(operation, interruption_acknowledged=True),)
    assert (tmp_path / "producer-ledger").read_text() == "producer-entered\n"


@pytest.mark.parametrize("replace_session", ["delete", "owner_roundtrip"])
def test_prebody_resume_refuses_lost_session_incarnation(tmp_path, replace_session):
    store, authority, interrupted = recover_after_crash(tmp_path, "attach")
    with sqlite3.connect(store.ownership.database_path) as connection:
        if replace_session == "delete":
            connection.execute("DELETE FROM sessions WHERE id='s1'")
        else:
            connection.execute("UPDATE sessions SET owner='other' WHERE id='s1'")
            connection.execute("UPDATE sessions SET owner='owner' WHERE id='s1'")
    with pytest.raises(Conflict, match="Session deleted|session incarnation"):
        store.resume_unstarted(authority, interrupted, request(), request=authenticated_request(authority.owner))


def test_reused_session_can_admit_new_work_without_reconciling_old_incarnation(tmp_path):
    store, authority = open_after_crash(tmp_path, "attach")
    with sqlite3.connect(store.ownership.database_path) as connection:
        old_execution_id, = connection.execute("SELECT logical_execution_id FROM b2_executions").fetchone()
        connection.execute("DELETE FROM sessions WHERE id='s1'")
        connection.execute("INSERT INTO sessions VALUES ('s1', 'owner')")
    assert store.reconcile_prior_executions(authority) == ()
    with pytest.raises(Conflict, match="session incarnation"):
        store.reconcile_interrupted_execution(authority, old_execution_id)
    with pytest.raises(Conflict, match="session incarnation"):
        store.admit(authority, "submit1", request())
    current = store.admit(authority, "new-session-work", request())
    assert current.created and current.cursor.logical_execution_id != old_execution_id
    with store.inspect_snapshot() as snapshot:
        assert snapshot.execute("SELECT state FROM b2_executions WHERE logical_execution_id=?",
                                (old_execution_id,)).fetchone() == ("attached",)


def test_live_execution_cannot_be_interrupted_by_user_acknowledgment(b4_env):
    _, _, _, _, store, authority = b4_env
    admission = store.admit(authority, "still-owned", request())
    journal = ActionJournal(effects=EffectLog("c" * 32, directory=store.evidence.directory))
    cursor, _, body = store.attach_and_start(admission.cursor, admission.ticket, ExecutionInvocation(journal, authority))
    fresh = RequestAuthority.empty(owner=authority.owner, session_id=authority.session_id)
    ingress = authenticated_request(fresh.owner)
    with store.enter(body):
        with pytest.raises(Conflict, match="owned body"):
            store.record_interruption(cursor, admission.ticket, hazard_ref="owner-cleanup-pending")
        with pytest.raises(Conflict, match="interrupted attempt"):
            store.acknowledge_interruption(fresh, cursor.logical_execution_id, request=ingress,
                                           action_id=f"{journal.run_id}:action:1", claim_ref="unknown")
    interrupted = store.record_interruption(cursor, admission.ticket, hazard_ref="owner-cleanup-finished")
    with pytest.raises(Conflict, match="still alive"):
        store.acknowledge_interruption(fresh, interrupted.logical_execution_id, request=ingress,
                                       action_id=f"{journal.run_id}:action:1", claim_ref="unknown")



@pytest.mark.parametrize("damage", [
    "missing_attempt", "missing_sequence", "wrong_sequence", "wrong_generation",
    "wrong_event_attempt", "invalid_envelope", "stale_incarnation", "corrupt_proof",
])
def test_b4_body_start_requires_coherent_current_attempt_evidence(b4_env, damage):
    path, effects_dir, _, evidence, store, authority = b4_env
    admission = store.admit(authority, "inspect-grant", request())
    journal = ActionJournal(effects=EffectLog("a" * 32, directory=effects_dir))
    cursor, attachment = store.attach_attempt(admission.cursor, admission.ticket, ExecutionInvocation(journal, authority))
    cursor, _ = store.grant_invocation_start(cursor, admission.ticket, attachment)

    with store.inspect_snapshot() as snapshot:
        (valid,) = inventory(snapshot, authority, evidence)
        assert valid.body_start_granted and valid.post_start_status == "inspection_only"

    statements = {
        "missing_attempt": "DELETE FROM b2_attempts",
        "missing_sequence": "UPDATE b2_attempts SET body_start_seq=NULL",
        "wrong_sequence": "UPDATE b2_attempts SET body_start_seq=1",
        "wrong_generation": "UPDATE b2_events SET generation=2 WHERE kind='invocation_start_granted'",
        "wrong_event_attempt": "UPDATE b2_events SET attempt_id='foreign' WHERE kind='invocation_start_granted'",
        "invalid_envelope": "UPDATE b2_attempts SET request_envelope='[]'",
        "stale_incarnation": "UPDATE b2_session_incarnations SET incarnation=lower(hex(randomblob(16)))",
        "corrupt_proof": "UPDATE b2_attempts SET owner_proof_ref='incoherent'",
    }
    with closing(sqlite3.connect(path)) as writer, writer:
        statement = statements[damage]
        if statement.startswith("UPDATE b2_events"):
            (trigger,) = writer.execute("SELECT sql FROM sqlite_master WHERE name='b2_events_no_update'").fetchone()
            writer.execute("DROP TRIGGER b2_events_no_update")
            writer.execute(statement)
            writer.execute(trigger)
        else:
            writer.execute(statement)

    with store.inspect_snapshot() as snapshot:
        (item,) = inventory(snapshot, authority, evidence)
        assert item.attempt_id == cursor.attempt_id
        assert item.control_state == "active"
        assert "invocation_start_granted" in item.event_kinds
        assert "control_event_integrity" in item.issues
        assert not item.body_start_granted and item.post_start_status is None and not item.resumable


def test_b4_nested_attempt_corruption_keeps_other_inventory_and_unknown_effect(b4_env):
    path, effects_dir, ownership, evidence, store, authority = b4_env
    damaged = store.admit(authority, "damaged-envelope", request())
    journal = ActionJournal(effects=EffectLog("a" * 32, directory=effects_dir))
    cursor, attachment = store.attach_attempt(damaged.cursor, damaged.ticket, ExecutionInvocation(journal, authority))
    cursor, body = store.grant_invocation_start(cursor, damaged.ticket, attachment)
    with store.enter(body):
        reservation = operation(attachment)
        cursor = store.prepare_operation(cursor, damaged.ticket, attachment, reservation)
        made = claim(SimpleNamespace(), journal, reservation)
        ref = evidence.synchronize(journal.effects.run_id, ownership).reference("claim", made.sequence)
        store.grant_dispatch(cursor, damaged.ticket, attachment, reservation, claim=ref, revalidate=lambda _: True)

    healthy = store.admit(authority, "valid-envelope", request())
    healthy_journal = ActionJournal(effects=EffectLog("b" * 32, directory=effects_dir))
    store.attach_and_start(healthy.cursor, healthy.ticket, ExecutionInvocation(healthy_journal, authority))
    with store.inspect_snapshot() as snapshot:
        before = {item.logical_execution_id: item for item in inventory(snapshot, authority, evidence)}
    damaged_id, healthy_id = damaged.cursor.logical_execution_id, healthy.cursor.logical_execution_id
    assert before[damaged_id].body_start_granted and before[healthy_id].body_start_granted
    (unknown,) = before[damaged_id].operations
    assert unknown.disposition == "outcome_unknown"

    depth = 5000
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE b2_attempts SET request_envelope=? WHERE attempt_id=?",
                       ("[" * depth + "0" + "]" * depth, damaged.cursor.attempt_id))

    with store.inspect_snapshot() as snapshot:
        report = inventory(snapshot, authority, evidence)
        assert inventory(snapshot, authority, evidence) == report
    after = {item.logical_execution_id: item for item in report}
    assert after[healthy_id] == before[healthy_id]
    assert after[damaged_id] == replace(
        before[damaged_id], body_start_granted=False, post_start_status=None,
        issues=tuple(sorted((*before[damaged_id].issues, "control_event_integrity"))),
    )
    assert not after[damaged_id].resumable
    assert after[damaged_id].operations == (unknown,)


@pytest.mark.parametrize("terminal", ["provider_exit_only", "cleanup_failed", "save_ack_lost"])
async def test_b4_held_inspection_reconstructs_only_committed_rows(tmp_path, monkeypatch, terminal):
    from src import llm_core
    from src.agent_runtime.canonical_engine import event
    from tests.test_hv2_integration_canonical_runtime import canonical_session_env, consume, create_holder, finalize

    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    with canonical_session_env(tmp_path) as (manager, _, store, evidence, path):
        user = ChatMessage("user", "A persisted fixture request")
        assert manager._persist_message("s1", user)
        cache = manager.get_session("s1")
        cached_history = deepcopy(cache.history)
        authority = request_authority_for_http(
            authenticated_request("alice"), user.content, owner="alice", session_id="s1",
        )
        holder = create_holder(store, evidence, authority=authority)
        with store.inspect_snapshot() as snapshot:
            reference = read_source_reference(snapshot, authority, user.metadata["_db_id"])

        answer, key = "provider output during held invocation", "held-lost-ack"
        submissions = []

        class ScriptedTransport:
            async def __aiter__(self):
                yield event({"delta": answer})
                yield "data: [DONE]\n\n"

            async def aclose(self):
                if terminal == "cleanup_failed":
                    raise RuntimeError("synthetic transport cleanup failure")

        def provider(**options):
            submissions.append(options)
            return ScriptedTransport()

        monkeypatch.setattr(llm_core, "stream_llm", provider)
        await consume(holder, messages=[{"role": "user", "content": user.content}])
        (receipt,) = holder.round_receipts
        if terminal == "cleanup_failed":
            assert receipt.cleanup_disposition == "FAILED"
            with pytest.raises(Conflict, match="unacknowledged"):
                await finalize(holder, manager, key=key, content=answer)
        else:
            assert receipt.exit_disposition == receipt.cleanup_disposition == "CLEAN"
        if terminal == "save_ack_lost":
            save = manager.save_message_durable

            def lose_ack(phase):
                if phase == "after_commit":
                    raise OSError("injected result acknowledgment loss")

            def save_with_fault(*args, **kwargs):
                with monkeypatch.context() as fault:
                    fault.setattr(store, "failpoint", lose_ack)
                    return save(*args, **kwargs)

            monkeypatch.setattr(manager, "save_message_durable", save_with_fault)
            with pytest.raises(OutcomeUnknown, match="COMMIT acknowledgment unknown"):
                await finalize(holder, manager, key=key, content=answer)
            assert store.poisoned and holder.failure_ref == "persistence_acknowledgment_unknown"

        def inspect():
            with read_only_database(path, allow_wal=True) as snapshot:
                captured = read_context_snapshot(snapshot, authority, current_request=reference)
                (item,) = inventory(snapshot, authority, evidence, verify_result=manager.verify_durable_result)
                if terminal == "save_ack_lost":
                    payload_digest = digest({
                        "version": 1, "owner": "alice", "session_id": "s1", "result_key": key,
                        "role": "assistant", "content": answer, "metadata": {},
                    })
                    ack = lookup_result_ack(snapshot, authority, item.logical_execution_id, result_key=key,
                                            payload_digest=payload_digest, verify_result=manager.verify_durable_result)
                    assert captured["records"][1]["reference"]["message_id"] == ack.committed_ref == key
                return captured, item

        captured, item = inspect()
        assert inspect() == (captured, item)
        assert manager.sessions.get("s1") in (None, cache)
        assert cache.history == cached_history
        assert len(submissions) == 1
        assert item.attempt_id == holder.cursor.attempt_id
        assert item.body_start_granted and item.post_start_status == "inspection_only" and not item.resumable
        assert item.operations == () and captured["current_request_index"] == 0
        assert [r["body"] for r in captured["records"]] == (
            [user.content, answer] if terminal == "save_ack_lost" else [user.content]
        )
        assert "durable_finalized" not in item.event_kinds
        if terminal == "save_ack_lost":
            assert item.control_state == "finalizing" and "result_saved" in item.event_kinds
            assert dict(item.progress_refs) == {"producer_finished": "producer_exited",
                                                "stream_drained": "stream_closed",
                                                "cleanup_settled": "cleanup_acknowledged"}
            assert "saved_result_unavailable" not in item.issues
        else:
            assert item.progress_refs == () and "result_saved" not in item.event_kinds
            if terminal == "cleanup_failed":
                assert item.control_state == "interrupted"
                assert item.failure_ref == "provider_transport_cleanup_failed"
            else:
                assert item.control_state == "active" and item.failure_ref is None
