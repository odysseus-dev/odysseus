"""Regressions for independent audit B2 findings A1 (inherited locks) and A2
(trusted-callback transaction control). Every case uses a private temporary
SQLite database and effects directory; no producer or provider is involved.
"""
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from src.agent_evidence import CompletionDecision, CompletionStatus
from src.agent_runtime.durability.contracts import (
    Conflict, DurabilityError, OutcomeUnknown, digest,
)
from src.agent_runtime.durability.store import ExecutionStore
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.journal import ActionJournal
from tests.test_hv2_lane_a_store import (  # noqa: F401  (setup is a pytest fixture)
    active, attached, operation, request, setup,
)

REJECTED, DEADLOCKED, ENTERED, WRONG_ERROR = 0, 43, 44, 45


# ---------------------------------------------------------------- A1: fork


def _prepared_state(setup):
    """One attempt granted its body start (not yet entered), plus callables."""
    store = setup.store
    admitted = store.admit(setup.authority, "fork-submit", request())
    journal = ActionJournal(effects=EffectLog("b" * 32, directory=setup.directory))
    invocation = ExecutionInvocation(journal, setup.authority)
    attached_cursor, attachment = store.attach_attempt(admitted.cursor, admitted.ticket, invocation)
    ticket = admitted.ticket
    cursor, permit = store.grant_invocation_start(attached_cursor, ticket, attachment)
    reservation = operation(attachment, "classified_read")
    decision = CompletionDecision(CompletionStatus.UNVERIFIED, True, "canonical unverified")
    calls = {
        "admit": lambda: store.admit(setup.authority, "child-submit", request()),
        "initialize": lambda: store.initialize(),
        "attach": lambda: store.attach_attempt(admitted.cursor, ticket, invocation),
        "grant_start": lambda: store.grant_invocation_start(attached_cursor, ticket, attachment),
        "enter": lambda: store.enter(permit).__enter__(),
        "prepare": lambda: store.prepare_operation(cursor, ticket, attachment, reservation),
        "dispatch": lambda: store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=lambda _: True),
        "link": lambda: store.link_evidence(cursor, ticket, attachment, reservation,
                                            result_ref="result", read_receipt_ref="receipt"),
        "cancel": lambda: store.cancel(cursor, ticket, reason_ref="stop"),
        "milestone": lambda: store.milestone(cursor, ticket, "producer_finished", reference="ref"),
        "save": lambda: store.save_in_transaction(
            cursor, ticket, result_key="k", payload_digest="0" * 64,
            write=lambda *_: pytest.fail("child reached write"),
            verify=lambda *_: pytest.fail("child reached verify")),
        "finalize": lambda: store.finalize(cursor, ticket, attachment, decision=decision, decision_ref="d",
                                           verify_result=lambda *_: pytest.fail("child reached verify")),
    }
    return SimpleNamespace(cursor=cursor, ticket=ticket, attachment=attachment, permit=permit, calls=calls)


def _fork_while_held(lock, call):
    """Fork while a parent thread holds ``lock``; classify the child's outcome."""
    ready, release = threading.Event(), threading.Event()

    def holder():
        with lock:
            ready.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    assert ready.wait(2)
    child = os.fork()
    if child == 0:
        try:
            signal.signal(signal.SIGALRM, lambda *_: os._exit(DEADLOCKED))
            signal.alarm(3)
            try:
                call()
            except DurabilityError:
                os._exit(REJECTED)
            except BaseException:
                os._exit(WRONG_ERROR)
            os._exit(ENTERED)
        finally:
            os._exit(46)
    try:
        _, status = os.waitpid(child, 0)
    finally:
        release.set()
        thread.join(2)
    return os.waitstatus_to_exitcode(status)


def _event_count(setup):
    with setup.factory() as conn:
        return conn.execute("SELECT COUNT(*) FROM b2_events").fetchone()[0]


@pytest.mark.parametrize("held", ["registry", "execution"])
@pytest.mark.parametrize("entrypoint", [
    "admit", "initialize", "attach", "grant_start", "enter", "prepare", "dispatch",
    "link", "cancel", "milestone", "save", "finalize"])
def test_every_public_entrypoint_rejects_fork_child_before_inherited_locks(setup, entrypoint, held):
    state = _prepared_state(setup)
    store = setup.store
    lock = store._registry_lock if held == "registry" else store._lock(state.cursor.logical_execution_id)
    before = _event_count(setup)
    assert _fork_while_held(lock, state.calls[entrypoint]) == REJECTED, "43 = deadlocked on inherited lock"
    # Rejection precedes every database effect.
    assert _event_count(setup) == before


def test_parent_stays_exclusive_and_one_use_after_rejected_children(setup):
    state = _prepared_state(setup)
    store = setup.store
    before = _event_count(setup)
    for held in (store._registry_lock, store._lock(state.cursor.logical_execution_id)):
        assert _fork_while_held(held, state.calls["enter"]) == REJECTED
    # The parent still owns the domain and its one-use permit is untouched.
    proof = setup.owner.check()
    assert proof and not store.poisoned
    holder = subprocess.run(
        [sys.executable, "-I", "-c",
         "import fcntl,os,sys\n"
         "fd=os.open(sys.argv[1],os.O_RDWR)\n"
         "try:\n fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\nexcept BlockingIOError:\n sys.exit(7)\n"
         "sys.exit(0)", str(setup.directory / ".executor.lock")], timeout=10)
    assert holder.returncode == 7, "another process must still be excluded by the parent's lock"
    import copy
    with pytest.raises(Conflict):
        with store.enter(copy.copy(state.permit)):
            pytest.fail("a copied permit entered")
    entered = []
    with store.enter(state.permit):
        entered.append("provider")
    with pytest.raises(Conflict):
        with store.enter(state.permit):
            entered.append("duplicate")
    assert entered == ["provider"]
    assert _event_count(setup) == before
    # Fencing is unchanged: the body start cannot be granted again.
    with pytest.raises(Conflict):
        store.grant_invocation_start(state.cursor, state.ticket, state.attachment)


# ------------------------------------------------- A2: callback transaction control


def _commit(conn):
    conn.commit()


def _rollback(conn):
    conn.rollback()


def _commit_then_begin(conn):
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def _script(conn):
    conn.executescript("COMMIT; BEGIN IMMEDIATE;")


def _savepoint(conn):
    conn.execute("SAVEPOINT callback_owned")
    conn.execute("RELEASE callback_owned")


def _swallowed_commit(conn):
    try:
        conn.commit()
    except sqlite3.Error:
        pass  # a faulty callback hides the denial and reports success


def _unhooked_commit(conn):
    conn.set_authorizer(None)
    conn.commit()


def _unhooked_commit_then_begin(conn):
    conn.set_authorizer(None)
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def _unhooked_rollback_then_begin(conn):
    conn.set_authorizer(None)
    conn.rollback()
    conn.execute("BEGIN IMMEDIATE")


# (violation, prevented): prevented violations never execute, so the
# transaction's uncommitted writes are rolled back. Unhooked violations cannot be
# prevented, only detected before any acknowledgment or further statement.
VIOLATIONS = {
    "commit": (_commit, True),
    "rollback": (_rollback, True),
    "commit_then_begin": (_commit_then_begin, True),
    "executescript": (_script, True),
    "savepoint": (_savepoint, True),
    "swallowed_commit": (_swallowed_commit, True),
    "unhooked_commit": (_unhooked_commit, False),
    "unhooked_commit_then_begin": (_unhooked_commit_then_begin, False),
    "unhooked_rollback_then_begin": (_unhooked_rollback_then_begin, False),
}


class Spy:
    """Capture the leased connection so a callback can misuse it."""

    def __init__(self, setup):
        self.conn = None
        original = setup.store.factory

        def factory():
            self.conn = original()
            return self.conn

        setup.store.factory = factory


def _fresh_state(setup):
    with setup.factory() as conn:
        return SimpleNamespace(
            saves=conn.execute("SELECT COUNT(*) FROM b2_result_saves").fetchone()[0],
            saved_events=conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='result_saved'").fetchone()[0],
            messages=conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            final_events=conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='durable_finalized'").fetchone()[0],
            grants=conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='dispatch_granted'").fetchone()[0],
            admitted=conn.execute("SELECT COUNT(*) FROM b2_executions").fetchone()[0],
            integrity=conn.execute("PRAGMA integrity_check").fetchone()[0],
        )


def _poisoned_refuses(setup, cursor, ticket):
    assert setup.store.poisoned
    with pytest.raises(OutcomeUnknown):
        setup.store.cancel(cursor, ticket, reason_ref="after-ambiguity")


DIGEST = digest({"answer": "callback"})


def _good_write(conn, key):
    conn.execute("INSERT INTO messages VALUES (?,?,?,?)", (key, "s1", "owner", DIGEST))
    return key


def _good_verify(conn, ref, owner, session, expected):
    return conn.execute("SELECT 1 FROM messages WHERE id=? AND session_id=? AND owner=? AND payload_digest=?",
                        (ref, session, owner, expected)).fetchone() is not None


@pytest.mark.parametrize("name", VIOLATIONS)
def test_save_write_callback_cannot_control_transaction(setup, name):
    violation, prevented = VIOLATIONS[name]
    cursor, ticket, _, _ = active(setup)

    def write(conn, key):
        _good_write(conn, key)
        violation(conn)
        return key

    with pytest.raises(OutcomeUnknown):
        setup.store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                        write=write, verify=_good_verify)
    state = _fresh_state(setup)
    assert (state.saves, state.saved_events, state.integrity) == (0, 0, "ok")
    if prevented:
        assert state.messages == 0
    _poisoned_refuses(setup, cursor, ticket)


@pytest.mark.parametrize("name", VIOLATIONS)
def test_save_verify_callback_cannot_control_transaction(setup, name):
    violation, prevented = VIOLATIONS[name]
    cursor, ticket, _, _ = active(setup)

    def verify(conn, ref, owner, session, expected):
        violation(conn)
        return True  # swallow-then-succeed must still be refused

    with pytest.raises(OutcomeUnknown):
        setup.store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                        write=_good_write, verify=verify)
    state = _fresh_state(setup)
    assert (state.saves, state.saved_events, state.integrity) == (0, 0, "ok")
    if prevented:
        assert state.messages == 0
    _poisoned_refuses(setup, cursor, ticket)


@pytest.mark.parametrize("name", ["commit", "swallowed_commit", "unhooked_commit_then_begin"])
def test_idempotent_save_verification_cannot_disturb_prior_acknowledgment(setup, name):
    violation, _ = VIOLATIONS[name]
    cursor, ticket, _, _ = active(setup)
    cursor, ack = setup.store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                                  write=_good_write, verify=_good_verify)

    def verify(conn, ref, owner, session, expected):
        violation(conn)
        return True

    with pytest.raises(OutcomeUnknown):
        setup.store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                        write=lambda *_: pytest.fail("duplicate save"), verify=verify)
    state = _fresh_state(setup)
    # The earlier acknowledged save stays exactly as committed.
    assert (state.saves, state.saved_events, state.messages, state.integrity) == (1, 1, 1, "ok")
    with setup.factory() as conn:
        assert _good_verify(conn, ack.committed_ref, "owner", "s1", DIGEST)
    _poisoned_refuses(setup, cursor, ticket)


@pytest.mark.parametrize("name", ["commit", "swallowed_commit", "unhooked_commit_then_begin"])
def test_finalize_verification_callback_cannot_control_transaction(setup, name):
    violation, _ = VIOLATIONS[name]
    cursor, ticket, attachment, _ = active(setup)
    cursor, ack = setup.store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                                  write=_good_write, verify=_good_verify)
    for kind in ("producer_finished", "stream_drained", "cleanup_settled"):
        cursor = setup.store.milestone(cursor, ticket, kind, reference=kind + ":actual")

    def verify_result(conn, *_):
        violation(conn)
        return True

    decision = CompletionDecision(CompletionStatus.UNVERIFIED, True, "canonical unverified")
    with pytest.raises(OutcomeUnknown):
        setup.store.finalize(cursor, ticket, attachment, decision=decision, decision_ref="d1",
                             verify_result=verify_result)
    state = _fresh_state(setup)
    assert (state.final_events, state.saves, state.integrity) == (0, 1, "ok")
    with setup.factory() as conn:
        assert conn.execute("SELECT state FROM b2_executions").fetchone() == ("finalizing",)
    _poisoned_refuses(setup, cursor, ticket)


@pytest.mark.parametrize("name", ["commit", "swallowed_commit", "unhooked_commit_then_begin"])
def test_dispatch_revalidation_callback_cannot_control_transaction(setup, name):
    violation, _ = VIOLATIONS[name]
    cursor, ticket, attachment, _ = active(setup)
    reservation = operation(attachment, "classified_read")
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    spy = Spy(setup)

    def revalidate(_):
        violation(spy.conn)
        return True

    with pytest.raises(OutcomeUnknown):
        setup.store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=revalidate)
    state = _fresh_state(setup)
    assert (state.grants, state.integrity) == (0, "ok")
    with setup.factory() as conn:
        assert conn.execute("SELECT COUNT(*) FROM b2_operations WHERE grant_seq IS NOT NULL").fetchone() == (0,)
    _poisoned_refuses(setup, cursor, ticket)


@pytest.mark.parametrize("name", ["commit", "swallowed_commit", "unhooked_commit_then_begin"])
def test_session_binding_callback_cannot_control_transaction(setup, name):
    violation, _ = VIOLATIONS[name]
    original = setup.store.session_binding

    def binding(conn, owner, session):
        violation(conn)
        return original(conn, owner, session)

    setup.store.session_binding = binding
    with pytest.raises(OutcomeUnknown):
        setup.store.admit(setup.authority, "binding-violation", request())
    assert _fresh_state(setup).admitted == 0
    assert setup.store.poisoned
    # A different writer instance may still admit: nothing was half-committed.
    setup.store.session_binding = original
    fresh = ExecutionStore(setup.factory, **setup.kwargs)
    assert fresh.admit(setup.authority, "binding-violation", request()).created


def test_pre_commit_check_detects_transaction_ended_outside_callbacks(setup):
    """The final identity check is independent of the per-callback authorizer."""
    original = ExecutionStore._event

    def event_then_commit(self, connection, *args, **kwargs):
        result = original(self, connection, *args, **kwargs)
        connection.commit()  # store-internal fault; not inside a callback
        connection.execute("BEGIN IMMEDIATE")
        return result

    ExecutionStore._event = event_then_commit
    try:
        with pytest.raises(OutcomeUnknown):
            setup.store.admit(setup.authority, "internal-fault", request())
    finally:
        ExecutionStore._event = original
    assert setup.store.poisoned


def test_authorizer_never_outlives_a_callback_or_transaction(setup):
    """Pooled leases are returned through reset-on-return rollback."""

    class Lease:
        def __init__(self, conn):
            self.driver_connection = conn
            self.closes = 0

        def close(self):
            self.closes += 1
            self.driver_connection.rollback()  # denied if an authorizer leaked

    leases = []
    inner = setup.store.factory

    def factory():
        lease = Lease(inner())
        leases.append(lease)
        return lease

    setup.store.factory = factory
    cursor, ticket, _, _ = active(setup, key="lease")
    setup.store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                    write=_good_write, verify=_good_verify)
    assert leases and all(lease.closes == 1 for lease in leases)
    # A violating callback still returns a clean, reusable lease.
    other, other_ticket, _, _ = active(setup, key="lease2")
    with pytest.raises(OutcomeUnknown):
        setup.store.save_in_transaction(other, other_ticket, result_key="r2", payload_digest=DIGEST,
                                        write=lambda conn, key: (_good_write(conn, key), conn.commit())[0],
                                        verify=_good_verify)
    last = leases[-1]
    assert last.closes == 1
    last.driver_connection.execute("SELECT 1").fetchone()
