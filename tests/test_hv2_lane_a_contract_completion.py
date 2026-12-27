"""Lane A contract checks using isolated SQLite and the canonical JSONL writer."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import sqlite3
from types import SimpleNamespace

import pytest

from core.models import ChatMessage
from src.agent_runtime import effects as fx, journal as journal_module
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.contracts import (
    Conflict, EvidenceError, OperationReservation, OutcomeUnknown, SavedResultUnavailable,
    SettlementV1, digest,
)
from src.agent_runtime.durability.inspection import inventory, wal_read_only_database
from src.agent_runtime.durability.sources import resolve_source
from src.agent_runtime.effect_adapters import DispatchCapture
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import dispatch_identity
from tests.test_hv2_lane_a_m0_durability import _active, m0_setup
from tests.test_hv2_lane_a_session_save import context


@pytest.mark.parametrize("mode", ["verified", "lost_link_ack", "reported", "interrupted", "external", "stale"])
def test_bound_result_requires_real_effect_evidence(m0_setup, tmp_path, mode):
    setup = m0_setup
    cursor, ticket, attachment, journal = _active(setup)
    action = journal.propose(SimpleNamespace(tool_type="write_record", content="replace"))
    dispatch_id = dispatch_identity(action.action_id)
    producer_db = tmp_path / "producer.sqlite"
    with sqlite3.connect(producer_db) as db:
        db.execute("CREATE TABLE records(owner TEXT, id TEXT, generation INTEGER, body TEXT)")
        db.execute("INSERT INTO records VALUES ('owner','r1',1,'preimage')")
    resource = fx.ResourceRef(fx.ResourceKind.OWNED, "record", ("owned", "test", "owner", "r1"), "r1", "a" * 64)
    expected = hashlib.sha256(b"committed").hexdigest()
    operation = fx.OperationRef("write_record", "", "1" * 64, ticket.authority.request_id)
    reservation = OperationReservation(journal.run_id, action.action_id, action.action_id,
                                       digest(operation.to_dict()), "2" * 64, "required_claim",
                                       (resource.location_key,))
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)
    canonical = journal.effects.claim(effect_id=action.action_id + ":effect", run_id=journal.run_id,
        action_id=action.action_id, operation=operation, impact_scope=(resource,),
        obligations=(fx.Postcondition(resource, fx.Predicate.CONTENT_SHA256, expected),), external=mode == "external")
    claim = setup.evidence.synchronize(attachment.root_effect_log_id, setup.owner).reference("claim", canonical.sequence)

    def current(reserved):
        with sqlite3.connect(producer_db) as db:
            row = db.execute("SELECT generation FROM records WHERE owner='owner' AND id='r1'").fetchone()
        return reserved is reservation and row == (1,)

    if mode == "stale":
        with sqlite3.connect(producer_db) as db:
            db.execute("UPDATE records SET generation=2")
        with pytest.raises(Conflict, match="current|Current"):
            setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=claim, revalidate=current)
        with sqlite3.connect(producer_db) as db:
            assert db.execute("SELECT body FROM records").fetchone() == ("preimage",)
        assert setup.store._permits == {}
        return

    cursor, permit = setup.store.grant_dispatch(cursor, ticket, attachment, reservation, claim=claim, revalidate=current)
    with setup.store.enter(permit):
        action.execution_id = dispatch_id
        with sqlite3.connect(producer_db) as db:
            changed = db.execute("""UPDATE records SET body='committed', generation=2
                WHERE owner='owner' AND id='r1' AND generation=1""").rowcount
            assert changed == 1
    outcome = journal.effects.outcome(effect_id=canonical.effect_id, execution=(
        fx.ExecutionOutcome.INTERRUPTED if mode == "interrupted" else fx.ExecutionOutcome.REPORTED_SUCCESS),
        impact=fx.Impact.POSSIBLE, execution_id=dispatch_id)
    if mode in ("verified", "lost_link_ack"):
        with sqlite3.connect(producer_db) as db:
            body, = db.execute("SELECT body FROM records WHERE owner='owner' AND id='r1' AND generation=2").fetchone()
        journal.effects.observe(observation_id="post-commit-readback", resource=resource,
            mechanism=fx.ObservationMechanism.OWNED_RECORD_READ, coverage=fx.Coverage.COMPLETE,
            source_action_id=action.action_id, source_execution_id=dispatch_id,
            exists=True, content_sha256=hashlib.sha256(body.encode()).hexdigest())
    receipt = SettlementV1(journal, action, DispatchCapture(claim=canonical), dispatch_id, "RECORDED",
                           entry_disposition="ENTERED_OUTCOME", outcome_sequence=outcome.sequence)
    if mode in ("reported", "interrupted", "external"):
        with pytest.raises(EvidenceError):
            setup.evidence.resolve_effect_result(receipt, setup.owner)
        ref = setup.evidence.synchronize(attachment.root_effect_log_id, setup.owner).reference("outcome", outcome.sequence)
        with pytest.raises((Conflict, EvidenceError)):
            setup.store.link_evidence(cursor, ticket, attachment, reservation, references=(ref,),
                                      result_ref="reported-success", action_dispatch_id=dispatch_id)
        next_id = journal.propose(SimpleNamespace(tool_type="read", content="")).action_id
        following = OperationReservation(journal.run_id, next_id, next_id, "1" * 64, "2" * 64, "classified_read")
        with pytest.raises(Conflict, match="unresolved"):
            setup.store.prepare_operation(cursor, ticket, attachment, following)
        cursor = setup.store.record_interruption(cursor, ticket, hazard_ref="operation_unresolved")
    else:
        result = setup.evidence.resolve_effect_result(receipt, setup.owner)
        for wrong_id in (None, dispatch_id + ":wrong"):
            with pytest.raises(Conflict, match="Exact actual dispatch"):
                setup.store.link_evidence(cursor, ticket, attachment, reservation, references=result.references,
                                          result_ref=result.result_ref, action_dispatch_id=wrong_id)
        if mode == "lost_link_ack":
            def failpoint(stage):
                if stage == "after_commit":
                    raise OSError("lost settlement acknowledgment")
            setup.store.failpoint = failpoint
            with pytest.raises(OutcomeUnknown):
                setup.store.link_evidence(cursor, ticket, attachment, reservation, references=result.references,
                                          result_ref=result.result_ref, action_dispatch_id=dispatch_id)
            with pytest.raises(OutcomeUnknown):
                with setup.store.enter(permit):
                    pytest.fail("ambiguous result replayed")
        else:
            cursor = setup.store.link_evidence(cursor, ticket, attachment, reservation, references=result.references,
                                               result_ref=result.result_ref, action_dispatch_id=dispatch_id)
            with pytest.raises(Conflict):
                with setup.store.enter(permit):
                    pytest.fail("settled operation replayed")
    with wal_read_only_database(setup.path) as db:
        report, = inventory(db, setup.authority, setup.evidence)
        assert not report.resumable
        assert inventory(db, setup.other, setup.evidence) == ()
        observed, = report.operations
        assert observed.claim.effect_id == canonical.effect_id
        if mode in ("verified", "lost_link_ack"):
            assert observed.disposition == "linked"
            assert observed.result_ref == result.result_ref and len(observed.evidence) == 2
        else:
            assert report.failure_ref == "operation_unresolved"
            assert observed.disposition == "outcome_unknown" and observed.result_ref is None


def test_deleted_chat_refuses_permit_entry_and_allows_exact_abandonment(m0_setup):
    setup = m0_setup
    cursor, ticket, attachment, journal = _active(setup)
    action = journal.propose(SimpleNamespace(tool_type="read", content=""))
    reservation = OperationReservation(journal.run_id, action.action_id, action.action_id,
                                       "1" * 64, "2" * 64, "classified_read")
    cursor = setup.store.prepare_operation(cursor, ticket, attachment, reservation)

    def current(reserved):
        with setup.factory() as db:
            return reserved is reservation and db.execute("SELECT owner FROM sessions WHERE id='s1'").fetchone() == ("owner",)

    cursor, permit = setup.store.grant_dispatch(cursor, ticket, attachment, reservation, revalidate=current)
    with setup.factory() as db:
        db.execute("DELETE FROM sessions WHERE id='s1'")
    with pytest.raises(SavedResultUnavailable):
        with setup.store.enter(permit):
            pytest.fail("producer entered after session deletion")
    cursor = setup.store.abandon_grant(cursor, ticket, attachment, reservation, permit, reason_ref="session_deleted")
    cursor = setup.store.cancel(cursor, ticket, reason_ref="session_deleted")
    cursor = setup.store.milestone(cursor, ticket, "cleanup_settled", reference="cleanup_joined")
    setup.store.record_blocked(cursor, ticket, reason_ref="saved_result_unavailable")
    with wal_read_only_database(setup.path) as db:
        report, = inventory(db, setup.authority, setup.evidence)
        assert report.failure_ref == "saved_result_unavailable"
        assert report.cancellation_ref == "session_deleted"
        assert report.progress_refs == (("cleanup_settled", "cleanup_joined"),)
        assert report.operations[0].disposition == "abandoned"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["refused", "abandoned", "lost_grant_ack", "cancelled", "append_failure", "classified_read"])
async def test_journal_distinguishes_dispatch_and_append_dispositions(tmp_path, monkeypatch, mode):
    journal = journal_module.ActionJournal(effects=EffectLog("e" * 32, directory=tmp_path))
    block = SimpleNamespace(tool_type="record", content="secret-input")
    action = journal.propose(block)
    receipts = []
    entered = []

    class Hook:
        async def reserve(self, j, a, capture):
            assert j is journal and a is journal_module.current_action_receipt() is action
            if mode == "refused":
                raise Conflict("secret-refusal")
            return capture

        async def grant(self, reservation, capture):
            assert reservation is capture
            if mode == "lost_grant_ack":
                raise OutcomeUnknown("secret-failure")
            return capture

        @contextmanager
        def enter_dispatch(self, permit):
            if mode == "abandoned":
                raise Conflict("entry refused")
            yield

        async def abandon(self, permit, *, reason_ref):
            assert mode == "abandoned" and reason_ref == "dispatch_entry_refused"

        def operation_settled(self, receipt):
            receipts.append(receipt)

    hook = Hook()
    monkeypatch.setattr(journal_module, "_current_hook", lambda j, a: hook)
    if mode == "append_failure":
        def fail_append(**fields):
            raise OSError("secret-append")
        monkeypatch.setattr(journal.effects, "outcome", fail_append)
    elif mode == "classified_read":
        from src.agent_runtime import effect_adapters
        monkeypatch.setattr(effect_adapters, "classify", lambda capture: None)

    async def producer():
        entered.append(True)
        if mode == "cancelled":
            raise asyncio.CancelledError
        return {"exit_code": 0, "output": "sensitive body"}

    coroutine = producer()

    @journal_module.record_action
    async def tool(block):
        return "done", await journal_module.dispatched(coroutine)

    with journal_module.bind_journal(journal):
        if mode in ("append_failure", "classified_read"):
            await journal_module.execute_action(tool, action, block)
        else:
            with pytest.raises((Conflict, OutcomeUnknown, asyncio.CancelledError)):
                await journal_module.execute_action(tool, action, block)
    receipt, = receipts
    assert receipt.action is action and receipt.journal is journal and receipt.result_ref is None
    assert coroutine.cr_frame is None
    assert receipt.failure_ref is None or "secret" not in receipt.failure_ref
    expected = {"refused": ("UNENTERED", "FAILED"), "abandoned": ("ABANDONED", "FAILED"),
                "lost_grant_ack": ("UNENTERED_UNKNOWN", "FAILED"), "cancelled": ("ENTERED_UNKNOWN", "RECORDED"),
                "append_failure": ("ENTERED_UNKNOWN", "UNKNOWN"), "classified_read": ("ENTERED_READ", "FAILED")}
    assert (receipt.entry_disposition, receipt.append_disposition) == expected[mode]
    assert bool(entered) == (mode in {"cancelled", "append_failure", "classified_read"})


def test_actual_persisted_body_and_reference_share_one_source(context):
    manager, database, store, cursor, ticket, authority = context
    manager.save_message_durable(store, cursor, ticket, ChatMessage("assistant", "actual answer"),
                                 result_key="body-id")
    db = database.engine.raw_connection()
    try:
        saved = resolve_source(db, authority, "body-id")
        assert (saved.role, saved.body, saved.reference.revision) == ("assistant", "actual answer", None)
        assert saved.reference.owner == "owner" and saved.reference.session_id == "s1"
        with pytest.raises(Conflict):
            resolve_source(db, RequestAuthority.empty(owner="other", session_id="s1"), "body-id",
                           expected=saved.reference)
        assert resolve_source(db, authority, "body-id", expected=saved.reference) == saved
        db.execute("UPDATE chat_messages SET content='changed' WHERE id='body-id'")
        db.commit()
        with pytest.raises(Conflict, match="reference changed"):
            resolve_source(db, authority, "body-id", expected=saved.reference)
        db.execute("""UPDATE chat_messages SET metadata='{"key":1,"key":2}' WHERE id='body-id'""")
        db.commit()
        with pytest.raises(Conflict, match="metadata"):
            resolve_source(db, authority, "body-id")
    finally:
        db.close()


def test_real_deletion_notification_observes_committed_owner_and_retention(context, monkeypatch):
    manager, database, *_ = context
    seen = []

    def published(event):
        with database.SessionLocal() as db:
            assert db.get(database.Session, event.session_id) is None
        seen.append((event.owner, event.session_id))

    manager._on_session_deleted = published
    factory = database.SessionLocal
    original = factory.class_.commit

    def denied_commit(self):
        raise OSError("interrupted delete")

    monkeypatch.setattr(factory.class_, "commit", denied_commit)
    assert not manager.delete_session("s1")
    assert seen == []
    monkeypatch.setattr(factory.class_, "commit", original)

    with factory() as db:
        db.add(database.Session(id="expired", owner="another", name="expired", endpoint_url="inert",
                                model="inert", created_at=datetime.now() - timedelta(days=2)))
        db.commit()
    assert manager.delete_session("s1")
    assert not manager.delete_session("s1")
    assert manager.cleanup_empty_sessions()["deleted_empty"] == 1
    assert seen == [("owner", "s1"), ("another", "expired")]
