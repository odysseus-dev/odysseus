"""Faults reproduced in the M0 independent durability audit."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import fcntl
import os
import sqlite3
from threading import Barrier
from types import SimpleNamespace

import pytest

from src.agent_evidence import CompletionDecision, CompletionStatus
from src.agent_runtime import effects as fx
from src.agent_runtime import journal as journal_module
from src.agent_runtime.durability import inspection
from src.agent_runtime.durability.contracts import Conflict, EvidenceError, OperationReservation, OutcomeUnknown
from src.agent_runtime.durability.inspection import inventory, wal_read_only_database
from src.agent_runtime.durability.store import ExecutionStore
from tests.test_hv2_lane_a_m0_durability import _active, _request, m0_setup
from tests.test_hv2_lane_a_store import saved


def _prepare(setup, *, disposition="classified_read", **fields):
    cursor, ticket, attachment, journal = _active(setup)
    action = attachment.journal_invocation_id + ":action:1"
    reservation = OperationReservation(attachment.journal_invocation_id, action, action,
                                       "1" * 64, "2" * 64, disposition, **fields)
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    return cursor, ticket, attachment, journal, reservation


def _grant_read(setup, *, resource_keys=("fs:bound",)):
    cursor, ticket, attachment, _, reservation = _prepare(setup, resource_keys=resource_keys)
    cursor, permit = setup.store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=lambda _: True)
    return cursor, ticket, attachment, reservation, permit


def _claim(journal, reservation, effect_id):
    return journal.effects.claim(
        effect_id=effect_id, run_id=journal.run_id, action_id=reservation.action_id,
        operation=fx.OperationRef("bash", "inert fixture", "0" * 64))


def _settled_effect(setup):
    cursor, ticket, attachment, journal, reservation = _prepare(setup, disposition="required_claim")
    claim = _claim(journal, reservation, "effect-first")
    reference = setup.evidence.synchronize(journal.effects.run_id, setup.owner).reference("claim", claim.sequence)
    cursor, permit = setup.store.grant_dispatch(cursor, ticket, attachment, reservation,
                                                claim=reference, revalidate=lambda _: True)
    with setup.store.enter(permit):
        outcome = journal.effects.outcome(effect_id=claim.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS,
                                          impact=fx.Impact.POSSIBLE, execution_id=reservation.action_id + ":execution:1")
    ref = setup.evidence.synchronize(journal.effects.run_id, setup.owner).reference("outcome", outcome.sequence)
    cursor = setup.store.link_evidence(cursor, ticket, attachment, reservation, references=(ref,),
                                       result_ref="effect-result", action_dispatch_id=reservation.action_id + ":execution:1")
    for kind in ("producer_finished", "stream_drained", "cleanup_settled"):
        cursor = setup.store.milestone(cursor, ticket, kind, reference=kind)
    cursor, _, _, verify = saved(setup, cursor, ticket)
    return cursor, ticket, attachment, journal, reservation, ref, verify


def _finalize(setup, cursor, ticket, attachment, verify):
    return setup.store.finalize(cursor, ticket, attachment,
                                decision=CompletionDecision(CompletionStatus.SATISFIED, True, "fixture"),
                                decision_ref="decision", verify_result=verify)


def _tamper(path):
    before = path.stat()
    content = path.read_bytes()
    changed = content.replace(b":execution:1", b":execution:2")
    assert changed != content and len(changed) == len(content)
    path.write_bytes(changed)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_mtime_ns == before.st_mtime_ns


def _event_count(setup, kind):
    with setup.factory() as conn:
        return conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind=?", (kind,)).fetchone()[0]


@pytest.mark.parametrize("mutation", ["in_place", "replace", "truncate", "missing"])
def test_finalization_rejects_changed_linked_bytes(m0_setup, mutation):
    cursor, ticket, attachment, journal, _, ref, verify = _settled_effect(m0_setup)
    path = journal.effects.path
    token = m0_setup.evidence.fenced_check_token(ref)
    if mutation == "in_place":
        _tamper(path)
        with pytest.raises(EvidenceError, match="digest|bytes modified"):
            m0_setup.evidence.verify_fence(token)
        with pytest.raises(EvidenceError, match="identity changed"):
            m0_setup.evidence.fenced_check_token(ref)
    elif mutation == "replace":
        replacement = path.with_suffix(".new")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        with pytest.raises(EvidenceError, match="inode changed"):
            m0_setup.evidence.verify_fence(token)
        # A historical reference binds exact durable bytes rather than an inode number.
        _tamper(path)
    elif mutation == "truncate":
        path.write_bytes(path.read_bytes()[:-1])
    else:
        path.unlink()

    with pytest.raises(EvidenceError):
        _finalize(m0_setup, cursor, ticket, attachment, verify)
    assert _event_count(m0_setup, "durable_finalized") == 0


@pytest.mark.parametrize("stage", ["verify", "before_commit", "after_commit"])
def test_finalization_rechecks_live_lease_across_transaction(m0_setup, stage):
    cursor, ticket, attachment, journal, _, _, verify = _settled_effect(m0_setup)

    def verify_and_mutate(*args):
        _tamper(journal.effects.path)
        return verify(*args)

    def mutate(at):
        if at == stage:
            _tamper(journal.effects.path)

    m0_setup.store.failpoint = mutate
    expected = OutcomeUnknown if stage == "after_commit" else EvidenceError
    with pytest.raises(expected):
        _finalize(m0_setup, cursor, ticket, attachment, verify_and_mutate if stage == "verify" else verify)
    assert _event_count(m0_setup, "durable_finalized") == (stage == "after_commit")
    with wal_read_only_database(m0_setup.path) as conn:
        report, = inventory(conn, m0_setup.authority, m0_setup.evidence, verify_result=verify)
        assert "referenced_effect_integrity_failure" in report.issues
        assert not report.resumable


def test_validated_root_held_through_commit_without_holding_sqlite_during_parse(m0_setup, monkeypatch):
    cursor, ticket, attachment, journal, reservation, _, verify = _settled_effect(m0_setup)
    original = m0_setup.evidence._read
    reads = []

    def read(fd, root):
        # An independent writer can complete while the evidence reader holds the root.
        with ThreadPoolExecutor(max_workers=1) as executor:
            request = executor.submit(m0_setup.store.admit, m0_setup.other, "overlap", _request())
            assert request.result(timeout=5).created
        reads.append(root)
        return original(fd, root)

    def check_append_excluded(stage):
        with journal.effects.path.open("rb") as stream:
            with pytest.raises(BlockingIOError):
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    monkeypatch.setattr(m0_setup.evidence, "_read", read)
    # The second admission needs no failpoint that looks at this root until its
    # independent progress is proved. This callback applies to both commits.
    m0_setup.store.failpoint = check_append_excluded
    _finalize(m0_setup, cursor, ticket, attachment, verify)
    assert reads == [attachment.root_effect_log_id]
    assert _event_count(m0_setup, "durable_finalized") == 1
    assert _claim(journal, reservation, "effect-after-commit") is not None


def test_grant_refuses_claim_mutated_during_currentness_callback(m0_setup):
    cursor, ticket, attachment, journal, reservation = _prepare(m0_setup, disposition="required_claim")
    made = _claim(journal, reservation, "effect-first")
    ref = m0_setup.evidence.synchronize(journal.effects.run_id, m0_setup.owner).reference("claim", made.sequence)

    def revalidate(_):
        path = journal.effects.path
        path.write_bytes(path.read_bytes().replace(b"effect-first", b"effect-other"))
        return True

    with pytest.raises(EvidenceError):
        m0_setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=ref, revalidate=revalidate)
    assert _event_count(m0_setup, "dispatch_granted") == 0
    assert not m0_setup.store._permits


def test_settlement_cannot_use_another_claim_with_same_action(m0_setup):
    cursor, ticket, attachment, journal, reservation = _prepare(m0_setup, disposition="required_claim")
    authorized = _claim(journal, reservation, "effect-first")
    other = _claim(journal, reservation, "effect-other")
    ref = m0_setup.evidence.synchronize(journal.effects.run_id, m0_setup.owner).reference("claim", authorized.sequence)
    cursor, permit = m0_setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=ref, revalidate=lambda _: True)
    with m0_setup.store.enter(permit):
        outcome = journal.effects.outcome(effect_id=other.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS,
                                          impact=fx.Impact.POSSIBLE, execution_id=reservation.action_id + ":execution:1")
    ref = m0_setup.evidence.synchronize(journal.effects.run_id, m0_setup.owner).reference("outcome", outcome.sequence)
    with pytest.raises(Conflict, match="canonical terminal outcome"):
        m0_setup.store.link_evidence(cursor, ticket, attachment, reservation, references=(ref,), result_ref="wrong",
                                    action_dispatch_id=reservation.action_id + ":execution:1")
    assert _event_count(m0_setup, "evidence_linked") == 0


def test_finalization_refuses_unlinked_canonical_claim(m0_setup):
    cursor, ticket, attachment, journal, reservation, _, verify = _settled_effect(m0_setup)
    _claim(journal, reservation, "effect-without-resolution")
    with pytest.raises(Conflict, match="lacks an acknowledged operation resolution"):
        _finalize(m0_setup, cursor, ticket, attachment, verify)
    assert _event_count(m0_setup, "durable_finalized") == 0


@pytest.mark.parametrize("fault", ["contention", "cancel_before_commit", "cancel_after_commit", "lost_ack"])
def test_abandonment_faults_preserve_actual_entry_uncertainty(m0_setup, fault):
    cursor, ticket, attachment, reservation, permit = _grant_read(m0_setup)
    after_commit = fault in {"cancel_after_commit", "lost_ack"}

    def fail(stage):
        if stage == ("after_commit" if after_commit else "before_commit"):
            if fault.startswith("cancel"):
                raise asyncio.CancelledError()
            if fault == "contention":
                raise sqlite3.OperationalError("database is locked")
            raise OSError("lost acknowledgment")

    m0_setup.store.failpoint = fail
    expected = asyncio.CancelledError if fault.startswith("cancel") else OutcomeUnknown
    with pytest.raises(expected):
        m0_setup.store.abandon_grant(cursor, ticket, attachment, reservation, permit, reason_ref="cancel")
    assert _event_count(m0_setup, "dispatch_abandoned") == after_commit
    assert m0_setup.store._permits[id(permit)] is permit
    m0_setup.store.failpoint = lambda _: None

    if after_commit:
        with pytest.raises(OutcomeUnknown), m0_setup.store.enter(permit):
            pytest.fail("ambiguous permit entered")
        restarted = ExecutionStore(m0_setup.factory, **m0_setup.kwargs)
        with pytest.raises(Conflict), restarted.enter(permit):
            pytest.fail("a new writer recovered live permission")
        return

    cancellation = m0_setup.store.cancel(cursor, ticket, reason_ref="cancel")
    updated = m0_setup.store.abandon_grant(cancellation, ticket, attachment, reservation, permit, reason_ref="cancel")
    assert m0_setup.store.abandon_grant(cancellation, ticket, attachment, reservation, permit, reason_ref="cancel") == updated
    with pytest.raises(Conflict, match="Immutable"):
        m0_setup.store.abandon_grant(updated, ticket, attachment, reservation, permit, reason_ref="changed")
    with pytest.raises(Conflict, match="already resolved"):
        m0_setup.store.link_evidence(updated, ticket, attachment, reservation, result_ref="fake", read_receipt_ref="fake")
    with wal_read_only_database(m0_setup.path) as conn:
        report, = inventory(conn, m0_setup.authority, m0_setup.evidence)
        assert "control_event_integrity" not in report.issues and "control_projection_mismatch" not in report.issues
    assert _event_count(m0_setup, "dispatch_abandoned") == 1


def test_wrong_permit_and_resource_keys_cannot_resolve_operation(m0_setup):
    cursor, ticket, attachment, reservation, permit = _grant_read(m0_setup)
    with pytest.raises(Conflict, match="unavailable"):
        m0_setup.store.abandon_grant(cursor, ticket, attachment, reservation, replace(permit), reason_ref="wrong")
    with pytest.raises(Conflict, match="reservation"):
        m0_setup.store.abandon_grant(cursor, ticket, attachment, replace(reservation, resource_keys=("fs:wrong",)),
                                    permit, reason_ref="wrong")
    with pytest.raises(Conflict, match="no acknowledged producer entry"):
        m0_setup.store.link_evidence(cursor, ticket, attachment, reservation, result_ref="fake", read_receipt_ref="fake")
    with m0_setup.store.enter(permit):
        with pytest.raises(Conflict, match="cleanup remains owned"):
            m0_setup.store.link_evidence(cursor, ticket, attachment, reservation, result_ref="result", read_receipt_ref="actual")
    with pytest.raises(Conflict, match="already entered"):
        m0_setup.store.abandon_grant(cursor, ticket, attachment, reservation, permit, reason_ref="wrong")
    with pytest.raises(Conflict, match="reservation"):
        m0_setup.store.link_evidence(cursor, ticket, attachment, replace(reservation, resource_keys=None),
                                     result_ref="result", read_receipt_ref="actual")
    with pytest.raises(Conflict, match="Authoritative classified-read"):
        m0_setup.store.link_evidence(cursor, ticket, attachment, reservation, result_ref="result",
                                    read_receipt_ref="actual", action_dispatch_id=reservation.action_id + ":execution:1")
    assert _event_count(m0_setup, "evidence_linked") == 0


def test_physical_schema_change_invalidates_writer_readiness(m0_setup):
    assert m0_setup.store.admit(m0_setup.authority, "first", _request()).created
    with m0_setup.factory() as conn:
        conn.execute("DROP TRIGGER b2_events_no_delete")
    with pytest.raises(Conflict, match="schema differs"):
        m0_setup.store.admit(m0_setup.other, "second", _request())
    assert _event_count(m0_setup, "execution_admitted") == 1


def test_entry_settlement_and_abandonment_race_never_marks_both(m0_setup):
    cursor, ticket, attachment, reservation, permit = _grant_read(m0_setup, resource_keys=None)
    barrier = Barrier(2, timeout=5)

    def producer():
        barrier.wait()
        try:
            with m0_setup.store.enter(permit):
                pass
        except Conflict:
            return False
        m0_setup.store.link_evidence(cursor, ticket, attachment, reservation, result_ref="result",
                                    read_receipt_ref="actual", action_dispatch_id=reservation.action_id + ":execution:1")
        return True

    def abandon():
        barrier.wait()
        try:
            m0_setup.store.abandon_grant(cursor, ticket, attachment, reservation, permit, reason_ref="race")
        except Conflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        entered = executor.submit(producer)
        abandoned = executor.submit(abandon)
        ran, stopped = entered.result(timeout=8), abandoned.result(timeout=8)
    assert ran != stopped
    assert _event_count(m0_setup, "dispatch_abandoned") == stopped
    assert _event_count(m0_setup, "evidence_linked") == ran


@pytest.mark.parametrize("large", ["wal", "main"])
def test_readonly_wal_budget_counts_main_and_sidecar(tmp_path, monkeypatch, large):
    path = tmp_path / "app?local.db"
    limit = 128 * 1024
    with sqlite3.connect(path, isolation_level=None) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE data(payload BLOB)")
        writer.execute("INSERT INTO data VALUES (zeroblob(2048))")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if large == "wal":
            for i in range(40):
                writer.execute("UPDATE data SET payload=?", (bytes([i]) * 2048,))
            assert path.stat().st_size < limit
            assert path.with_name(path.name + "-wal").stat().st_size > limit
            assert writer.execute("PRAGMA page_count").fetchone()[0] * 4096 < limit
        else:
            writer.execute("INSERT INTO data VALUES (zeroblob(200000))")
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert path.stat().st_size > limit

        real_connect = sqlite3.connect

        def connect(filename, *args, **kwargs):
            assert filename != ":memory:", "large inspection allocated an in-memory copy"
            return real_connect(filename, *args, **kwargs)

        monkeypatch.setattr(inspection, "_WAL_BACKUP_LIMIT", limit)
        monkeypatch.setattr(inspection.sqlite3, "connect", connect)
        with wal_read_only_database(path) as snapshot:
            assert snapshot.execute("SELECT COUNT(*) FROM data").fetchone() == (1 if large == "wal" else 2,)
            writer.execute("INSERT INTO data VALUES (zeroblob(2048))")
            assert snapshot.execute("SELECT COUNT(*) FROM data").fetchone() == (1 if large == "wal" else 2,)
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                snapshot.execute("DELETE FROM data")


def test_wal_backup_copies_only_pages_in_pinned_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    with sqlite3.connect(path, isolation_level=None) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE data (payload BLOB)")
        writer.execute("INSERT INTO data VALUES (zeroblob(8))")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        real_connect = sqlite3.connect

        class ConcurrentReader(sqlite3.Connection):
            def backup(self, dest, *args, **kwargs):
                writer.execute("INSERT INTO data VALUES (zeroblob(256000))")
                return super().backup(dest, *args, **kwargs)

        def connect(filename, *args, **kwargs):
            if filename != ":memory:":
                kwargs["factory"] = ConcurrentReader
            return real_connect(filename, *args, **kwargs)

        monkeypatch.setattr(inspection, "_WAL_BACKUP_LIMIT", 128 * 1024)
        monkeypatch.setattr(inspection.sqlite3, "connect", connect)
        with wal_read_only_database(path) as snapshot:
            assert snapshot.execute("SELECT length(payload) FROM data").fetchall() == [(8,)]
        assert writer.execute("SELECT COUNT(*) FROM data").fetchone() == (2,)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["refused_entry", "failed_receipt"])
async def test_r_a1_keeps_unentered_coroutine_closed_and_delivers_once(m0_setup, monkeypatch, mode):
    _, _, _, journal = _active(m0_setup)
    receipts = []
    operations = []

    class Hook:
        async def reserve(self, _journal, action, capture):
            return action

        async def grant(self, reservation, capture):
            return reservation

        @contextmanager
        def enter_dispatch(self, permit):
            if mode == "refused_entry":
                raise Conflict("entry refused")
            yield

        def operation_settled(self, receipt):
            receipts.append(receipt)
            if mode == "failed_receipt":
                raise Conflict("receipt refused")

    hook = Hook()
    monkeypatch.setattr(journal_module, "_current_hook", lambda *_: hook)
    block = SimpleNamespace(tool_type="read_file", content="/private/fixture")

    @journal_module.record_action
    async def tool(block):
        async def producer():
            operations.append("entered")
            return {"exit_code": 0}

        operation = producer()
        operations.append(operation)
        return "fixture", await journal_module.dispatched(operation)

    with journal_module.bind_journal(journal):
        action = journal.propose(block, "fixture")
        with pytest.raises(Conflict, match="entry refused" if mode == "refused_entry" else "receipt refused"):
            await journal_module.execute_action(tool, action, block)

    assert operations[0].cr_frame is None
    assert len(receipts) == 1
    assert (receipts[0].dispatch_id is None) == (mode == "refused_entry")
    assert ("entered" in operations) == (mode == "failed_receipt")
    if mode == "refused_entry":
        assert receipts[0].append_disposition == "FAILED"
