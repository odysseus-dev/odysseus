"""Faults, real process death, cancellation and read-only inventory."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.test_hv2_lane_a_store import setup, attached, active, operation, claim, request, saved
from src.agent_runtime.durability.contracts import Conflict, EvidenceError, OutcomeUnknown, InspectionUnavailable
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.durability.inspection import inventory, read_only_database, lookup_result_ack
from src.agent_runtime.durability.contracts import digest
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime import effects as fx


def test_duplicate_submission_race_has_one_fresh_capability(setup):
    barrier = threading.Barrier(2)
    def admit():
        barrier.wait(timeout=5)
        return setup.store.admit(setup.authority, "race", request())
    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = list(pool.map(lambda _: admit(), range(2)))
    assert left.cursor == right.cursor
    assert sum(a.created for a in (left, right)) == 1
    assert sum(a.ticket is not None for a in (left, right)) == 1


def test_two_waiters_cannot_consume_one_permit(setup):
    cursor, ticket, attachment, _ = attached(setup)
    cursor, permit = setup.store.grant_invocation_start(cursor, ticket, attachment)
    # Both callers reach the same execution-lock acquisition. This exposed
    # the original check-before-lock race deterministically.
    ready = threading.Barrier(2)
    actual = threading.RLock()
    thread_state = threading.local()
    class ContendedLock:
        def __enter__(self):
            if not getattr(thread_state, "arrived", False):
                thread_state.arrived = True
                ready.wait(timeout=5)
            actual.acquire()
        def __exit__(self, *args):
            actual.release()
    setup.store._locks[cursor.logical_execution_id] = ContendedLock()
    entries = []
    def start():
        try:
            with setup.store.enter(permit):
                entries.append("body")
            return "entered"
        except Conflict:
            return "rejected"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start(), range(2)))
    assert sorted(results) == ["entered", "rejected"] and entries == ["body"]


def test_independent_bodies_are_concurrent_and_cleanup_not_inferred(setup):
    first = attached(setup, "one")
    second = attached(setup, "two")
    grants = [setup.store.grant_invocation_start(c, t, a) for c, t, a, _ in (first, second)]
    barrier = threading.Barrier(2)
    def body(index):
        cursor, permit = grants[index]
        _, ticket, _, _ = (first, second)[index]
        with setup.store.enter(permit):
            barrier.wait(timeout=5)
            with pytest.raises(Conflict, match="Cleanup"):
                setup.store.milestone(cursor, ticket, "cleanup_settled", reference="premature")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(body, (0, 1)))
    assert not setup.store._inflight


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_grant_ambiguity_never_issues_producer_permit(setup, stage):
    cursor, ticket, attachment, _ = active(setup)
    reservation = operation(attachment, "classified_read")
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    def fail(point):
        if point == stage:
            raise OSError("lost write")
    setup.store.failpoint = fail
    with pytest.raises((OSError, OutcomeUnknown)):
        setup.store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=lambda _: True)
    assert setup.store._permits == {}
    conn = setup.factory()
    count = conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='dispatch_granted'").fetchone()[0]
    assert count == (1 if stage == "after_commit" else 0)
    conn.close()


def test_cancel_after_grant_prevents_unentered_body(setup):
    cursor, ticket, attachment, _ = active(setup)
    reservation = operation(attachment, "classified_read")
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    cursor, permit = setup.store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=lambda _: True)
    setup.store.cancel(cursor, ticket, reason_ref="cancel")
    calls = []
    with pytest.raises(Conflict):
        with setup.store.enter(permit):
            calls.append("producer")
    assert not calls


def test_unknown_grant_cannot_be_hidden_by_fresh_action_number(setup):
    cursor, ticket, attachment, _ = active(setup)
    first = operation(attachment, "classified_read")
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, first)
    cursor, _ = setup.store.grant_dispatch(cursor, ticket, attachment, first, revalidate=lambda _: True)
    action_id = attachment.journal_invocation_id + ":action:2"
    second = replace(first, action_id=action_id, logical_step_ref=action_id)
    with pytest.raises(Conflict, match="unresolved"):
        setup.store.prepare_operation(cursor, ticket, attachment, second)


def test_inspector_imports_do_not_initialize_application_database():
    result = subprocess.run([sys.executable, "-c", """
import sys
import src.agent_runtime.durability.inspection
assert 'core.database' not in sys.modules
assert 'core.session_manager' not in sys.modules
"""], capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode()


def test_sqlite_busy_blocks_without_fallback(setup):
    blocker = setup.factory()
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(OutcomeUnknown):
            setup.store.admit(setup.authority, "busy", request())
    finally:
        blocker.rollback()
        blocker.close()


def test_save_rollback_and_lost_ack_keep_one_result(setup):
    cursor, ticket, _, _ = active(setup)
    setup.store.failpoint = lambda stage: (_ for _ in ()).throw(OSError("lost ack")) if stage == "after_commit" else None
    with pytest.raises(OutcomeUnknown):
        saved(setup, cursor, ticket)
    conn = setup.factory()
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='result_saved'").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='durable_finalized'").fetchone() == (0,)
    conn.close()
    with read_only_database(setup.path) as snapshot:
        ack = lookup_result_ack(snapshot, setup.authority, cursor.logical_execution_id,
            result_key="result1", payload_digest=digest({"answer": "actual result"}),
            verify_result=lambda c,r,o,s,d:c.execute("SELECT 1 FROM messages WHERE id=? AND owner=? AND session_id=? AND payload_digest=?", (r,o,s,d)).fetchone() is not None)
        assert ack.committed_ref == "result1"
    assert not setup.store._permits


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_cancellation_during_short_owned_write_remains_observable(setup, stage):
    # Writes are synchronous and bounded: there is no detached DB worker whose
    # cancellation could be mistaken for rollback. Inject cancellation at each
    # side of the actual commit and retain its original exception.
    def cancel(point):
        if point == stage:
            raise asyncio.CancelledError()
    setup.store.failpoint = cancel
    with pytest.raises(asyncio.CancelledError):
        setup.store.admit(setup.authority, "cancelled-write", request())
    conn = setup.factory()
    assert conn.execute("SELECT COUNT(*) FROM b2_executions").fetchone()[0] == (stage == "after_commit")
    conn.close()
    assert setup.store._tickets == {} and setup.store._permits == {}


@pytest.mark.parametrize("which", ["file", "directory"])
def test_receipt_sync_failure_cannot_admit_producer(setup, monkeypatch, which):
    cursor, ticket, attachment, journal = active(setup)
    reservation = operation(attachment)
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    made = claim(setup, journal, reservation)
    real = os.fsync
    calls = []
    def fail(fd):
        calls.append(fd)
        if which == "file" or len(calls) > 1:
            raise OSError("required sync failure")
        return real(fd)
    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(EvidenceError):
        setup.evidence.synchronize(journal.effects.run_id, setup.owner)
    ref = setup.evidence.inspect(journal.effects.run_id).reference("claim", made.sequence)
    with pytest.raises(EvidenceError):
        setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=ref, revalidate=lambda _: True)


def test_present_or_copied_sync_reference_cannot_grant(setup):
    cursor, ticket, attachment, journal = active(setup)
    reservation = operation(attachment)
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    made = claim(setup, journal, reservation)
    reference = setup.evidence.synchronize(journal.effects.run_id, setup.owner).reference("claim", made.sequence)
    with pytest.raises(EvidenceError):
        setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=replace(reference), revalidate=lambda _: True)


def test_read_only_inventory_never_changes_files_or_resumes(setup):
    cursor, ticket, attachment, journal = active(setup)
    reservation = operation(attachment)
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    claim(setup, journal, reservation)
    ref = setup.evidence.synchronize(journal.effects.run_id, setup.owner).reference("claim", 1)
    setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=ref, revalidate=lambda _: True)
    def files():
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in setup.path.parent.rglob("*") if p.is_file()}
    before = files()
    for _ in range(2):
        with read_only_database(setup.path) as snapshot:
            report = inventory(snapshot, setup.authority, setup.evidence)
            assert len(report) == 1 and not report[0].resumable
            assert "granted_operation_outcome_unknown" in report[0].issues
            assert "canonical_effect_unsettled" in report[0].issues
            assert inventory(snapshot, setup.other, setup.evidence) == ()
    assert files() == before


def test_live_wal_inspection_reports_unavailable_without_sidecar_writes(setup):
    conn = setup.factory()
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    conn.execute("UPDATE sessions SET owner=owner")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in setup.path.parent.iterdir() if p.is_file()}
    with pytest.raises(InspectionUnavailable):
        with read_only_database(setup.path):
            pytest.fail("unsafe WAL view published")
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in setup.path.parent.iterdir() if p.is_file()} == before
    conn.close()


def test_sqlalchemy_raw_connection_adapter_uses_existing_infrastructure(setup):
    from sqlalchemy import create_engine
    engine = create_engine("sqlite:///" + str(setup.path))
    store = ExecutionStore(engine.raw_connection, **setup.kwargs)
    try:
        assert store.admit(setup.authority, "sqlalchemy", request()).created
    finally:
        engine.dispose()


def test_real_owner_death_releases_domain_without_replaying_work(tmp_path):
    database = tmp_path / "app.db"
    sqlite3.connect(database).close()
    directory = tmp_path / "effects"
    directory.mkdir()
    code = """
import signal,sys
from src.agent_runtime.durability.ownership import LocalDomainOwnership
LocalDomainOwnership.acquire(sys.argv[1],sys.argv[2],enabled=True)
print('owned',flush=True)
signal.pause()
"""
    child = subprocess.Popen([sys.executable, "-c", code, str(database), str(directory)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        import select
        ready, _, _ = select.select([child.stdout], [], [], 10)
        assert ready and child.stdout.readline().strip() == "owned"
        with pytest.raises(BlockingIOError):
            LocalDomainOwnership.acquire(database, directory, enabled=True)
    finally:
        child.kill()
        child.communicate(timeout=10)
    owner = LocalDomainOwnership.acquire(database, directory, enabled=True)
    owner.check()
    assert not list(directory.glob("*.jsonl"))


def test_alternate_lock_directory_cannot_alias_one_database(setup, tmp_path):
    alternative = tmp_path / "alternative"
    alternative.mkdir()
    with pytest.raises(Conflict, match="canonical sibling"):
        LocalDomainOwnership.acquire(setup.path, alternative, enabled=True)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")
def test_fork_child_cannot_inherit_or_release_parent_proof(setup):
    pid = os.fork()
    if pid == 0:
        try:
            setup.owner.check()
        except Conflict:
            os._exit(0)
        os._exit(20)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    setup.owner.check()
    probe = subprocess.run([sys.executable, "-c", """
import sys
from src.agent_runtime.durability.ownership import LocalDomainOwnership
try:
 LocalDomainOwnership.acquire(sys.argv[1],sys.argv[2],enabled=True)
except BlockingIOError:
 sys.exit(0)
sys.exit(30)
""", str(setup.path), str(setup.directory)], capture_output=True, timeout=10)
    assert probe.returncode == 0, probe.stderr.decode()
