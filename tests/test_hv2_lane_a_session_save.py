"""Strict save uses the real SessionManager, ORM schema and media owner."""
import json
from pathlib import Path

import pytest

from core.models import ChatMessage
from tests.helpers.database import isolated_session_database
from src.agent_evidence import CompletionDecision, CompletionStatus
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import ActionJournal
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.durability.contracts import Conflict, InspectionUnavailable, OutcomeUnknown, PreparedRequestV1, SavedResultUnavailable
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.inspection import inventory, lookup_result_ack
from src.agent_runtime.durability.sources import read_source_reference


@pytest.fixture
def context(tmp_path):
    with isolated_session_database(tmp_path) as (manager, database):
        engine = database.engine
        directory = Path(engine.url.database).resolve().parent / "effects"
        directory.mkdir()
        ownership = LocalDomainOwnership.acquire(Path(engine.url.database).resolve(), directory, enabled=True)
        with database.SessionLocal() as db:
            db.add(database.Session(id="s1", owner="owner", name="test", endpoint_url="inert", model="inert"))
            db.commit()
        def binding(conn, owner, session):
            return conn.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?", (session, owner)).fetchone() is not None
        store = ExecutionStore(engine.raw_connection, settings=StorageSettings("WAL", "FULL", 100),
                               ownership=ownership, session_binding=binding, evidence=EffectEvidence(directory), enabled=True)
        store.initialize()
        authority = RequestAuthority.empty(owner="owner", session_id="s1")
        admission = store.admit(authority, "submit", PreparedRequestV1("prepared1", "0" * 64, "main"))
        journal = ActionJournal(effects=EffectLog("a" * 32, directory=directory))
        cursor, attachment = store.attach_attempt(admission.cursor, admission.ticket, ExecutionInvocation(journal, authority))
        cursor, permit = store.grant_invocation_start(cursor, admission.ticket, attachment)
        with store.enter(permit):
            pass
        yield manager, database, store, cursor, admission.ticket, authority


def test_real_save_is_idempotent_and_publishes_after_commit(context):
    manager, database, store, cursor, ticket, _ = context
    message = ChatMessage("assistant", "answer", {"tool_events": []})
    manager.sessions["s1"] = object()
    cursor, ack = manager.save_message_durable(store, cursor, ticket, message, result_key="fixed-result")
    assert message.metadata["_db_id"] == "fixed-result" and "s1" not in manager.sessions
    cursor2, ack2 = manager.save_message_durable(store, cursor, ticket, message, result_key="fixed-result")
    assert cursor2 == cursor and ack2 == ack
    with database.SessionLocal() as db:
        rows = db.query(database.ChatMessage).all()
        assert len(rows) == 1 and rows[0].id == "fixed-result" and rows[0].content == "answer"
        assert db.get(database.Session, "s1").message_count == 1
        raw = database.engine.raw_connection()
        try:
            assert manager.verify_durable_result(raw, ack.committed_ref, "owner", "s1", ack.payload_digest)
        finally:
            raw.close()


@pytest.mark.parametrize("point", ["before_commit", "after_commit"])
def test_save_failure_or_lost_ack_never_publishes_cache_id(context, point):
    manager, database, store, cursor, ticket, _ = context
    message = ChatMessage("assistant", "answer", {"marker": "original"})
    manager.sessions["s1"] = object()
    def fail(stage):
        if stage == point:
            raise OSError("injected")
    store.failpoint = fail
    with pytest.raises((OSError, OutcomeUnknown)):
        manager.save_message_durable(store, cursor, ticket, message, result_key="fixed-result")
    assert message.metadata == {"marker": "original"} and "s1" not in manager.sessions
    with database.SessionLocal() as db:
        assert db.query(database.ChatMessage).count() == (1 if point == "after_commit" else 0)


def test_deleted_session_and_missing_upload_fail_without_save(context, monkeypatch):
    import core.session_manager as module
    manager, database, store, cursor, ticket, _ = context
    message = ChatMessage("assistant", "answer")
    monkeypatch.setattr(module, "reserve_message_upload_references", lambda *args: "missing.png")
    with pytest.raises(ValueError, match="upload"):
        manager.save_message_durable(store, cursor, ticket, message, result_key="fixed-result")
    with database.SessionLocal() as db:
        assert db.query(database.ChatMessage).count() == 0
        db.delete(db.get(database.Session, "s1"))
        db.commit()
    with pytest.raises(Conflict, match="Session"):
        manager.save_message_durable(store, cursor, ticket, message, result_key="fixed-result")
    assert message.metadata is None


def test_missing_reservation_owner_cannot_acknowledge_attachment(context):
    manager, database, store, cursor, ticket, _ = context
    message = ChatMessage("assistant", "answer", {"attachments": [{"attachment_id": "a" * 32 + ".png"}]})
    with pytest.raises(Conflict, match="upload reservation"):
        manager.save_message_durable(store, cursor, ticket, message, result_key="fixed-result")


def test_actual_deleted_chat_keeps_execution_control_and_withholds_finalization(context):
    manager, database, store, cursor, ticket, authority = context
    attachment = store._associations[ticket]
    message = ChatMessage("assistant", "answer")
    cursor, ack = manager.save_message_durable(store, cursor, ticket, message, result_key="deleted-result")
    assert manager.delete_session("s1")
    with database.SessionLocal() as db:
        assert db.get(database.Session, "s1") is None
        assert db.get(database.ChatMessage, ack.committed_ref) is None

    cursor = store.cancel(cursor, ticket, reason_ref="chat_deleted")
    for kind in ("producer_finished", "stream_drained", "cleanup_settled"):
        cursor = store.milestone(cursor, ticket, kind, reference=kind)
    with pytest.raises(SavedResultUnavailable):
        store.finalize(cursor, ticket, attachment,
                       decision=CompletionDecision(CompletionStatus.SATISFIED, True, "live result"),
                       decision_ref="completion", verify_result=manager.verify_durable_result)
    store.record_blocked(cursor, ticket, reason_ref="saved_result_unavailable")

    with store.inspect_snapshot() as conn:
        assert not manager.verify_durable_result(conn, ack.committed_ref, "owner", "s1", ack.payload_digest)
        with pytest.raises(InspectionUnavailable):
            lookup_result_ack(conn, authority, cursor.logical_execution_id, result_key=ack.result_key,
                              payload_digest=ack.payload_digest, verify_result=manager.verify_durable_result)
        view, = inventory(conn, authority, store.evidence, verify_result=manager.verify_durable_result)
        assert view.control_state == "blocked" and "saved_result_unavailable" in view.issues
        assert "durable_finalized" not in view.event_kinds and not view.resumable


def test_multimodal_save_uses_persistable_media_and_source_refs(context):
    manager, database, store, cursor, ticket, authority = context
    message = ChatMessage("assistant", [{"type": "text", "text": "answer"},
                                      {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}],
                          {"external_untrusted_context": True})
    cursor, ack = manager.save_message_durable(store, cursor, ticket, message, result_key="fixed-result")
    with database.engine.raw_connection() as connection:
        source = read_source_reference(connection, authority, "fixed-result")
        assert source.message_id == "fixed-result" and source.revision is None
        row = connection.execute("SELECT content FROM chat_messages WHERE id='fixed-result'").fetchone()
        assert "base64" not in row[0]
        connection.execute("UPDATE chat_messages SET metadata=? WHERE id='fixed-result'", (json.dumps({"external_untrusted_context": False}),))
        changed = read_source_reference(connection, authority, "fixed-result")
        assert source.content_digest != changed.content_digest
        connection.rollback()
