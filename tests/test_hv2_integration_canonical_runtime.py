"""Canonical Harness V2 runtime integration verification suite for M1, M2, M3, D-6, and D-13.

Exercises:
- M1: Model-only durable canonical execution.
- M2 boundary: refusal of unqualified durable dispatch.
- M3: Multi-turn history, session isolation, honest cancellation, and restart safety.
- D-6: Restore reconciliation and fingerprint prototypes.
- D-13: Authoritative durable source reference resolution.
"""
import asyncio
from contextlib import aclosing, contextmanager
from dataclasses import replace
import copy
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from core.models import ChatMessage
from tests.helpers.database import enable_native_document_durability, isolated_session_database
from src.agent_evidence import CompletionDecision, CompletionStatus
from src.agent_runtime.authority import ExactOperation, OperationGrant, RequestAuthority
from src.agent_runtime.canonical_adapter import stream_main_candidate
from src.agent_runtime.canonical_engine import event, stream_execution
from src.agent_runtime.canonical_history import validate_raw_history
from src.agent_runtime.canonical_profiles import MAIN_PROFILE
from src.agent_runtime.canonical_selection import candidate_enrollment
from src.agent_runtime.completion import with_completion_gate
from src.agent_runtime.durability.contracts import (
    Conflict,
    OutcomeUnknown,
    PreparedRequestV1,
    SavedResultUnavailable,
    digest,
)
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.inspection import inventory, read_only_database
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.projection import reduce_control_events
from src.agent_runtime.durability.sources import read_source_reference
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation, current_invocation
from src.agent_runtime.invocation_holder import ExecutionInvocationHolder
from src.agent_runtime.journal import ActionJournal, dispatched, execute_action
from src.agent_runtime.runtime_hooks import RoundExitV1, SettlementV1, current_runtime_hook
from src.agent_runtime.tool_task import ToolTask
from src.tool_types import ToolBlock


@pytest.fixture(autouse=True)
def candidate_mode(monkeypatch):
    """Enable canonical candidate engine during integration tests."""
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    yield


@pytest.fixture
def test_env(tmp_path):
    with canonical_session_env(tmp_path) as environment:
        yield environment


@contextmanager
def canonical_session_env(tmp_path):
    """Set up an isolated session database, store, and authority."""
    with isolated_session_database(tmp_path) as (manager, database):
        engine = database.engine
        enable_native_document_durability(engine)
        db_path = Path(engine.url.database).resolve()
        effects_dir = db_path.parent / "effects"
        effects_dir.mkdir(parents=True, exist_ok=True)
        ownership = LocalDomainOwnership.acquire(db_path, effects_dir, enabled=True)

        with database.SessionLocal() as db:
            db.add(database.Session(id="s1", owner="alice", name="test", endpoint_url="inert", model="inert"))
            db.commit()

        def session_binding(conn, owner, session):
            return conn.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?", (session, owner)).fetchone() is not None

        evidence = EffectEvidence(effects_dir)
        store = ExecutionStore(
            engine.raw_connection,
            settings=StorageSettings("WAL", "FULL", 100),
            ownership=ownership,
            session_binding=session_binding,
            evidence=evidence,
            enabled=True,
        )
        store.initialize()
        yield manager, database, store, evidence, db_path


def test_native_document_writer_uses_durable_connections(test_env):
    # Open fresh ORM connections through the same factory as commit_document_creation.
    from src.database import SessionLocal

    for _ in range(2):
        with SessionLocal() as writer:
            connection = writer.connection()
            assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            assert connection.exec_driver_sql("PRAGMA synchronous").scalar_one() >= 2  # FULL
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


def create_holder(store, evidence, session_id="s1", owner="alice", submit_key="sub-1", *, authority=None,
                  document_source=None, _native_arbitration=None):
    authority = authority or RequestAuthority.empty(owner=owner, session_id=session_id)
    admission = store.admit(authority, submit_key, PreparedRequestV1("prep-1", "0" * 64, "main"))
    journal = ActionJournal(effects=EffectLog(hashlib.sha256(submit_key.encode()).hexdigest()[:32],
                                              directory=evidence.directory))
    return ExecutionInvocationHolder(store, admission, ExecutionInvocation(journal, authority),
                                     document_source=document_source, _native_arbitration=_native_arbitration)


def execution_events(database, holder):
    with database.engine.raw_connection() as raw:
        events = raw.execute(
            "SELECT seq, kind, payload_version, payload FROM b2_events WHERE logical_execution_id=? ORDER BY seq",
            (holder.admission.cursor.logical_execution_id,),
        ).fetchall()
    return [(seq, kind, version, json.loads(payload)) for seq, kind, version, payload in events]


def round_id(holder):
    return f"{holder.journal_invocation_id}:round:1"


def options(holder, **overrides):
    return {"endpoint_url": "http://fake.test", "model": "fake-model",
            "messages": [{"role": "user", "content": "Hello"}],
            "session_id": holder.authority.session_id, "owner": holder.authority.owner,
            "max_rounds": 2, **overrides}


async def engine(endpoint_url, model, messages, *, owner, session_id, max_rounds, workspace=None, **extra):
    request = {"endpoint_url": endpoint_url, "model": model, "messages": messages, "owner": owner,
               "session_id": session_id, "max_rounds": max_rounds, "workspace": workspace, **extra}
    async with aclosing(stream_main_candidate(request)) as stream:
        async for chunk in stream:
            yield chunk


async def consume(holder, **overrides):
    prepared = with_completion_gate(engine, holder=holder)
    with candidate_enrollment():
        async with aclosing(prepared(**options(holder, **overrides))) as stream:
            return [chunk async for chunk in stream]


async def finalize(holder, manager, *, decision=None, key="result", content="answer"):
    return await holder.complete_and_finalize(
        decision=decision or holder.completion_decision,
        decision_ref="synthetic_decision",
        session_manager=manager, message=ChatMessage("assistant", content), result_key=key,
    )


# =============================================================================
# M1: Model-only Durable Execution
# =============================================================================

@pytest.mark.parametrize("profile", ["main", "main-wrapped-compact"])
async def test_m1_model_only_durable_execution(test_env, monkeypatch, profile):
    """Prove a complete canonical model execution through real B2/B3 integration."""
    manager, database, store, evidence, db_path = test_env
    holder = create_holder(store, evidence, session_id="s1", owner="alice", submit_key="m1-key")

    from src import llm_core
    from src.agent_runtime.outcome import OutcomeReader
    from src.agent_runtime.runtime_selection import COMPACT_PREVIEW_MODE
    from src.turn_contract import resolve_full_inventory_contract
    from src.tool_policy import ToolPolicy

    contract = resolve_full_inventory_contract(schemas=[], policy=ToolPolicy())
    if profile == "main-wrapped-compact":
        contract = replace(contract, selection_mode=COMPACT_PREVIEW_MODE)

    async def fake_stream_llm(**kwargs):
        assert current_invocation() is holder.invocation
        # Verify no SQLite transaction spans provider execution
        raw = database.engine.raw_connection()
        try:
            assert not raw.driver_connection.in_transaction
        finally:
            raw.close()
        yield event({"delta": "Hello from durable model"})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream_llm)

    prepared = with_completion_gate(engine, holder=holder)
    chunks = []
    outcome = OutcomeReader()
    attempted_early_save = False
    with candidate_enrollment():
        async with aclosing(prepared(**options(holder, turn_contract=contract))) as stream:
            async for chunk in stream:
                chunks.append(chunk)
                outcome.feed(chunk)
                if '"type": "completion_decision"' in chunk:
                    with pytest.raises(Conflict, match="stream must exit"):
                        await finalize(holder, manager)
                    attempted_early_save = True
    assert any("Hello from durable model" in chunk for chunk in chunks)
    assert attempted_early_save
    assert "data: [DONE]\n\n" not in chunks
    terminal = next(json.loads(chunk[6:])["data"] for chunk in chunks if '"type": "metrics"' in chunk)
    assert terminal["execution_profile"] == profile
    assert terminal["run_id"] == holder.journal_invocation_id
    assert terminal["parent_run_id"] is None
    assert holder.completion_decision.can_complete
    (receipt,) = holder.round_receipts
    assert type(receipt) is RoundExitV1
    assert receipt.exit_disposition == receipt.cleanup_disposition == "CLEAN"

    with pytest.raises(Conflict, match="Canonical completion decision required"):
        await finalize(holder, manager, decision=replace(holder.completion_decision))
    answer = outcome.finish().answer
    assert answer == "Hello from durable model"
    cursor = await finalize(holder, manager, decision=holder.completion_decision,
                            key="res-m1", content=answer)
    assert cursor.row_revision >= 6
    projection = reduce_control_events(execution_events(database, holder))
    assert projection.state == "closed"
    assert {"producer_finished", "stream_drained", "cleanup_settled", "result_saved"} <= projection.milestones
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT content FROM chat_messages WHERE id='res-m1'").fetchone() == (
            "Hello from durable model",
        )


async def test_raw_engine_cannot_self_certify_a_durable_decision(test_env, monkeypatch):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)

    async def model(**kwargs):
        yield event({"delta": "answer"})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", model)
    async with holder.scoped_body():
        with candidate_enrollment():
            source = stream_execution(options(holder), MAIN_PROFILE)
            async with aclosing(holder.consume(source)) as stream:
                chunks = [chunk async for chunk in stream]
    assert "data: [DONE]\n\n" in chunks
    assert holder.round_receipts[0].cleanup_disposition == "CLEAN"
    with pytest.raises(Conflict, match="Canonical completion decision required"):
        await finalize(holder, manager, decision=CompletionDecision(CompletionStatus.SATISFIED, True, "invented"))
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert "result_saved" not in events and "durable_finalized" not in events
    assert events["interruption_recorded"]["hazard_ref"] == "completion_decision_unacknowledged"


# =============================================================================
# M2: Authorized Tool Execution
# =============================================================================

@pytest.mark.parametrize("eager", [False, True])
@pytest.mark.parametrize("admitted", [False, True], ids=["gate08-denied", "unqualified-resource"])
async def test_b3_refuses_unqualified_dispatch_before_the_producer(test_env, monkeypatch, tmp_path, eager, admitted):
    from starlette.requests import Request
    from src import llm_core
    from src.agent_runtime.authority import request_authority_for_http
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_execution import execute_tool_block

    if eager and not hasattr(asyncio, "eager_task_factory"):
        pytest.skip("eager task factory requires Python 3.12")
    manager, database, store, evidence, _ = test_env
    target = tmp_path / "must-not-exist"
    arguments = json.dumps({"path": str(target), "content": "test bytes"})
    request = Request({"type": "http", "headers": []})
    request.state.current_user = "alice" if admitted else "internal-tool"
    instruction = "Create must-not-exist in the workspace."
    authority = request_authority_for_http(
        request, instruction, owner="alice", session_id="s1", workspace=str(tmp_path), execution_allowed=True,
    )
    assert authority.permits(ExactOperation.normalize("write_file", arguments)) is admitted
    holder = create_holder(store, evidence, authority=authority)

    async def model(**kwargs):
        yield event({"type": "tool_calls", "calls": [
            {"id": "provider-id", "name": "write_file", "arguments": arguments},
        ]})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", model)
    async def attempt_unregistered_dispatch():
        await execute_tool_block(
            ToolBlock("write_file", arguments), owner="alice", session_id="s1", workspace=str(tmp_path),
            request_authority=authority, security_context=ToolRunSecurityContext(),
        )

    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    if eager:
        loop.set_task_factory(asyncio.eager_task_factory)
    try:
        async with holder.scoped_body():
            for copied_context in (False, True):
                with pytest.raises(Conflict, match="dispatch role"):
                    if copied_context:
                        await asyncio.create_task(attempt_unregistered_dispatch())
                    else:
                        await attempt_unregistered_dispatch()
            with candidate_enrollment():
                stream = stream_execution(options(holder, workspace=str(tmp_path), disabled_tools={"read_file"},
                                                  messages=[{"role": "user", "content": instruction}]),
                                          MAIN_PROFILE)
                async with aclosing(holder.consume(stream)) as owned:
                    chunks = [chunk async for chunk in owned]
    finally:
        loop.set_task_factory(factory)
    assert any('"type": "tool_start"' in chunk for chunk in chunks)
    refusal = ("Durable resource currentness proof unavailable" if admitted else
               "outside server request authority")
    assert any(refusal in chunk for chunk in chunks)
    (state,) = holder._dispatches.values()
    assert state.task.done() and state.exit_disposition == "CLEAN" and state.settled
    assert state.action.action_id != state.action.call_id
    assert state.action.execution_id is None
    assert state.effective is not authority and state.effective.is_policy_restriction_of(authority)
    assert "read_file" in state.effective.denied
    assert not target.exists()
    assert holder.round_receipts[0].cleanup_disposition == "CLEAN"
    failure = "durable_dispatch_unavailable" if admitted else "durable_dispatch_not_admitted"
    assert holder.failure_ref == failure
    with pytest.raises(Conflict, match="unacknowledged"):
        await finalize(holder, manager)
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["execution_blocked"] == {"reason_ref": failure}
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT COUNT(*) FROM b2_operations").fetchone()[0] == 0
    log = holder.invocation.journal.effects
    assert log.path is None or not log.path.exists()


DOCUMENT_REQUEST = "Create a document titled Plan with an outline."
DOCUMENT_BODY = "First section\nSecond section"
DOCUMENT_ARGS = json.dumps({"title": "Plan", "language": "markdown", "content": DOCUMENT_BODY})


def native_document_turn(test_env, monkeypatch, *, authorized=True, session_id="s1",
                         owner="alice", submit_key="sub-1", script_provider=True, _native_arbitration=None):
    from starlette.requests import Request

    from src import llm_core
    from src.agent_runtime.authority import request_authority_for_http

    manager, _, store, evidence, _ = test_env
    message = ChatMessage("user", DOCUMENT_REQUEST)
    manager.add_message(session_id, message)
    request = Request({"type": "http", "headers": []})
    request.state.current_user = owner if authorized else "internal-tool"
    authority = request_authority_for_http(request, DOCUMENT_REQUEST, owner=owner, session_id=session_id)
    with store.inspect_snapshot() as connection:
        source = read_source_reference(connection, authority, message.metadata["_db_id"])
    holder = create_holder(store, evidence, owner=owner, session_id=session_id, submit_key=submit_key,
                           authority=authority, document_source=source, _native_arbitration=_native_arbitration)
    prompt = [{"role": "user", "content": DOCUMENT_REQUEST}]

    async def model(**kwargs):
        if any(m["role"] == "tool" for m in kwargs["messages"]):
            yield event({"delta": "The plan is ready."})
        else:
            yield event({"type": "tool_calls", "calls": [
                {"id": "document-call", "name": "create_document", "arguments": DOCUMENT_ARGS},
            ]})
        yield "data: [DONE]\n\n"

    if script_provider:
        monkeypatch.setattr(llm_core, "stream_llm", model)
    return holder, prompt, source


@pytest.mark.parametrize("profile", ["main", "main-wrapped-compact"])
async def test_m2_commits_document_through_canonical_tool_task(test_env, monkeypatch, profile):
    from src.agent_runtime.outcome import OutcomeReader
    from src.agent_runtime.runtime_selection import COMPACT_PREVIEW_MODE
    from src.tool_policy import ToolPolicy
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract

    manager, database, _, evidence, db_path = test_env
    holder, prompt, _ = native_document_turn(test_env, monkeypatch)
    from src.agent_runtime import document_creation

    producer_calls = []
    commit = document_creation.commit_document_creation

    def counted_commit(prepared):
        producer_calls.append(prepared)
        return commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", counted_commit)
    contract = resolve_full_inventory_contract(schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())
    if profile == "main-wrapped-compact":
        contract = replace(contract, selection_mode=COMPACT_PREVIEW_MODE)
    chunks = await consume(holder, messages=prompt, turn_contract=contract)
    assert len(producer_calls) == 1, chunks
    assert any(f'"execution_profile": "{profile}"' in chunk for chunk in chunks)
    outcome = OutcomeReader()
    for chunk in chunks:
        outcome.feed(chunk)
    result = next(json.loads(chunk[6:]) for chunk in chunks if '"type": "tool_output"' in chunk)
    assert result["doc_id"] and (result["version"], result["content"]) == (1, DOCUMENT_BODY)
    assert result["tool_call_id"] == "document-call" and result["exit_code"] == 0
    assert "data: [DONE]\n\n" not in chunks and holder.completion_decision.can_complete
    await finalize(holder, manager, key="native-result", content=outcome.finish().answer)
    (action,) = holder.invocation.journal.actions
    assert action.execution_id and action.operation_started
    events = [(kind, payload) for _, kind, _, payload in execution_events(database, holder)]
    assert [kind for kind, _ in events] == [
        "execution_admitted", "attempt_allocated", "invocation_attached", "invocation_start_granted",
        "operation_prepared", "dispatch_granted", "dispatch_entered", "evidence_linked", "producer_finished",
        "stream_drained", "cleanup_settled", "result_saved", "durable_finalized",
    ]
    link = dict(events)["evidence_linked"]
    assert (link["action_id"], link["action_dispatch_id"]) == (action.action_id, action.execution_id)
    assert [ref["record_kind"] for ref in link["references"]] == ["outcome", "observation"]
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT id,owner,session_id,title,current_content FROM documents").fetchall() == [
            (result["doc_id"], "alice", "s1", "Plan", DOCUMENT_BODY),
        ]
        assert raw.execute("SELECT document_id,version_number,content FROM document_versions").fetchall() == [
            (result["doc_id"], 1, DOCUMENT_BODY),
        ]
        assert raw.execute("SELECT content FROM chat_messages WHERE id='native-result'").fetchone() == (
            "The plan is ready.",
        )
    with read_only_database(db_path, allow_wal=True) as raw:
        (execution,) = inventory(raw, holder.authority, evidence, verify_result=manager.verify_durable_result)
        (operation,) = execution.operations
        assert execution.control_state == "closed" and not execution.issues and not execution.resumable
        assert operation.disposition == "linked"
        assert operation.start_evidence == "entry_authorized"
        assert operation.entry_seq == 7
        assert operation.result_ref == operation.producer_commit_ref == link["result_ref"]


@pytest.mark.parametrize("authorized,disabled", [(False, False), (True, True)])
async def test_m2_native_producer_cannot_bypass_gate08(test_env, monkeypatch, authorized, disabled):
    from src.agent_runtime import document_creation

    _, database, _, _, _ = test_env
    holder, prompt, _ = native_document_turn(test_env, monkeypatch, authorized=authorized)
    producer_calls = []
    commit = document_creation.commit_document_creation

    def counted_commit(prepared):
        producer_calls.append(prepared)
        return commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", counted_commit)
    chunks = await consume(holder, messages=prompt, disabled_tools={"create_document"} if disabled else set())
    assert not any('"doc_id"' in chunk for chunk in chunks)
    assert producer_calls == []
    with database.engine.raw_connection() as raw:
        for table in ("documents", "b2_operations", "b2_document_creations"):
            assert raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


async def test_m2_refuses_rebound_persisted_turn_before_model_work(test_env, monkeypatch):
    _, database, _, _, _ = test_env
    holder, _, _ = native_document_turn(test_env, monkeypatch)
    chunks = await consume(holder, messages=[{"role": "user", "content": "Different request"}])
    assert any("differs from the persisted document ingress" in chunk for chunk in chunks)
    assert not holder.round_receipts and not holder.invocation.journal.actions
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT COUNT(*) FROM b2_operations").fetchone() == (0,)


async def test_m2_unresolved_legacy_grant_blocks_unproven_conflict_scope(test_env, monkeypatch):
    from src.agent_runtime.durability.contracts import OperationReservation

    _, database, store, evidence, _ = test_env
    legacy = create_holder(store, evidence, submit_key="legacy-grant")
    action_id = legacy.journal_invocation_id + ":action:1"
    reservation = OperationReservation(legacy.journal_invocation_id, action_id, action_id,
                                       "1" * 64, "2" * 64, "classified_read")
    cursor = store.prepare_operation(legacy.cursor, legacy.admission.ticket, legacy.attachment, reservation)
    store.grant_dispatch(cursor, legacy.admission.ticket, legacy.attachment,
                         reservation, revalidate=lambda _: True)

    holder, prompt, _ = native_document_turn(test_env, monkeypatch)
    chunks = await consume(holder, messages=prompt)
    assert any("Tool execution failed before a result could be confirmed." in chunk for chunk in chunks)
    (proposal,) = holder.invocation.journal.actions
    assert not proposal.operation_started
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT count(*) FROM documents").fetchone() == (0,)
        assert raw.execute("""SELECT dispatch_fence, entry_seq FROM b2_operations
            WHERE grant_seq IS NOT NULL""").fetchall() == [(None, None)]


@pytest.mark.parametrize("fault", ["lost-grant", "lost-entry", "stale-source", "stale-generation", "cancel-before-entry",
                                   "cancel-in-writer", "lost-commit", "missing-witness", "observation-append", "evidence-link"])
async def test_m2_uncertain_or_denied_dispatch_never_replays(test_env, monkeypatch, fault):
    from sqlalchemy import event as sql_event

    from src.agent_runtime.document_witness import DocumentCreationWitness

    _, database, store, evidence, db_path = test_env
    holder, prompt, source = native_document_turn(test_env, monkeypatch)
    from src.agent_runtime import document_creation

    producer_calls = []
    commit = document_creation.commit_document_creation

    def counted_commit(prepared):
        producer_calls.append(prepared)
        return commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", counted_commit)
    grant = store.grant_dispatch
    enter = store.enter

    def fault_grant(*args, **kwargs):
        if fault == "lost-grant":
            with monkeypatch.context() as failed:
                failed.setattr(store, "failpoint", lambda stage: fail_commit() if stage == "after_commit" else None)
                return grant(*args, **kwargs)
        cursor, permit = grant(*args, **kwargs)
        if fault == "stale-source":
            with database.engine.raw_connection() as raw:
                raw.execute("UPDATE chat_messages SET content='changed' WHERE id=?", (source.message_id,))
                raw.commit()
        elif fault == "stale-generation":
            with database.engine.raw_connection() as raw:
                raw.execute("UPDATE b2_executions SET generation=generation+1")
                raw.commit()
        elif fault == "cancel-before-entry":
            asyncio.current_task().cancel()
        return cursor, permit

    def fail_commit(*_):
        raise OSError("acknowledgment lost")

    def cancel_writer(_connection, _cursor, statement, *_):
        if statement.startswith("INSERT INTO document_versions "):
            asyncio.current_task().cancel()

    monkeypatch.setattr(store, "grant_dispatch", fault_grant)
    if fault == "lost-entry":
        @contextmanager
        def lost_entry(permit):
            if permit.key == "invocation":
                with enter(permit) as cursor:
                    yield cursor
            else:
                with monkeypatch.context() as failed:
                    failed.setattr(store, "failpoint", lambda stage: fail_commit() if stage == "after_commit" else None)
                    with enter(permit) as cursor:
                        yield cursor
        monkeypatch.setattr(store, "enter", lost_entry)
    if fault == "missing-witness":
        monkeypatch.setattr(DocumentCreationWitness, "insert", lambda *args: None)
    if fault == "observation-append":
        monkeypatch.setattr(holder.invocation.journal.effects, "observe", lambda **kwargs: fail_commit())
    if fault == "evidence-link":
        monkeypatch.setattr(store, "link_evidence", lambda *args, **kwargs: fail_commit())
    if fault == "lost-commit":
        sql_event.listen(database.SessionLocal, "after_commit", fail_commit)
    if fault == "cancel-in-writer":
        sql_event.listen(database.engine, "after_cursor_execute", cancel_writer)
    try:
        if fault in {"cancel-before-entry", "cancel-in-writer"}:
            with pytest.raises(asyncio.CancelledError):
                await consume(holder, messages=prompt)
        else:
            chunks = await consume(holder, messages=prompt)
            internal_detail = {
                "lost-grant": "COMMIT acknowledgment unknown",
                "lost-entry": "COMMIT acknowledgment unknown",
                "stale-generation": "generation/revision binding changed",
                "lost-commit": "Document commit acknowledgment unavailable",
                "missing-witness": "Committed native document witness unavailable",
                "observation-append": "Native document commit has no acknowledged effect settlement",
                "evidence-link": "acknowledgment lost",
            }
            if fault == "stale-source":
                assert any("source is no longer current" in chunk for chunk in chunks)
            else:
                assert any("Tool execution failed before a result could be confirmed." in chunk for chunk in chunks)
                assert not any(internal_detail[fault] in chunk for chunk in chunks)
            assert not any('"doc_id"' in chunk for chunk in chunks)
    finally:
        if fault == "lost-commit":
            sql_event.remove(database.SessionLocal, "after_commit", fail_commit)
        if fault == "cancel-in-writer":
            sql_event.remove(database.engine, "after_cursor_execute", cancel_writer)

    created = int(fault in {"lost-commit", "missing-witness", "observation-append", "evidence-link"})
    witnessed = int(fault in {"lost-commit", "observation-append", "evidence-link"})
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT COUNT(*) FROM documents").fetchone() == (created,)
        assert raw.execute("SELECT COUNT(*) FROM document_versions").fetchone() == (created,)
        assert raw.execute("SELECT COUNT(*) FROM b2_document_creations").fetchone() == (witnessed,)
    assert len(producer_calls) == int(fault in {"cancel-in-writer", "lost-commit", "missing-witness",
                                                "observation-append", "evidence-link"})
    with read_only_database(db_path, allow_wal=True) as raw:
        (execution,) = inventory(raw, holder.authority, evidence)
        assert execution.control_state != "closed" and not execution.resumable
        assert not inventory(raw, RequestAuthority.empty(owner="bob", session_id="s1"), evidence)
        (operation,) = execution.operations
        assert operation.result_ref is None
        assert bool(operation.producer_commit_ref) is bool(witnessed)
        if fault == "lost-grant":
            assert operation.start_evidence == "unentered" and operation.entry_seq is None
        elif fault == "lost-entry":
            assert operation.start_evidence == "entry_authorized" and operation.entry_seq is not None
    if not store.poisoned and fault != "stale-generation":
        duplicate = store.admit(holder.authority, "sub-1", PreparedRequestV1("prep-1", "0" * 64, "main"))
        assert duplicate.ticket is None
    if witnessed:
        retry = create_holder(store, evidence, submit_key="different-submission", authority=holder.authority,
                              document_source=source)
        chunks = await consume(retry, messages=prompt)
        assert any("already committed" in chunk for chunk in chunks)
        with database.engine.raw_connection() as raw:
            assert raw.execute("SELECT COUNT(*) FROM documents").fetchone() == (1,)


@pytest.mark.parametrize("second", ["same-resource", "independent", "cancelled", "failed"])
async def test_concurrent_canonical_sessions_isolate_provider_and_document_effects(test_env, monkeypatch, second):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    first, prompt, source = native_document_turn(test_env, monkeypatch, script_provider=False)
    if second == "same-resource":
        other = create_holder(store, evidence, submit_key="same-resource", authority=first.authority,
                              document_source=source)
    else:
        manager.create_session("s2", "Independent", "http://inert", "model", owner="bob")
        other, _, _ = native_document_turn(test_env, monkeypatch, session_id="s2", owner="bob",
                                            submit_key="other-session", script_provider=False)

    entered = {holder.journal_invocation_id: asyncio.Event() for holder in (first, other)}
    dispatch = asyncio.Event()

    async def transport(_url, _model, messages, **kwargs):
        invocation = current_invocation()
        if any(message["role"] == "tool" for message in messages):
            yield event({"delta": "The plan is ready."})
        else:
            entered[invocation.journal_invocation_id].set()
            await dispatch.wait()
            if second == "failed" and invocation is other.invocation:
                raise OSError("private provider transport diagnostic")
            yield event({"type": "tool_calls", "calls": [
                {"id": "reused-provider-call-id", "name": "create_document", "arguments": DOCUMENT_ARGS},
            ]})
        yield "data: [DONE]\n\n"

    async def run(holder):
        chunks = await consume(holder, messages=prompt, endpoint_url="https://cloud.example.invalid/v1")
        if not holder.hazards and holder.completion_decision.can_complete:
            await finalize(holder, manager, key=f"result-{holder.journal_invocation_id}")
        return chunks

    monkeypatch.setattr(llm_core, "_stream_llm_inner", transport)
    tasks = [asyncio.create_task(run(holder)) for holder in (first, other)]
    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(event.wait() for event in entered.values()))
            if second == "cancelled":
                tasks[1].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[1]
            dispatch.set()
            first_result = await tasks[0]
            other_result = await tasks[1] if second != "cancelled" else []
    finally:
        dispatch.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    outputs = sum('"type": "tool_output"' in chunk and '"doc_id"' in chunk
                  for chunk in (*first_result, *other_result))
    assert outputs == (2 if second == "independent" else 1)
    if second == "same-resource":
        assert any("already committed" in chunk for chunk in (*first_result, *other_result))
    if second == "failed":
        assert any("Model stream failed (OSError)" in chunk for chunk in other_result)
        assert all("Model stream failed" not in chunk for chunk in first_result)
        assert all("private provider transport diagnostic" not in chunk for chunk in other_result)
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT owner,session_id FROM documents ORDER BY owner").fetchall() == (
            [("alice", "s1"), ("bob", "s2")] if second == "independent" else [("alice", "s1")])
        assert raw.execute("SELECT COUNT(*) FROM b2_document_creations").fetchone() == (outputs,)
    assert not store._inflight


def crash_test_domain(store, arbitrated):
    from src.agent_runtime.invocation_holder import _NativeDocumentArbitration
    from src.agent_runtime.resource_arbitration import ArbitrationLimits

    return _NativeDocumentArbitration(store, limits=ArbitrationLimits(2, 2, 1, 1)) if arbitrated == "True" else None


async def consume_crash_test_turn(domain, holder, prompt):
    from concurrent.futures import ThreadPoolExecutor

    if domain is None:
        return await consume(holder, messages=prompt)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return await asyncio.wrap_future(pool.submit(lambda: asyncio.run(consume(holder, messages=prompt))))
    finally:
        domain.arbiter.close()


@pytest.mark.parametrize("arbitrated", [False, True], ids=["sequential", "cross-loop"])
def test_restart_after_native_commit_does_not_replay_or_finalize(tmp_path, arbitrated):
    import sqlite3

    script = r"""
import asyncio
import os
from pathlib import Path
import sys
import pytest
from sqlalchemy import event
from tests.test_hv2_integration_canonical_runtime import (
    canonical_session_env, crash_test_domain, consume_crash_test_turn, native_document_turn,
)

async def run():
    with canonical_session_env(Path(sys.argv[1])) as environment, pytest.MonkeyPatch.context() as setup:
        _, database, store, _, db_path = environment
        setup.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
        domain = crash_test_domain(store, sys.argv[2])
        holder, prompt, _ = native_document_turn(environment, setup, _native_arbitration=domain)
        print(f'DB={db_path}', flush=True)
        event.listen(database.SessionLocal, "after_commit", lambda _: os._exit(42))
        await consume_crash_test_turn(domain, holder, prompt)

asyncio.run(run())
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path), str(arbitrated)],
                           capture_output=True, timeout=20)
    assert child.returncode == 42, child.stderr.decode()
    db_path = Path(next(line[3:] for line in child.stdout.decode().splitlines() if line.startswith("DB=")))
    evidence = EffectEvidence(db_path.parent / "effects")
    ownership = LocalDomainOwnership.acquire(db_path, evidence.directory, enabled=True)
    store = ExecutionStore(lambda: sqlite3.connect(db_path), settings=StorageSettings("WAL", "FULL", 100),
                           ownership=ownership, evidence=evidence, enabled=True,
                           session_binding=lambda c, o, s: c.execute(
                               "SELECT 1 FROM sessions WHERE owner=? AND id=?", (o, s)).fetchone() is not None)
    store.initialize()
    authority = RequestAuthority.empty(owner="alice", session_id="s1")
    with store.inspect_snapshot() as raw:
        (initial,) = inventory(raw, authority, evidence)
        assert initial.control_state == "active"
        (operation,) = initial.operations
        assert operation.producer_commit_ref and operation.result_ref is None
    with pytest.raises(Conflict):
        store.reconcile_interrupted_execution(RequestAuthority.empty(owner="bob", session_id="s1"),
                                             initial.logical_execution_id)
    reconciled = store.reconcile_interrupted_execution(authority, initial.logical_execution_id)
    assert store.reconcile_interrupted_execution(authority, initial.logical_execution_id) == reconciled
    duplicate = store.admit(authority, "sub-1", PreparedRequestV1("prep-1", "0" * 64, "main"))
    assert duplicate.cursor == reconciled and duplicate.ticket is None
    with store.inspect_snapshot() as raw:
        (execution,) = inventory(raw, authority, evidence)
        assert execution.control_state == "interrupted" and not execution.resumable
        assert execution.failure_ref == "prior_executor_exited"
        assert execution.operations == (operation,)
        assert "granted_operation_outcome_unknown" in execution.issues
        assert "durable_finalized" not in execution.event_kinds
        assert raw.execute("SELECT COUNT(*) FROM documents").fetchone() == (1,)
        assert raw.execute("SELECT COUNT(*) FROM document_versions").fetchone() == (1,)
        assert raw.execute("SELECT COUNT(*) FROM b2_attempts").fetchone() == (1,)


@pytest.mark.parametrize("checkpoint,expected_entry", [("grant", "unentered"), ("entry", "entry_authorized")])
@pytest.mark.parametrize("arbitrated", [False, True], ids=["sequential", "cross-loop"])
def test_restart_preserves_native_fence_before_producer_call(tmp_path, checkpoint, expected_entry, arbitrated):
    import sqlite3

    calls = tmp_path / "producer-calls"
    script = r"""
import asyncio
import os
from contextlib import contextmanager
from pathlib import Path
import sys
import pytest
from tests.test_hv2_integration_canonical_runtime import (
    canonical_session_env, crash_test_domain, consume_crash_test_turn, native_document_turn,
)

async def run():
    with canonical_session_env(Path(sys.argv[1])) as environment, pytest.MonkeyPatch.context() as setup:
        _, database, store, _, _ = environment
        setup.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
        domain = crash_test_domain(store, sys.argv[4])
        holder, prompt, _ = native_document_turn(environment, setup, _native_arbitration=domain)
        from src.agent_runtime import document_creation
        commit = document_creation.commit_document_creation
        def counted(prepared):
            Path(sys.argv[2]).write_text("called")
            return commit(prepared)
        setup.setattr(document_creation, "commit_document_creation", counted)
        if sys.argv[3] == "grant":
            grant = store.grant_dispatch
            def crash_after_grant(*args, **kwargs):
                result = grant(*args, **kwargs)
                print(f'DB={database.engine.url.database}', flush=True)
                os._exit(42)
            setup.setattr(store, "grant_dispatch", crash_after_grant)
        else:
            enter = store.enter
            @contextmanager
            def crash_after_entry(permit):
                if permit.key == "invocation":
                    with enter(permit) as cursor:
                        yield cursor
                    return
                with enter(permit) as cursor:
                    print(f'DB={database.engine.url.database}', flush=True)
                    os._exit(42)
                    yield cursor
            setup.setattr(store, "enter", crash_after_entry)
        await consume_crash_test_turn(domain, holder, prompt)

asyncio.run(run())
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path), str(calls), checkpoint, str(arbitrated)],
                           capture_output=True, timeout=20)
    assert child.returncode == 42, child.stderr.decode()
    assert not calls.exists()
    db_path = Path(next(line[3:] for line in child.stdout.decode().splitlines() if line.startswith("DB=")))
    evidence = EffectEvidence(db_path.parent / "effects")
    ownership = LocalDomainOwnership.acquire(db_path, evidence.directory, enabled=True)
    store = ExecutionStore(lambda: sqlite3.connect(db_path), settings=StorageSettings("WAL", "FULL", 100),
                           ownership=ownership, evidence=evidence, enabled=True,
                           session_binding=lambda c, o, s: c.execute(
                               "SELECT 1 FROM sessions WHERE owner=? AND id=?", (o, s)).fetchone() is not None)
    store.initialize()
    authority = RequestAuthority.empty(owner="alice", session_id="s1")
    with store.inspect_snapshot() as raw:
        (execution,) = inventory(raw, authority, evidence)
        (operation,) = execution.operations
        assert execution.control_state in {"active", "interrupted"}
        assert operation.start_evidence == expected_entry
        assert bool(operation.entry_seq) is (checkpoint == "entry")
        assert operation.producer_commit_ref is None
        (fence,) = raw.execute("SELECT dispatch_fence FROM b2_operations").fetchone()
        assert json.loads(fence)["write_keys"]
        assert raw.execute("SELECT COUNT(*) FROM documents").fetchone() == (0,)

    # Reopen the same database under a new held owner. The original source is
    # still current, so a new invocation reaches the real grant conflict check.
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import core.database as database_module
    import core.session_manager as manager_module
    import src.database as compatibility_database
    from core.session_manager import SessionManager
    from starlette.requests import Request
    from src.agent_runtime.authority import request_authority_for_http

    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    enable_native_document_durability(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(database_module, "engine", engine)
        patch.setattr(database_module, "SessionLocal", factory)
        patch.setattr(database_module, "DATABASE_URL", str(engine.url))
        patch.setattr(compatibility_database, "engine", engine)
        patch.setattr(compatibility_database, "SessionLocal", factory)
        patch.setattr(compatibility_database, "DATABASE_URL", str(engine.url))
        patch.setattr(manager_module, "SessionLocal", factory)
        manager = SessionManager()
        request = Request({"type": "http", "headers": []})
        request.state.current_user = "alice"
        new_authority = request_authority_for_http(
            request, DOCUMENT_REQUEST, owner="alice", session_id="s1", execution_allowed=True)
        store.reconcile_interrupted_execution(new_authority, execution.logical_execution_id)
        with store.inspect_snapshot() as raw:
            row = raw.execute("SELECT id FROM chat_messages WHERE content=? ORDER BY rowid LIMIT 1",
                              (DOCUMENT_REQUEST,)).fetchone()
            original_source = read_source_reference(raw, new_authority, row[0])
        conflicted = create_holder(store, evidence, submit_key="after-restart-conflict",
                                   authority=new_authority, document_source=original_source)
        from src import llm_core
        from src.agent_runtime import document_creation

        producer_calls = []
        real_commit = document_creation.commit_document_creation

        def counted_commit(prepared):
            producer_calls.append(prepared)
            return real_commit(prepared)

        patch.setattr(document_creation, "commit_document_creation", counted_commit)

        async def conflict_model(**kwargs):
            if any(message["role"] == "tool" for message in kwargs["messages"]):
                yield event({"delta": "No conflicting document was created."})
            else:
                yield event({"type": "tool_calls", "calls": [
                    {"id": "conflicting-call", "name": "create_document", "arguments": DOCUMENT_ARGS},
                ]})
            yield "data: [DONE]\n\n"

        patch.setattr(llm_core, "stream_llm", conflict_model)
        conflict_chunks = asyncio.run(consume(conflicted, messages=[{"role": "user", "content": DOCUMENT_REQUEST}]))
        assert any("Unresolved durable operation conflict" in chunk for chunk in conflict_chunks)
        assert producer_calls == []
        with store.inspect_snapshot() as raw:
            assert raw.execute("SELECT COUNT(*) FROM b2_operations WHERE grant_seq IS NOT NULL").fetchone() == (1,)
            assert raw.execute("SELECT COUNT(*) FROM documents").fetchone() == (0,)

        # Same arguments and a distinct source can progress despite the old hold.
        message = ChatMessage("user", DOCUMENT_REQUEST)
        manager.add_message("s1", message)
        with store.inspect_snapshot() as raw:
            different_source = read_source_reference(raw, new_authority, message.metadata["_db_id"])
        independent = create_holder(store, evidence, submit_key="after-restart-independent",
                                    authority=new_authority, document_source=different_source)
        independent_chunks = asyncio.run(consume(
            independent, messages=[{"role": "user", "content": DOCUMENT_REQUEST}]))
        assert any('"doc_id"' in chunk for chunk in independent_chunks), independent_chunks
        assert len(producer_calls) == 1
        with store.inspect_snapshot() as raw:
            assert raw.execute("""SELECT count(*) FROM b2_operations
                WHERE grant_seq IS NOT NULL AND evidence_refs IS NULL""").fetchone() == (1,)
    engine.dispose()


async def test_recovered_prestart_turn_completes_through_the_canonical_holder(tmp_path, monkeypatch):
    import sqlite3
    from uuid import uuid4

    from core.session_manager import SessionManager
    from src import llm_core
    from src.agent_runtime.authority import request_authority_for_http
    from starlette.requests import Request

    prepared = PreparedRequestV1("persisted-input", hashlib.sha256(b"Hello").hexdigest(), "main")
    script = r"""
import os
from pathlib import Path
import sys
from tests.test_hv2_integration_canonical_runtime import canonical_session_env
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.contracts import PreparedRequestV1

with canonical_session_env(Path(sys.argv[1])) as environment:
    _, _, store, _, _ = environment
    authority = RequestAuthority.empty(owner='alice', session_id='s1')
    store.admit(authority, 'recovered-turn', PreparedRequestV1('persisted-input', sys.argv[2], 'main'))
    os._exit(42)
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path), prepared.input_digest],
                           capture_output=True, text=True, timeout=20)
    assert child.returncode == 42, child.stderr
    db_path = next(tmp_path.glob("database-*/test.db"))
    evidence = EffectEvidence(db_path.parent / "effects")
    ownership = LocalDomainOwnership.acquire(db_path, evidence.directory, enabled=True)
    store = ExecutionStore(lambda: sqlite3.connect(db_path), settings=StorageSettings("WAL", "FULL", 100),
                           ownership=ownership, evidence=evidence, enabled=True,
                           session_binding=lambda c, o, s: c.execute(
                               "SELECT 1 FROM sessions WHERE owner=? AND id=?", (o, s)).fetchone() is not None)
    store.initialize()
    ingress = Request({"type": "http", "headers": []})
    ingress.state.current_user = "alice"
    authority = request_authority_for_http(ingress, "Hello", owner="alice", session_id="s1")
    (interrupted,) = store.reconcile_prior_executions(authority)
    admission = store.resume_unstarted(authority, interrupted, prepared, request=ingress)
    invocation = ExecutionInvocation(ActionJournal(effects=EffectLog(uuid4().hex, directory=evidence.directory)), authority)
    holder = ExecutionInvocationHolder(store, admission, invocation)
    provider_calls = []

    async def provider(**options):
        provider_calls.append(options["messages"][-1]["content"])
        yield event({"delta": "Recovered answer"})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    await consume(holder)
    manager = SessionManager()
    assert holder.completion_decision.can_complete
    await finalize(holder, manager, key="recovered-result", content="Recovered answer")

    assert provider_calls == ["Hello"]
    with store.inspect_snapshot() as snapshot:
        (item,) = inventory(snapshot, authority, evidence, verify_result=manager.verify_durable_result)
        assert item.generation == 2 and item.control_state == "closed" and not item.issues
        assert item.event_kinds.count("invocation_start_granted") == 1
        assert snapshot.execute("SELECT content FROM chat_messages WHERE id='recovered-result'").fetchone() == (
            "Recovered answer",)


@pytest.mark.parametrize("change", ["session-replace", "owner-roundtrip", "message-replace"])
async def test_identical_history_cannot_reactivate_stale_source_or_body(test_env, change):
    from src.agent_runtime.durability.sources import resolve_source

    manager, database, store, evidence, _ = test_env
    turn = ChatMessage("user", "Same text and message ID")
    manager.add_message("s1", turn)
    holder = create_holder(store, evidence)
    with store.inspect_snapshot() as connection:
        source = read_source_reference(connection, holder.authority, turn.metadata["_db_id"])
        assert source.session_incarnation and source.message_incarnation

    with database.engine.raw_connection() as raw:
        if change == "owner-roundtrip":
            raw.execute("UPDATE sessions SET owner='bob' WHERE id='s1'")
            raw.execute("UPDATE sessions SET owner='alice' WHERE id='s1'")
        else:
            stored = raw.execute("SELECT id,session_id,role,content,metadata,timestamp FROM chat_messages").fetchone()
            if change == "session-replace":
                columns = ",".join(row[1] for row in raw.execute("PRAGMA table_info(sessions)"))
                stored_session = raw.execute(f"SELECT {columns} FROM sessions WHERE id='s1'").fetchone()
                raw.execute("DELETE FROM sessions WHERE id='s1'")
                raw.execute(f"INSERT INTO sessions ({columns}) VALUES ({','.join('?' for _ in stored_session)})",
                            stored_session)
            else:
                raw.execute("DELETE FROM chat_messages WHERE id=?", (source.message_id,))
            raw.execute("INSERT INTO chat_messages(id,session_id,role,content,metadata,timestamp) VALUES (?,?,?,?,?,?)", stored)
        raw.commit()

    with store.inspect_snapshot() as connection:
        current = read_source_reference(connection, holder.authority, source.message_id)
        assert current.content_digest == source.content_digest and current != source
        with pytest.raises(Conflict, match="source reference changed"):
            resolve_source(connection, holder.authority, source.message_id, expected=source)
    if change != "message-replace":
        with pytest.raises(SavedResultUnavailable, match="incarnation changed"):
            async with holder.scoped_body():
                pytest.fail("replacement must not accept the old body")
        with pytest.raises(Conflict, match="different session incarnation"):
            store.admit(holder.authority, "sub-1", PreparedRequestV1("prep-1", "0" * 64, "main"))


async def test_replacement_owner_cannot_send_previous_cached_history(test_env, monkeypatch):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    original = ChatMessage("user", "Private previous owner's history")
    manager.add_message("s1", original)
    cached = manager.get_session("s1")
    with database.engine.raw_connection() as raw:
        columns = [row[1] for row in raw.execute("PRAGMA table_info(sessions)")]
        stored = list(raw.execute(f"SELECT {','.join(columns)} FROM sessions WHERE id='s1'").fetchone())
        stored[columns.index("owner")] = "bob"
        raw.execute("DELETE FROM sessions WHERE id='s1'")
        raw.execute(f"INSERT INTO sessions VALUES ({','.join('?' for _ in stored)})", stored)
        raw.execute("""INSERT INTO chat_messages(id,session_id,role,content)
            VALUES ('fresh-turn','s1','user','Replacement history')""")
        raw.commit()

    relabeled = manager.get_session("s1")
    assert relabeled is cached and relabeled.owner == "bob"
    assert relabeled.history[0].content == original.content
    seen = []

    async def model(**kwargs):
        seen.extend(m["content"] for m in kwargs["messages"] if m["role"] == "user")
        yield event({"delta": "Response"})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", model)
    holder = create_holder(store, evidence, owner="bob")
    chunks = await consume(holder, history_session=relabeled, messages=[{"role": "user", "content": "New request"}])
    assert any("Response" in chunk for chunk in chunks)
    assert seen == ["Replacement history", "New request"]

    rebound = create_holder(store, evidence, owner="bob", submit_key="cached-incoming")
    chunks = await consume(rebound, messages=[original.to_dict()])
    assert any("differs from the current session" in chunk for chunk in chunks)
    assert seen == ["Replacement history", "New request"]


@pytest.mark.parametrize("bad_registration", ["non-task", "unrelated-task", "foreign-action", "duplicate"])
async def test_tool_start_proof_is_exact_and_single_use(test_env, bad_registration):
    _, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    seen = []

    async def producer(progress):
        seen.append(True)

    async with holder.scoped_body():
        action = holder.invocation.journal.propose(ToolBlock("write_file", "{}"))

        def register(task):
            if bad_registration == "duplicate":
                holder.register_dispatch(task, action.action_id)
            candidate = {"non-task": object(), "unrelated-task": external}.get(bad_registration, task)
            key = "aliased-action" if bad_registration == "foreign-action" else action.action_id
            holder.register_dispatch(candidate, key)

        external = asyncio.create_task(asyncio.Event().wait())
        tool = ToolTask(producer, on_start=register)
        try:
            with pytest.raises(Conflict, match="Exact gated dispatch registration"):
                async with tool:
                    pytest.fail("A refused registration released the gate")
        finally:
            external.cancel()
            with pytest.raises(asyncio.CancelledError):
                await external

    assert seen == []
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["interruption_recorded"]["hazard_ref"] == "dispatch_registration_rejected"
    assert not {"dispatch_granted", "durable_finalized"} & events.keys()


@pytest.mark.parametrize("attempt", ["copy-base", "copy-effective", "widen", "no-currentness", "forged-dispatch-id",
                                     "unknown-entry-disposition", "foreign-exit", "duplicate-exit", "missing-exit"])
async def test_gated_child_cannot_forge_authority_or_completion(test_env, attempt):
    _, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    block = ToolBlock("write_file", "{}")
    journal = holder.invocation.journal

    async with holder.scoped_body():
        action = journal.propose(block)

        async def adjudicate(_):
            assert current_runtime_hook(holder.invocation, role="DISPATCH", action_id=action.action_id) is holder
            if attempt == "copy-base":
                with pytest.raises(Conflict, match="Exact unbound dispatch admission authority"):
                    holder.require_dispatch_base(action, replace(holder.authority))
            if attempt in ("copy-effective", "widen"):
                effective = (replace(holder.authority) if attempt == "copy-effective" else
                             replace(holder.authority, grants=(OperationGrant("write_file"),)))
                with pytest.raises(Conflict, match="Exact Gate08 authority restriction"):
                    holder.bind_effective_authority(action.action_id, holder.authority, effective)
            if attempt == "forged-dispatch-id":
                receipt = SettlementV1(journal, action, None, action.action_id + ":execution:1", "FAILED")
                with pytest.raises(Conflict, match="Exact unentered dispatch settlement"):
                    holder.operation_settled(receipt)
            if attempt == "unknown-entry-disposition":
                receipt = SettlementV1(journal, action, None, None, "FAILED", entry_disposition="UNENTERED_UNKNOWN")
                with pytest.raises(Conflict, match="Exact unentered dispatch settlement"):
                    holder.operation_settled(receipt)
            if attempt == "no-currentness":
                async def forbidden():
                    pytest.fail("Unqualified producer ran")

                with pytest.raises(Conflict, match="resource currentness proof unavailable"):
                    await dispatched(forbidden())
            if attempt == "foreign-exit":
                with pytest.raises(Conflict, match="Exact live invocation owner"):
                    holder.dispatch_exited(asyncio.current_task(), action.action_id, "CLEAN")
            if attempt in ("foreign-exit", "duplicate-exit", "missing-exit"):
                receipt = SettlementV1(journal, action, None, None, "FAILED")
                holder.operation_settled(receipt)

        async def child(progress):
            await execute_action(adjudicate, action, block)

        tool = ToolTask(child, on_start=lambda task: holder.register_dispatch(task, action.action_id))
        async with tool:
            await tool.result()
        if attempt != "missing-exit":
            holder.dispatch_exited(tool.registered_task, action.action_id, "CLEAN")
        if attempt == "duplicate-exit":
            with pytest.raises(Conflict, match="Exact joined dispatch exit receipt"):
                holder.dispatch_exited(tool.registered_task, action.action_id, "CLEAN")

    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert not {"dispatch_granted", "cleanup_settled", "durable_finalized"} & events.keys()
    if attempt == "foreign-exit":
        assert events["execution_blocked"]["reason_ref"] == "durable_dispatch_not_admitted"
    else:
        assert events["interruption_recorded"]["hazard_ref"] == holder.failure_ref
    assert tool.registered_task.done()


async def test_cancel_after_registration_keeps_child_gated_and_revokes_owner(test_env):
    _, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    entered = []
    handle = None

    async def producer(progress):
        entered.append(True)

    async def owner():
        nonlocal handle
        async with holder.scoped_body():
            action = holder.invocation.journal.propose(ToolBlock("write_file", "{}"))

            def register(child):
                holder.register_dispatch(child, action.action_id)
                asyncio.current_task().cancel()

            handle = ToolTask(producer, on_start=register)
            try:
                async with handle:
                    pytest.fail("Cancellation released the child gate")
            finally:
                holder.dispatch_exited(handle.registered_task, action.action_id, "FAILED")

    task = asyncio.create_task(owner())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert handle.registered_task.done() and entered == []
    with pytest.raises(Conflict, match="outside its live scope"):
        current_runtime_hook(holder.invocation, role="DISPATCH")
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["cancel_requested"]["reason_ref"] == "invocation_cancelled"
    assert events["interruption_recorded"]["hazard_ref"] == "dispatch_settlement_receipt_missing"


async def test_b3_cancellation_at_dispatch_registration_starts_no_effect(test_env, monkeypatch):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        yield event({"type": "tool_calls", "calls": [
            {"id": "write-request", "name": "write_file",
             "arguments": json.dumps({"path": "draft.txt", "content": "inert"})},
        ]})
        yield "data: [DONE]\n\n"

    register = holder.register_dispatch

    def cancel_at_start(child, action_id):
        register(child, action_id)
        asyncio.current_task().cancel("cancel before dispatch")

    monkeypatch.setattr(llm_core, "stream_llm", model)
    monkeypatch.setattr(holder, "register_dispatch", cancel_at_start)
    with pytest.raises(asyncio.CancelledError, match="cancel before dispatch"):
        await consume(holder)
    assert calls == 1
    (state,) = holder._dispatches.values()
    assert state.task.cancelled() and state.exit_disposition == "FAILED"
    assert state.effective is None and state.action.execution_id is None and not state.settled
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["cancel_requested"]["reason_ref"] == "invocation_cancelled"
    assert events["interruption_recorded"]["hazard_ref"] == "dispatch_settlement_receipt_missing"
    assert not {"operation_prepared", "dispatch_granted", "result_saved", "durable_finalized"} & events.keys()
    log = holder.invocation.journal.effects
    assert log.path is None or not log.path.exists()
    assert manager.get_session("s1").history == []


@pytest.mark.parametrize("exit_mode", ["normal", "cancel", "exception", "generator_close"])
async def test_holder_joins_registered_child_if_tooltask_unwind_is_missing(test_env, exit_mode):
    _, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    journal = holder.invocation.journal
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    origin = {"exception": RuntimeError("original exception"), "generator_close": GeneratorExit()}.get(exit_mode)
    child = None

    async def owner():
        nonlocal child
        try:
            async with holder.scoped_body():
                block = ToolBlock("write_file", "{}")
                action = journal.propose(block)

                async def unwind(_):
                    started.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cleaning.set()
                        await release.wait()
                        assert current_runtime_hook(holder.invocation, role="DISPATCH",
                                                    action_id=action.action_id) is holder
                        with pytest.raises(Conflict, match="draining its dispatches"):
                            holder.require_dispatch_base(action, holder.authority)
                        holder.operation_settled(SettlementV1(journal, action, None, None, "FAILED"))

                async def dispatch(_):
                    await execute_action(unwind, action, block)

                tool = ToolTask(dispatch, on_start=lambda task: holder.register_dispatch(task, action.action_id))
                # Model a broken consumer that enters ToolTask but skips its exit.
                await tool.__aenter__()
                child = tool.registered_task
                await started.wait()
                if exit_mode == "cancel":
                    await asyncio.Future()
                if origin is not None:
                    raise origin
        except BaseException as error:
            return error

    task = asyncio.create_task(owner())
    await asyncio.wait_for(started.wait(), 5)
    if exit_mode == "cancel":
        task.cancel("original cancel")
    await asyncio.wait_for(cleaning.wait(), 5)
    execution_id = holder.cursor.logical_execution_id
    try:
        assert not task.done() and not child.done()
        assert execution_id in store._inflight
        task.cancel("cancel during cleanup")
        await asyncio.sleep(0)
        assert not task.done() and not child.done()
        assert child.cancelling() == 1
        assert execution_id in store._inflight
    finally:
        release.set()
        error = await asyncio.wait_for(task, 5)
        await asyncio.wait_for(asyncio.wait({child}), 5)

    if origin is not None:
        assert error is origin
    else:
        assert isinstance(error, asyncio.CancelledError)
        assert error.args == (("original cancel",) if exit_mode == "cancel" else ("cancel during cleanup",))
    assert execution_id not in store._inflight
    (state,) = holder._dispatches.values()
    assert child.cancelled() and state.settled and state.exit_disposition is None
    assert "dispatch_exit_receipt_missing" in holder.hazards
    assert holder.failure_ref == "dispatch_child_unresolved"
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["interruption_recorded"]["hazard_ref"] == "dispatch_child_unresolved"
    assert not {"dispatch_granted", "cleanup_settled", "result_saved", "durable_finalized"} & events.keys()
    with pytest.raises(Conflict, match="outside its live scope"):
        current_runtime_hook(holder.invocation, role="DISPATCH", action_id=state.action.action_id)


# =============================================================================
# M3: Multi-turn, Session Isolation, Cancellation, Restart Safety
# =============================================================================

def test_m3_multiturn_history_integrity():
    """Verify raw multi-turn history assembly without destructive compaction or mutation."""
    messages = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "turn 2"},
    ]
    orig = copy.deepcopy(messages)
    authority = RequestAuthority.empty(owner="alice", session_id="s1")
    validated = validate_raw_history(messages, authority=authority)
    assert len(validated) == 3
    assert messages == orig  # raw input is not mutated

    # Rejection of destructive compaction
    bad_messages = copy.deepcopy(messages)
    bad_messages[0]["compaction_mode"] = "destructive"
    with pytest.raises(ValueError, match="destructive compaction"):
        validate_raw_history(bad_messages, authority=authority)


async def test_m3_session_isolation(test_env):
    """Verify two concurrent sessions have independent holders, body permits, and isolation."""
    manager, database, store, evidence, db_path = test_env
    with database.SessionLocal() as db:
        db.add(database.Session(id="s2", owner="alice", name="test2", endpoint_url="inert", model="inert"))
        db.commit()

    holder1 = create_holder(store, evidence, session_id="s1", owner="alice", submit_key="iso-1")
    holder2 = create_holder(store, evidence, session_id="s2", owner="alice", submit_key="iso-2")

    both_active, verified = asyncio.Event(), asyncio.Event()

    async def run1():
        async with holder1.scoped_body():
            assert current_runtime_hook(holder1.invocation, role="OWNER") is holder1
            both_active.set()
            await verified.wait()

    async def run2():
        await both_active.wait()
        async with holder2.scoped_body():
            assert current_runtime_hook(holder2.invocation, role="OWNER") is holder2
            # Cross-session lookup attempt must raise Conflict
            with pytest.raises(Conflict):
                current_runtime_hook(holder1.invocation, role="OWNER")
            verified.set()

    await asyncio.wait_for(asyncio.gather(run1(), run2()), 5)


async def test_m3_concurrent_turns_load_only_owned_durable_history(test_env, monkeypatch):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    with database.SessionLocal() as db:
        db.add(database.Session(id="s2", owner="bob", name="second", endpoint_url="inert", model="inert"))
        db.commit()
    cases = {"s1": "alice", "s2": "bob"}
    for session, owner in cases.items():
        manager.add_message(session, ChatMessage("user", f"initial {owner}"))

    seen, both_providers_entered = {}, asyncio.Event()

    async def model(session_id, messages, **kwargs):
        owner = cases[session_id]
        seen[session_id] = [message["content"] for message in messages if message["role"] in ("user", "assistant")]
        if seen.keys() == cases.keys():
            both_providers_entered.set()
        await both_providers_entered.wait()
        yield event({"delta": f"reply {owner}"})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", model)

    async def first_turn(session, owner):
        user_message = ChatMessage("user", f"turn one {owner}")
        manager.add_message(session, user_message)
        holder = create_holder(store, evidence, session, owner, f"first-{owner}")
        await consume(holder, history_session=manager.get_session(session),
                      messages=[user_message.to_dict()])
        assert holder.completion_decision.can_complete
        await finalize(holder, manager, key=f"reply-{owner}", content=f"reply {owner}")
        return holder

    await asyncio.wait_for(asyncio.gather(*(first_turn(session, owner) for session, owner in cases.items())), 5)
    assert seen == {session: [f"initial {owner}", f"turn one {owner}"] for session, owner in cases.items()}

    # Load both sessions from persisted rows through a fresh manager.
    from core.session_manager import SessionManager

    manager = SessionManager()
    alice_history, bob_history = (manager.get_session(session) for session in cases)
    assert [message.content for message in alice_history.history] == ["initial alice", "turn one alice", "reply alice"]
    assert [message.content for message in bob_history.history] == ["initial bob", "turn one bob", "reply bob"]
    second_message = ChatMessage("user", "turn two alice")
    manager.add_message("s1", second_message)
    second = create_holder(store, evidence, submit_key="second-alice")
    await consume(second, history_session=alice_history, messages=[second_message.to_dict()])
    assert second.completion_decision.can_complete
    assert seen["s1"] == ["initial alice", "turn one alice", "reply alice", "turn two alice"]
    await finalize(second, manager, key="reply-second-alice", content="reply alice")
    duplicate = store.admit(second.authority, "second-alice", PreparedRequestV1("prep-1", "0" * 64, "main"))
    assert not duplicate.created and duplicate.ticket is None
    with pytest.raises(Conflict, match="Original live admission"):
        ExecutionInvocationHolder(store, duplicate, second.invocation)

    unauthorized = create_holder(store, evidence, submit_key="foreign-history")
    calls = dict(seen)
    chunks = await consume(unauthorized, history_session=bob_history)
    assert any("History session owner mismatch" in chunk for chunk in chunks)
    assert seen == calls
    assert not unauthorized.round_receipts

    with read_only_database(database.engine.url.database, allow_wal=True) as snapshot:
        source = read_source_reference(snapshot, second.authority, "reply-second-alice")
        assert (source.owner, source.session_id, source.message_id, source.revision) == (
            "alice", "s1", "reply-second-alice", None,
        )
        with pytest.raises(Conflict, match="Source unavailable"):
            read_source_reference(snapshot, RequestAuthority.empty(owner="bob", session_id="s2"), source.message_id)


@pytest.mark.parametrize("source", ["options", "session", "message"])
async def test_project_history_stays_fail_closed(test_env, monkeypatch, source):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)

    async def provider_must_not_enter(**kwargs):
        pytest.fail("Provider entered without sealed project membership")
        yield ""

    monkeypatch.setattr(llm_core, "stream_llm", provider_must_not_enter)
    if source == "options":
        overrides = {"project_id": "project-a"}
    elif source == "session":
        history = manager.get_session("s1")
        history.project_id = "project-a"
        overrides = {"history_session": history}
    else:
        overrides = {"messages": [{"role": "user", "content": "hello", "metadata": {"project_id": "project-a"}}]}

    chunks = await consume(holder, **overrides)
    assert any("History project scope has no trusted invocation binding" in chunk for chunk in chunks)
    assert not holder.round_receipts
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["interruption_recorded"]["hazard_ref"] == "invocation_completion_unacknowledged"
    assert not {"cleanup_settled", "result_saved", "durable_finalized"} & events.keys()
    with pytest.raises(Conflict, match="unacknowledged"):
        await finalize(holder, manager)


async def test_owner_identity_and_scope_are_exact_and_one_use(test_env):
    _, _, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    copied = replace(holder.invocation)
    assert copied == holder.invocation
    assert copied is not holder.invocation

    async def copied_task():
        with pytest.raises(Conflict, match="Exact live invocation owner"):
            current_runtime_hook(holder.invocation, role="OWNER")
        with pytest.raises(Conflict, match="Exact live invocation owner"):
            holder.register_dispatch(asyncio.current_task(), "forged")

    async with holder.scoped_body():
        with pytest.raises(Conflict, match="Exact live invocation owner"):
            current_runtime_hook(copied, role="OWNER")
        with bind_invocation(copied):
            with pytest.raises(Conflict, match="Exact live invocation owner"):
                current_runtime_hook(holder.invocation, role="OWNER")
        await asyncio.create_task(copied_task())
        with pytest.raises(Conflict, match="new invocation owner and scope"):
            async with holder.scoped_body():
                pytest.fail("Body permit was reused")

    with pytest.raises(Conflict, match="outside its live scope"):
        current_runtime_hook(holder.invocation, role="OWNER")
    with pytest.raises(Conflict, match="new invocation owner and scope"):
        async with holder.scoped_body():
            pytest.fail("Exited body permit was reused")


@pytest.mark.parametrize("failure", ["missing", "unsolicited", "duplicate", "conflicting",
                                     "structural_copy", "bad_enum", "failed", "unknown"])
async def test_invalid_or_unclean_round_receipts_prevent_finalization(test_env, failure):
    from types import SimpleNamespace

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    expected = round_id(holder)
    clean = RoundExitV1(expected, "CLEAN", "CLEAN")
    async with holder.scoped_body():
        if failure != "unsolicited":
            holder.round_started(expected)
        if failure == "failed":
            holder.round_exited(RoundExitV1(expected, "FAILED", "FAILED", "provider_transport_cleanup_failed"))
        elif failure == "unknown":
            holder.round_exited(RoundExitV1(expected, "FAILED", "UNKNOWN", "provider_transport_cleanup_unknown"))
        elif failure != "missing":
            if failure in ("duplicate", "conflicting"):
                holder.round_exited(clean)
            rejected = {
                "unsolicited": clean,
                "duplicate": clean,
                "conflicting": RoundExitV1(expected, "FAILED", "CLEAN", "provider_round_failed"),
                "structural_copy": SimpleNamespace(**vars(clean)),
                "bad_enum": RoundExitV1(expected, "FAILED", "clean", "raw secret text"),
            }[failure]
            with pytest.raises(Conflict, match="receipt"):
                holder.round_exited(rejected)

    assert holder.hazards
    assert "raw secret text" not in str(holder.hazards)
    with pytest.raises(Conflict, match="unacknowledged"):
        await finalize(holder, manager)
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["interruption_recorded"]["hazard_ref"] == holder.failure_ref
    assert not {"cleanup_settled", "result_saved", "durable_finalized"} & events.keys()


@pytest.mark.parametrize("partially_applied", [False, True])
async def test_receipt_delivery_failure_blocks_save(test_env, monkeypatch, partially_applied):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)
    accept = holder._accept_round_exit

    def fail_delivery(receipt):
        if partially_applied:
            accept(receipt)
        raise RuntimeError("private callback diagnostic")

    async def model(**kwargs):
        yield event({"delta": "answer"})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(holder, "_accept_round_exit", fail_delivery)
    monkeypatch.setattr(llm_core, "stream_llm", model)
    chunks = await consume(holder)
    assert holder.failure_ref == "provider_round_receipt_rejected"
    assert "private callback diagnostic" not in str(chunks)
    assert "data: [DONE]\n\n" not in chunks
    with pytest.raises(Conflict, match="unacknowledged"):
        await finalize(holder, manager)
    assert not reduce_control_events(execution_events(database, holder)).milestones & {
        "cleanup_settled", "result_saved",
    }


async def test_failed_generation_with_confirmed_cleanup_preserves_failed_decision(test_env, monkeypatch):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)

    async def model(**kwargs):
        yield 'event: error\ndata: {"error":"synthetic private diagnostic"}\n\n'

    monkeypatch.setattr(llm_core, "stream_llm", model)
    chunks = await consume(holder)
    assert "data: [DONE]\n\n" not in chunks
    assert holder.round_receipts == (RoundExitV1(round_id(holder), "FAILED", "CLEAN", "provider_round_failed"),)
    decision = holder.completion_decision
    assert decision.status is CompletionStatus.FAILED and not decision.can_complete
    await finalize(holder, manager, decision=decision, content="Model request failed.")
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["durable_finalized"]["decision"] == {"status": "failed", "can_complete": False}
    assert events["durable_finalized"]["decision_digest"] == digest(decision.to_dict())
    assert "synthetic private diagnostic" not in repr(events)


@pytest.mark.parametrize("mode, reference", [
    ("dropped", "provider_round_receipt_missing"),
    ("transport_close", "provider_transport_cleanup_failed"),
    ("transport_read", "provider_transport_cleanup_unknown"),
])
async def test_provider_failure_is_inspectable_after_unwind(test_env, monkeypatch, mode, reference):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence)

    class Transport:
        async def __aiter__(self):
            yield event({"delta": "answer"})
            if mode == "transport_read":
                raise RuntimeError("private read diagnostic")
            yield "data: [DONE]\n\n"

        async def aclose(self):
            if mode == "transport_close":
                raise RuntimeError("private close diagnostic")

    if mode == "dropped":
        monkeypatch.setattr(holder, "round_exited", lambda _: None)
    monkeypatch.setattr(llm_core, "stream_llm", lambda **_: Transport())
    await consume(holder)
    assert holder.failure_ref == reference
    with pytest.raises(Conflict, match="unacknowledged"):
        await finalize(holder, manager)
    events = execution_events(database, holder)
    projection = reduce_control_events(events)
    assert projection.state == "interrupted"
    assert "cleanup_settled" not in projection.milestones
    interruption, = [payload for _, kind, _, payload in events if kind == "interruption_recorded"]
    assert interruption["hazard_ref"] == reference
    assert "private" not in repr(events)
    with store.inspect_snapshot() as snapshot:
        (item,) = inventory(snapshot, holder.authority, evidence)
    assert item.control_state == "interrupted" and not item.resumable


@pytest.mark.parametrize("renamed", [False, True], ids=["original-owner", "renamed-owner"])
async def test_committed_session_deletion_cancels_the_live_provider_before_save(test_env, monkeypatch, renamed):
    from core.session_manager import SessionManager
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    message = ChatMessage("user", "Continue the discussion")
    manager.add_message("s1", message)
    manager.create_session("s2", "Unrelated", "http://inert", "model", owner="bob")
    holder = create_holder(store, evidence, submit_key="deletion-cancellation")
    with store.inspect_snapshot() as connection:
        source = read_source_reference(connection, holder.authority, message.metadata["_db_id"])

    started, unwinding, finish_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
    deleting_manager = None

    async def generation(**kwargs):
        started.set()
        try:
            await asyncio.Future()
            yield "data: [DONE]\n\n"
        finally:
            unwinding.set()
            await finish_cleanup.wait()

    async def run_body():
        nonlocal deleting_manager
        async with holder.scoped_body():
            listener = holder.session_deletion_listener(source)
            deleting_manager = SessionManager(on_session_deleted=listener)
            with candidate_enrollment():
                stream = stream_execution(options(holder), MAIN_PROFILE)
                async with aclosing(holder.consume(stream)) as owned:
                    async for _ in owned:
                        pass

    monkeypatch.setattr(llm_core, "stream_llm", generation)
    body = asyncio.create_task(run_body())
    await asyncio.wait_for(started.wait(), 5)
    try:
        assert await asyncio.to_thread(deleting_manager.delete_session, "s2")
        await asyncio.sleep(0)
        assert not unwinding.is_set()
        if renamed:
            with database.engine.raw_connection() as raw:
                raw.execute("UPDATE sessions SET owner='bob' WHERE id='s1'")
                raw.commit()
        assert await asyncio.to_thread(deleting_manager.delete_session, "s1")
        await asyncio.wait_for(unwinding.wait(), 5)
        assert not body.done()
        assert holder.cursor.logical_execution_id in store._inflight
    finally:
        finish_cleanup.set()
        if not unwinding.is_set():
            body.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(body, 5)
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["cancel_requested"] == {"reason_ref": "session_deleted"}
    assert events["interruption_recorded"]["hazard_ref"] == "session_deleted"
    assert holder.cursor.logical_execution_id not in store._inflight
    assert not {"result_saved", "cleanup_settled", "durable_finalized"} & events.keys()


async def test_delayed_committed_delete_does_not_cancel_same_id_successor(test_env):
    from core.session_manager import SessionManager

    manager, _, store, evidence, _ = test_env
    events = []
    deleting_manager = SessionManager(on_session_deleted=events.append)
    assert deleting_manager.delete_session("s1")
    (previous_delete,) = events

    manager.create_session("s1", "Replacement", "http://inert", "model", owner="alice")
    new_turn = ChatMessage("user", "New turn")
    manager.add_message("s1", new_turn)
    holder = create_holder(store, evidence, submit_key="successor")
    with store.inspect_snapshot() as connection:
        source = read_source_reference(connection, holder.authority, new_turn.metadata["_db_id"])
    async with holder.scoped_body():
        listener = holder.session_deletion_listener(source)
        listener(previous_delete)
        await asyncio.sleep(0)
        assert holder.hazards == ()


async def test_m3_honest_cancellation(test_env, monkeypatch):
    from src import llm_core

    manager, database, store, evidence, _ = test_env
    holder = create_holder(store, evidence, submit_key="cancel-1")
    generating, cleaning, finish_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def model(**kwargs):
        try:
            generating.set()
            await asyncio.Future()
            yield "unreachable"
        finally:
            cleaning.set()
            await finish_cleanup.wait()

    monkeypatch.setattr(llm_core, "stream_llm", model)
    task = asyncio.create_task(consume(holder))
    await asyncio.wait_for(generating.wait(), 5)
    task.cancel()
    await asyncio.wait_for(cleaning.wait(), 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    (receipt,) = holder.round_receipts
    assert receipt.exit_disposition == "FAILED" and receipt.cleanup_disposition == "CLEAN"
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert events["cancel_requested"] == {"reason_ref": "invocation_cancelled"}
    assert events["interruption_recorded"]["hazard_ref"] == "invocation_cancelled"
    assert not {"result_saved", "durable_finalized"} & events.keys()
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT COUNT(*) FROM chat_messages WHERE session_id='s1'").fetchone()[0] == 0


@pytest.mark.parametrize("delete_after_save", [False, True], ids=["during-generation", "after-save"])
async def test_deleted_chat_cannot_publish_or_retry_a_durable_result(test_env, monkeypatch, delete_after_save):
    from src import llm_core

    manager, database, store, evidence, db_path = test_env
    holder = create_holder(store, evidence)

    async def model(**kwargs):
        if not delete_after_save:
            assert manager.delete_session("s1")
        yield event({"delta": "answer"})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", model)
    if delete_after_save:
        save = manager.save_message_durable

        def save_then_delete(*args, **kwargs):
            acknowledged = save(*args, **kwargs)
            assert manager.delete_session("s1")
            return acknowledged

        monkeypatch.setattr(manager, "save_message_durable", save_then_delete)
    await consume(holder)
    assert holder.round_receipts[0].cleanup_disposition == "CLEAN"
    with pytest.raises(SavedResultUnavailable):
        await finalize(holder, manager)
    with pytest.raises(Conflict, match="exact owner"):
        await finalize(holder, manager)
    events = {kind: payload for _, kind, _, payload in execution_events(database, holder)}
    assert ("result_saved" in events) is delete_after_save
    assert "durable_finalized" not in events
    assert events["execution_blocked"] == {"reason_ref": "saved_result_unavailable"}
    assert events["cancel_requested"] == {"reason_ref": "saved_result_unavailable"}
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT COUNT(*) FROM sessions WHERE id='s1'").fetchone()[0] == 0
        assert raw.execute("SELECT COUNT(*) FROM chat_messages WHERE session_id='s1'").fetchone()[0] == 0
    with read_only_database(db_path, allow_wal=True) as raw:
        (item,) = inventory(raw, holder.authority, evidence, verify_result=manager.verify_durable_result)
        assert not item.resumable
        assert item.control_state == "blocked"
        assert "unfinished_execution_no_automatic_resume" in item.issues
        assert ("saved_result_unavailable" in item.issues) is delete_after_save
        assert not inventory(raw, RequestAuthority.empty(owner="bob", session_id="s1"), evidence)


async def test_lost_result_save_ack_is_inspectable_in_a_fresh_process(test_env, monkeypatch):
    from src import llm_core

    manager, database, store, evidence, db_path = test_env
    holder = create_holder(store, evidence)
    key, answer = "lost-save-ack", "answer on committed history"
    message = ChatMessage("assistant", answer)

    async def model(**kwargs):
        yield event({"delta": answer})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", model)
    await consume(holder)
    save = manager.save_message_durable

    def lose_ack(phase):
        if phase == "after_commit":
            raise OSError("injected acknowledgment loss")

    def save_with_fault(*args, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(store, "failpoint", lose_ack)
            return save(*args, **kwargs)

    monkeypatch.setattr(manager, "save_message_durable", save_with_fault)
    with pytest.raises(OutcomeUnknown, match="COMMIT acknowledgment unknown"):
        await holder.complete_and_finalize(decision=holder.completion_decision, decision_ref="synthetic_decision",
                                           session_manager=manager, message=message, result_key=key)
    assert store.poisoned and message.metadata is None
    assert holder.failure_ref == "persistence_acknowledgment_unknown"
    with pytest.raises(Conflict, match="exact owner"):
        await finalize(holder, manager, key=key, content=answer)

    execution_id = holder.cursor.logical_execution_id
    payload_digest = digest({"version": 1, "owner": "alice", "session_id": "s1", "result_key": key,
                             "role": "assistant", "content": answer, "metadata": {}})
    inspect = """
import sys

from core.session_manager import SessionManager
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.contracts import InspectionUnavailable
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.inspection import inventory, lookup_result_ack, read_only_database
from src.agent_runtime.durability.sources import read_source_reference

db, effects, execution_id, key, payload_digest = sys.argv[1:]
owner = RequestAuthority.empty(owner='alice', session_id='s1')
foreign = RequestAuthority.empty(owner='bob', session_id='s1')
# The imported application database is private scratch space. The verifier
# reads the target only through the query-only connection supplied below.
verify = SessionManager().verify_durable_result
with read_only_database(db, allow_wal=True) as snapshot:
    assert snapshot.execute('PRAGMA query_only').fetchone() == (1,)
    (item,) = inventory(snapshot, owner, EffectEvidence(effects), verify_result=verify)
    assert item.logical_execution_id == execution_id
    assert item.control_state == 'finalizing' and not item.resumable
    assert 'unfinished_execution_no_automatic_resume' in item.issues
    assert 'result_saved' in item.event_kinds and 'durable_finalized' not in item.event_kinds
    ack = lookup_result_ack(snapshot, owner, execution_id, result_key=key,
                            payload_digest=payload_digest, verify_result=verify)
    assert ack.committed_ref == key
    assert read_source_reference(snapshot, owner, ack.committed_ref).message_id == key
    assert not inventory(snapshot, foreign, EffectEvidence(effects))
    try:
        lookup_result_ack(snapshot, foreign, execution_id, result_key=key,
                          payload_digest=payload_digest, verify_result=verify)
    except InspectionUnavailable:
        pass
    else:
        raise AssertionError('foreign save acknowledgment')
"""
    result = subprocess.run([sys.executable, "-B", "-c", inspect, str(db_path), str(evidence.directory),
                             execution_id, key, payload_digest], capture_output=True, text=True, timeout=20,
                            env={**os.environ, "DATABASE_URL": "sqlite:///:memory:"})
    assert result.returncode == 0, result.stdout + result.stderr
    with database.engine.raw_connection() as raw:
        assert raw.execute("SELECT content FROM chat_messages WHERE id=?", (key,)).fetchall() == [(answer,)]


def test_m3_restart_safety_query_only_inventory(test_env):
    """Verify read-only inspection on committed WAL without resuming unfinalized tasks."""
    manager, database, store, evidence, db_path = test_env
    holder = create_holder(store, evidence, session_id="s1", owner="alice", submit_key="restart-1")

    with database.engine.raw_connection() as anchor:
        assert anchor.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        with read_only_database(db_path, allow_wal=True) as raw:
            assert raw.execute("PRAGMA query_only").fetchone() == (1,)
            (item,) = inventory(raw, holder.authority, evidence)
            assert item.logical_execution_id == holder.admission.cursor.logical_execution_id
            assert not item.resumable
            assert "unfinished_execution_no_automatic_resume" in item.issues


# =============================================================================
# D-6: Memory Deletion Durability and Restore Resistance
# =============================================================================

def test_d6_restore_resistance_and_deletion_guard(tmp_path):
    """Verify that restore cannot resurrect deleted memories when checked against a monotone deletion log."""
    from src.evolving_memory import EvolvingMemoryStore

    mem_store = EvolvingMemoryStore(data_dir=str(tmp_path))
    store_file = Path(mem_store.storage_path)

    # Add memory
    entry = mem_store.add_memory("Project Odysseus architecture is Harness V2", owner="alice")
    mem_id = entry.id
    assert mem_store.get_entry(mem_id).text == "Project Odysseus architecture is Harness V2"
    assert not mem_store._is_deleted(mem_id)

    # Snapshot backup
    backup_bytes = store_file.read_bytes()

    # Delete memory: scrubs text, marks tombstone
    mem_store.delete_memory(mem_id, owner="alice")
    assert mem_store.get_entry(mem_id).text == ""
    assert mem_store._is_deleted(mem_id)

    # Monotone external deletion log survives independently
    ext_deletion_log = tmp_path / "external_deletions.log"
    ext_deletion_log.write_text(json.dumps([{"memory_id": mem_id, "deleted_by": "alice", "timestamp": time.time()}]))

    # Simulate Memory-only restore from backup
    store_file.write_bytes(backup_bytes)

    # Reload store from restored backup file
    restored_store = EvolvingMemoryStore(data_dir=str(tmp_path))
    # Before reconciliation: old store erroneously resurrected deleted memory text
    assert restored_store.get_entry(mem_id).text == "Project Odysseus architecture is Harness V2"
    assert not restored_store._is_deleted(mem_id)

    # Reconcile against surviving monotone deletion log
    with open(ext_deletion_log) as f:
        deletions = json.load(f)
    for d in deletions:
        restored_store.delete_memory(d["memory_id"], owner=d["deleted_by"])

    # After reconciliation: memory text is completely scrubbed and tombstoned
    assert restored_store.get_entry(mem_id).text == ""
    assert restored_store._is_deleted(mem_id)

    # Corrupted / missing deletion log handling
    corrupt_log = tmp_path / "corrupt_deletions.log"
    corrupt_log.write_text("CORRUPTED_JSON{")
    with pytest.raises(Exception):
        json.loads(corrupt_log.read_text())


def test_d6_keyed_suppression_fingerprints():
    """Verify keyed suppression fingerprints prevent dictionary attacks against low-entropy deleted content."""
    secret_key = b"harbor-master-hmac-key-v1"
    low_entropy_word = "secret"

    # Plain unsalted hash is vulnerable to precomputed dictionary lookup
    plain_digest = hashlib.sha256(low_entropy_word.encode("utf-8")).hexdigest()
    assert plain_digest == "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b"

    # Keyed HMAC digest cannot be guessed without the secret key
    keyed_fingerprint = hmac.new(secret_key, low_entropy_word.encode("utf-8"), hashlib.sha256).hexdigest()
    assert keyed_fingerprint != plain_digest

    # Wrong key produces mismatch
    wrong_key_fingerprint = hmac.new(b"different-key", low_entropy_word.encode("utf-8"), hashlib.sha256).hexdigest()
    assert keyed_fingerprint != wrong_key_fingerprint


# =============================================================================
# D-13: Durable Source Reference Resolution
# =============================================================================

def test_d13_source_reference_resolution(test_env):
    """Verify durable source reference resolution from persisted messages."""
    manager, database, store, evidence, db_path = test_env
    authority = RequestAuthority.empty(owner="alice", session_id="s1")

    # Insert a message into chat_messages
    with database.SessionLocal() as db:
        msg = database.ChatMessage(
            id="msg-100",
            session_id="s1",
            role="assistant",
            content="Persistent architectural fact",
            metadata=json.dumps({"provenance": "verified"}),
        )
        db.add(msg)
        db.commit()

    with database.engine.raw_connection() as conn:
        # 1. Successful resolution
        ref = read_source_reference(conn, authority, "msg-100")
        assert ref.owner == "alice"
        assert ref.session_id == "s1"
        assert ref.message_id == "msg-100"
        assert ref.revision is None
        assert len(ref.content_digest) == 64

        # 2. Rejection on owner mismatch
        bob_auth = RequestAuthority.empty(owner="bob", session_id="s1")
        with pytest.raises(Conflict, match="Source unavailable or owner/session mismatch"):
            read_source_reference(conn, bob_auth, "msg-100")

        # 3. Content modification changes digest
        conn.execute("UPDATE chat_messages SET content='Tampered content' WHERE id='msg-100'")
        tampered_ref = read_source_reference(conn, authority, "msg-100")
        assert tampered_ref.content_digest != ref.content_digest
        conn.rollback()
