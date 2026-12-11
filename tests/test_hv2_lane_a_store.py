"""Real temporary SQLite/JSONL barriers; external producers remain inert."""
from dataclasses import replace
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import sqlite3
from threading import Barrier
from types import SimpleNamespace

import pytest

from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.journal import ActionJournal
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime import effects as fx
from src.agent_runtime.durability.contracts import (
    Conflict, Disabled, OperationReservation, OutcomeUnknown, PreparedRequestV1,
    StaleAttempt, digest,
)
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.ownership import LocalDomainOwnership


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "app.db"
    directory = tmp_path / "effects"
    directory.mkdir()
    connection = sqlite3.connect(path)
    connection.executescript("""CREATE TABLE sessions(id TEXT PRIMARY KEY,owner TEXT);
        INSERT INTO sessions VALUES ('s1','owner'),('s2','other');
        CREATE TABLE messages(id TEXT PRIMARY KEY,session_id TEXT,owner TEXT,payload_digest TEXT);""")
    connection.close()
    ownership = LocalDomainOwnership.acquire(path, directory, enabled=True)
    authority = RequestAuthority.empty(owner="owner", session_id="s1")
    other = RequestAuthority.empty(owner="other", session_id="s2")
    evidence = EffectEvidence(directory)
    def factory():
        return sqlite3.connect(path, isolation_level=None, timeout=0.1)
    def session_binding(conn, owner, session):
        return conn.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?", (session, owner)).fetchone() is not None
    kwargs = dict(settings=StorageSettings("DELETE", "FULL", 50), ownership=ownership,
                  session_binding=session_binding, evidence=evidence, enabled=True)
    store = ExecutionStore(factory, **kwargs)
    store.initialize()
    return SimpleNamespace(store=store, factory=factory, kwargs=kwargs, owner=ownership,
                           authority=authority, other=other, evidence=evidence, directory=directory, path=path)


def request(**kwargs):
    return PreparedRequestV1("prepared:input1", "0" * 64, "main", **kwargs)


def attached(setup, key="submit1"):
    admitted = setup.store.admit(setup.authority, key, request())
    journal = ActionJournal(effects=EffectLog("b" * 32, directory=setup.directory))
    invocation = ExecutionInvocation(journal, setup.authority)
    cursor, attachment = setup.store.attach_attempt(admitted.cursor, admitted.ticket, invocation)
    return cursor, admitted.ticket, attachment, journal


def active(setup, key="submit1"):
    cursor, ticket, attachment, journal = attached(setup, key)
    cursor, permit = setup.store.grant_invocation_start(cursor, ticket, attachment)
    with setup.store.enter(permit):
        pass  # model-only inert invocation, cleanup settled by caller
    return cursor, ticket, attachment, journal


def operation(attachment, disposition="required_claim"):
    action_id = attachment.journal_invocation_id + ":action:1"
    return OperationReservation(attachment.journal_invocation_id, action_id, action_id, "1" * 64, "2" * 64, disposition)


def claim(setup, journal, reservation):
    return journal.effects.claim(effect_id="effect1", run_id=journal.run_id, action_id=reservation.action_id,
                                 operation=fx.OperationRef("bash", "", "3" * 64))


def saved(setup, cursor, ticket, key="result1"):
    payload_digest = digest({"answer": "actual result"})
    def write(conn, result_key):
        conn.execute("INSERT INTO messages VALUES (?,?,?,?)", (result_key, "s1", "owner", payload_digest))
        return result_key
    def verify(conn, ref, owner, session, expected):
        return conn.execute("SELECT 1 FROM messages WHERE id=? AND session_id=? AND owner=? AND payload_digest=?", (ref, session, owner, expected)).fetchone() is not None
    cursor, ack = setup.store.save_in_transaction(cursor, ticket, result_key=key, payload_digest=payload_digest, write=write, verify=verify)
    return cursor, ack, write, verify


def test_default_is_disabled_without_opening_database():
    store = ExecutionStore(lambda: pytest.fail("opened disabled store"))
    with pytest.raises(Disabled):
        store.initialize()


def test_submission_identity_and_authentication(setup):
    first = setup.store.admit(setup.authority, "same-key", request(max_tokens=0))
    assert first.created and first.ticket is not None and first.cursor.generation == 1
    duplicate = setup.store.admit(setup.authority, "same-key", request(max_tokens=0))
    assert not duplicate.created and duplicate.ticket is None and duplicate.cursor == first.cursor
    assert first.cursor.logical_execution_id != first.cursor.attempt_id
    with pytest.raises(Conflict):
        setup.store.admit(setup.authority, "same-key", request(max_tokens=None))
    second = setup.store.admit(setup.other, "same-key", request(max_tokens=0))
    assert second.cursor.logical_execution_id != first.cursor.logical_execution_id
    with pytest.raises(Conflict):
        setup.store.admit(None, "key", request())
    with pytest.raises(Conflict):
        setup.store.admit(RequestAuthority.empty(owner="owner", session_id="s2"), "key", request())


def test_immutable_attachment_and_exactly_one_model_body(setup):
    cursor, ticket, attachment, journal = attached(setup)
    cursor2, same = setup.store.attach_attempt(cursor, ticket, ExecutionInvocation(journal, setup.authority))
    assert same == attachment and cursor2 == cursor
    other_journal = ActionJournal(effects=journal.effects)
    with pytest.raises(Conflict):
        setup.store.attach_attempt(cursor, ticket, ExecutionInvocation(other_journal, setup.authority))
    with pytest.raises(Conflict):
        setup.store.attach_attempt(cursor, copy.copy(ticket), ExecutionInvocation(journal, setup.authority))
    cursor, permit = setup.store.grant_invocation_start(cursor, ticket, same)
    entries = []
    with setup.store.enter(permit):
        entries.append("provider")
    with pytest.raises(Conflict):
        with setup.store.enter(permit):
            entries.append("duplicate")
    with pytest.raises(Conflict):
        setup.store.grant_invocation_start(cursor, ticket, same)
    assert entries == ["provider"]


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_lost_admission_ack_never_returns_start_authority(setup, stage):
    def fail(point):
        if point == stage:
            raise OSError("injected acknowledgment failure")
    setup.store.failpoint = fail
    with pytest.raises((OSError, OutcomeUnknown)):
        setup.store.admit(setup.authority, "lost", request())
    fresh_store = ExecutionStore(setup.factory, **setup.kwargs)
    result = fresh_store.admit(setup.authority, "lost", request())
    assert result.created is (stage == "before_commit")
    if stage == "after_commit":
        assert result.ticket is None


def test_lost_body_start_ack_is_lookup_only(setup):
    cursor, ticket, attachment, _ = attached(setup)
    setup.store.failpoint = lambda stage: (_ for _ in ()).throw(OSError("lost")) if stage == "after_commit" else None
    with pytest.raises(OutcomeUnknown):
        setup.store.grant_invocation_start(cursor, ticket, attachment)
    assert setup.store._permits == {}
    other = ExecutionStore(setup.factory, **setup.kwargs)
    duplicate = other.admit(setup.authority, "submit1", request())
    assert not duplicate.created and duplicate.ticket is None
    conn = setup.factory()
    assert conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='invocation_start_granted'").fetchone() == (1,)
    conn.close()


def test_claim_grant_outcome_order_and_one_use_dispatch(setup):
    cursor, ticket, attachment, journal = active(setup)
    reservation = operation(attachment)
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    with pytest.raises(Conflict):
        setup.store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=lambda _: True)
    made = claim(setup, journal, reservation)
    refs = setup.evidence.synchronize(journal.effects.run_id, setup.owner)
    claim_ref = refs.reference("claim", made.sequence)
    cursor, permit = setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=claim_ref, revalidate=lambda _: True)
    with setup.store.enter(permit):
        journal.effects.outcome(effect_id=made.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS,
                                impact=fx.Impact.POSSIBLE, execution_id=reservation.action_id + ":execution:1")
    refs = setup.evidence.synchronize(journal.effects.run_id, setup.owner)
    cursor = setup.store.link_evidence(cursor, ticket, attachment, reservation,
                    references=[refs.reference("outcome", 2)], result_ref="actual:tool-result", action_dispatch_id=reservation.action_id + ":execution:1")
    with pytest.raises(Conflict):
        setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=claim_ref, revalidate=lambda _: True)
    assert fx.assess(made, refs.history).verdict is fx.EffectVerdict.UNVERIFIED


def test_concurrent_dispatch_grant_has_one_winner(setup):
    cursor, ticket, attachment, journal = active(setup)
    reservation = operation(attachment)
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    made = claim(setup, journal, reservation)
    refs = setup.evidence.synchronize(journal.effects.run_id, setup.owner)
    claim_ref = refs.reference("claim", made.sequence)
    start = Barrier(3)

    def grant():
        start.wait()
        try:
            return setup.store.grant_dispatch(
                cursor, ticket, attachment, reservation, claim=claim_ref,
                revalidate=lambda _: True,
            )
        except Conflict as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(grant) for _ in range(2)]
        start.wait()
        results = [attempt.result() for attempt in attempts]
    permits = [result[1] for result in results if isinstance(result, tuple)]
    assert len(permits) == 1
    assert len([result for result in results if isinstance(result, Conflict)]) == 1
    with setup.store.enter(permits[0]):
        with pytest.raises(Conflict, match="One-use"):
            with setup.store.enter(permits[0]):
                pass


def test_other_effect_outcome_cannot_settle_granted_claim(setup):
    cursor, ticket, attachment, journal = active(setup)
    reservation = operation(attachment)
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    granted = claim(setup, journal, reservation)
    refs = setup.evidence.synchronize(journal.effects.run_id, setup.owner)
    claim_ref = refs.reference("claim", granted.sequence)
    cursor, permit = setup.store.grant_dispatch(
        cursor, ticket, attachment, reservation, claim=claim_ref, revalidate=lambda _: True,
    )
    with setup.store.enter(permit):
        journal.effects.outcome(
            effect_id=granted.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS,
            impact=fx.Impact.POSSIBLE, execution_id=reservation.action_id + ":execution:1",
        )
        other = journal.effects.claim(
            effect_id="effect2", run_id=journal.run_id, action_id=reservation.action_id,
            operation=fx.OperationRef("bash", "", "4" * 64),
        )
        outcome = journal.effects.outcome(
            effect_id=other.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS,
            impact=fx.Impact.POSSIBLE, execution_id=reservation.action_id + ":execution:1",
        )
    refs = setup.evidence.synchronize(journal.effects.run_id, setup.owner)
    with pytest.raises(Conflict, match="exact granted effect outcome"):
        setup.store.link_evidence(
            cursor, ticket, attachment, reservation,
            references=[refs.reference("outcome", outcome.sequence)],
            result_ref="substituted", action_dispatch_id=reservation.action_id + ":execution:1",
        )
    with setup.factory() as connection:
        assert connection.execute(
            "SELECT evidence_refs FROM b2_operations WHERE action_id=?", (reservation.action_id,)
        ).fetchone() == (None,)


def test_cancel_blocks_new_start_but_allows_save_and_cleanup(setup):
    cursor, ticket, attachment, _ = active(setup)
    reservation = operation(attachment, "classified_read")
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    cursor = setup.store.cancel(cursor, ticket, reason_ref="stop:requested")
    with pytest.raises(Conflict, match="Cancellation"):
        setup.store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=lambda _: True)
    cursor = setup.store.milestone(cursor, ticket, "producer_finished", reference="producer:cancelled")
    cursor = setup.store.milestone(cursor, ticket, "cleanup_settled", reference="cleanup:joined")
    cursor, ack, _, _ = saved(setup, cursor, ticket)
    assert ack.committed_ref == "result1"


def test_stale_execution_cannot_use_new_attempt_authority(setup):
    cursor, ticket, attachment, _ = active(setup)
    # No production takeover API exists. Simulate a future explicitly admitted
    # epoch directly in fixture state to verify the old handle cannot cross it.
    conn = setup.factory()
    conn.execute("INSERT INTO b2_attempts(attempt_id,logical_execution_id,generation,owner_proof_ref,executor_pid,authority_ref,request_envelope) SELECT 'newattempt',logical_execution_id,2,owner_proof_ref,executor_pid,authority_ref,request_envelope FROM b2_attempts")
    conn.execute("UPDATE b2_executions SET current_attempt_id='newattempt',generation=2,row_revision=row_revision+1")
    conn.close()
    for forged in (cursor, replace(cursor, attempt_id="newattempt", generation=2, row_revision=cursor.row_revision + 1)):
        with pytest.raises(StaleAttempt):
            setup.store.cancel(forged, ticket, reason_ref="stale")


def test_idempotent_save_real_row_and_terminal_ordering(setup):
    from src.agent_evidence import CompletionDecision, CompletionStatus
    cursor, ticket, attachment, _ = active(setup)
    decision = CompletionDecision(CompletionStatus.FAILED, False, "canonical failure")
    with pytest.raises(Conflict):
        setup.store.finalize(cursor, ticket, attachment, decision=decision, decision_ref="decision1", verify_result=lambda *args: True)
    cursor, ack, write, verify = saved(setup, cursor, ticket)
    cursor2, ack2 = setup.store.save_in_transaction(cursor, ticket, result_key=ack.result_key,
                payload_digest=ack.payload_digest, write=lambda *args: pytest.fail("duplicate save"), verify=verify)
    assert cursor2 == cursor and ack2 == ack
    for kind in ("producer_finished", "stream_drained", "cleanup_settled"):
        cursor = setup.store.milestone(cursor, ticket, kind, reference=kind + ":actual")
    cursor = setup.store.finalize(cursor, ticket, attachment, decision=decision, decision_ref="decision1", verify_result=verify)
    assert setup.store.finalize(cursor, ticket, attachment, decision=decision, decision_ref="decision1", verify_result=verify) == cursor
    conn = setup.factory()
    assert conn.execute("SELECT state FROM b2_executions").fetchone() == ("closed",)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone() == (1,)
    payload = json.loads(conn.execute("SELECT payload FROM b2_events WHERE kind='durable_finalized'").fetchone()[0])
    assert payload["decision"]["status"] == decision.status.value and not payload["decision"]["can_complete"]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM b2_events")
    conn.close()
