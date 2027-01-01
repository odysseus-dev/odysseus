"""Qualify the held document producer against real SQLite connections."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import sqlite3
from threading import Event, local
from uuid import uuid4

import pytest
from sqlalchemy import event as sql_event
from starlette.requests import Request

from core.models import ChatMessage
from src import llm_core
from src.agent_runtime import document_creation
from src.agent_runtime.authority import RequestAuthority, request_authority_for_http
from src.agent_runtime.canonical_engine import event
from src.agent_runtime.document_witness import read_document_witness
from src.agent_runtime.durability.contracts import PreparedRequestV1
from src.agent_runtime.durability.inspection import inventory, read_only_database
from src.agent_runtime.durability.sources import read_source_reference
from src.agent_runtime.effects import CleanupState, ExecutionOutcome, Impact
from src.agent_runtime.invocation import current_invocation
from src.agent_runtime.project_authority import (
    add_project_member,
    bind_session_project,
    create_project,
    revoke_project_member,
)
from src.tool_approvals import document_content_digest
from tests.test_hv2_integration_canonical_runtime import (
    DOCUMENT_ARGS,
    DOCUMENT_BODY,
    DOCUMENT_REQUEST,
    canonical_session_env,
    consume,
    create_holder,
)


PROMPT = [{"role": "user", "content": DOCUMENT_REQUEST}]
WAIT = 10


@pytest.fixture
def native_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    arguments = {}

    async def model(**options):
        if any(message["role"] == "tool" for message in options["messages"]):
            yield event({"delta": "Created."})
        else:
            yield event({"type": "tool_calls", "calls": [{
                "id": "same-provider-id",
                "name": "create_document",
                "arguments": arguments[current_invocation().journal_invocation_id],
            }]})
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", model)
    with canonical_session_env(tmp_path) as environment:
        yield environment, arguments


def project_session(environment, session, owner, project, *, project_owner=None):
    manager, database, *_ = environment
    if session != "s1":
        manager.create_session(session, "Test", "http://inert", "model", owner=owner)
    with closing(database.engine.raw_connection()) as raw:
        create_project(raw, project, project_owner or owner, project)
        if project_owner and project_owner != owner:
            add_project_member(raw, project, owner)
        bind_session_project(raw, session, project, owner)
        raw.commit()


def document_turn(native_env, key, *, owner="alice", session="s1", project="alpha",
                  source_id=None, arguments=DOCUMENT_ARGS, _native_arbitration=None):
    environment, model_arguments = native_env
    manager, _, store, evidence, _ = environment
    if source_id is None:
        message = ChatMessage("user", DOCUMENT_REQUEST, {"project_id": project, "trusted": True})
        manager.add_message(session, message)
        source_id = message.metadata["_db_id"]
    request = Request({"type": "http", "headers": []})
    request.state.current_user = owner
    authority = request_authority_for_http(request, DOCUMENT_REQUEST, owner=owner, session_id=session,
                                           project_id=project)
    with store.inspect_snapshot() as raw:
        source = read_source_reference(raw, authority, source_id)
    holder = create_holder(store, evidence, owner=owner, session_id=session, submit_key=key,
                           authority=authority, document_source=source, _native_arbitration=_native_arbitration)
    model_arguments[holder.journal_invocation_id] = arguments
    return holder, source


def run_turn(holder):
    return asyncio.run(consume(holder, messages=PROMPT))


def output_ids(chunks):
    return [json.loads(chunk[6:])["doc_id"] for chunk in chunks
            if '"type": "tool_output"' in chunk and '"doc_id"' in chunk]


def only_operation(raw, holder, evidence):
    (execution,) = inventory(raw, holder.authority, evidence)
    (operation,) = execution.operations
    return execution, operation


def parent_rows(raw):
    return tuple(raw.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                 for table in ("sessions", "chat_messages", "session_projects", "project_members", "projects"))


def counts(raw):
    return tuple(raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                 for table in ("documents", "document_versions", "b2_document_creations"))


@pytest.mark.parametrize("shared_parent", [False, True], ids=["separate-owners-projects", "same-source-different-input"])
def test_independent_creates_overlap_at_native_entry_and_serialize_sqlite_writes(
    native_env, monkeypatch, shared_parent,
):
    environment, _ = native_env
    _, database, store, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    first, source = document_turn(native_env, "first")
    if shared_parent:
        other_body = "Independent version-one content"
        second, _ = document_turn(
            native_env, "second", source_id=source.message_id,
            arguments=json.dumps({"title": "Plan", "language": "markdown", "content": other_body}),
        )
    else:
        other_body = DOCUMENT_BODY
        project_session(environment, "s2", "bob", "beta")
        second, _ = document_turn(native_env, "second", session="s2", owner="bob", project="beta")

    first_entered, second_entered, first_staged = Event(), Event(), Event()
    second_begin, second_acquired, release_first = Event(), Event(), Event()
    active = local()
    preparations, connections = {}, {}
    commit = document_creation.commit_document_creation

    def at_native_entry(prepared):
        # Two independent callers own two real dispatch tasks on separate loops.
        # The producer itself remains synchronous and runs in its owning task.
        role = "first" if prepared.authority.request_id == first.authority.request_id else "second"
        active.role = role
        preparations[role] = prepared
        try:
            if role == "first":
                first_entered.set()
                assert second_entered.wait(WAIT)
            else:
                second_entered.set()
                assert first_staged.wait(WAIT)
            return commit(prepared)
        finally:
            del active.role

    def before_sql(connection, _cursor, statement, *_):
        if statement != "BEGIN IMMEDIATE":
            return
        role = active.role
        raw = connection.connection.driver_connection
        # Retain only the identity so the owning session can close normally.
        connections[role] = id(raw)
        if role == "second":
            def trace(sql):
                if sql == "BEGIN IMMEDIATE":
                    second_begin.set()

            raw.set_trace_callback(trace)

    def after_sql(connection, _cursor, statement, *_):
        role = getattr(active, "role", None)
        if role == "first" and statement.startswith("INSERT INTO document_versions "):
            first_staged.set()
            assert release_first.wait(WAIT)
        if role == "second" and statement == "BEGIN IMMEDIATE":
            connection.connection.driver_connection.set_trace_callback(None)
            second_acquired.set()

    with store.inspect_snapshot() as raw:
        before = parent_rows(raw)
    monkeypatch.setattr(document_creation, "commit_document_creation", at_native_entry)
    sql_event.listen(database.engine, "before_cursor_execute", before_sql)
    sql_event.listen(database.engine, "after_cursor_execute", after_sql)
    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            first_result = callers.submit(run_turn, first)
            try:
                assert first_entered.wait(WAIT)
                second_result = callers.submit(run_turn, second)
                assert second_begin.wait(WAIT)
                assert first_staged.is_set() and second_entered.is_set()
                assert connections["first"] != connections["second"]
                assert not first_result.done() and not second_result.done()
                assert not second_acquired.is_set()
                with store.inspect_snapshot() as raw:
                    assert counts(raw) == (0, 0, 0)
            finally:
                release_first.set()
            results = [first_result.result(WAIT), second_result.result(WAIT)]
    finally:
        sql_event.remove(database.engine, "before_cursor_execute", before_sql)
        sql_event.remove(database.engine, "after_cursor_execute", after_sql)

    assert second_acquired.is_set()
    assert set(preparations["first"].conflict_keys).isdisjoint(preparations["second"].conflict_keys)
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (2, 2, 2)
        assert parent_rows(raw) == before
        witnesses = []
        for role, holder, chunks, body in zip(
            ("first", "second"), (first, second), results, (DOCUMENT_BODY, other_body), strict=True,
        ):
            prepared = preparations[role]
            (doc_id,) = output_ids(chunks)
            assert doc_id == prepared.resource.record_id
            assert raw.execute("""SELECT d.owner,d.session_id,sp.project_id,d.title,d.language,d.current_content,
                d.version_count,d.is_active,v.id,v.version_number,v.content,v.source,v.summary
                FROM documents d JOIN document_versions v ON v.document_id=d.id
                JOIN session_projects sp ON sp.session_id=d.session_id WHERE d.id=?""", (doc_id,)).fetchall() == [
                (holder.authority.owner, holder.authority.session_id, holder.authority.project_id,
                 "Plan", "markdown", body, 1, 1, prepared.resource.revision, 1, body, "ai", "Created by AI"),
            ]
            execution_id = holder.admission.cursor.logical_execution_id
            operation, = [op for execution in inventory(raw, holder.authority, evidence)
                          if execution.logical_execution_id == execution_id for op in execution.operations]
            witness = read_document_witness(raw, operation.journal_invocation_id, operation.action_id)
            assert operation.disposition == "linked"
            assert operation.producer_commit_ref == operation.result_ref == witness.reference
            assert witness.target == prepared.target
            assert witness.content_digest == document_content_digest(body)
            witnesses.append(witness)
        for field in ("journal_invocation_id", "action_id", "dispatch_id", "document_id", "version_id", "reference"):
            assert getattr(witnesses[0], field) != getattr(witnesses[1], field)
        if not shared_parent:
            assert not inventory(raw, RequestAuthority.empty(owner="bob", session_id="s1"), evidence)
            assert not inventory(raw, RequestAuthority.empty(owner="alice", session_id="s2"), evidence)


def test_same_source_and_input_refuse_contender_then_refuse_fresh_duplicate(native_env, monkeypatch):
    environment, _ = native_env
    _, _, _, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    first, source = document_turn(native_env, "first")
    second, _ = document_turn(native_env, "second", source_id=source.message_id)
    entered, release = Event(), Event()
    preparations, starts = {}, []
    prepare = document_creation.prepare_document_creation
    commit = document_creation.commit_document_creation

    @contextmanager
    def record_preparation(*args):
        with prepare(*args) as prepared:
            preparations[prepared.authority.request_id] = prepared
            yield prepared

    def hold_writer(prepared):
        starts.append(prepared.authority.request_id)
        entered.set()
        assert release.wait(WAIT)
        return commit(prepared)

    monkeypatch.setattr(document_creation, "prepare_document_creation", record_preparation)
    monkeypatch.setattr(document_creation, "commit_document_creation", hold_writer)
    with ThreadPoolExecutor(max_workers=1) as caller:
        pending = caller.submit(run_turn, first)
        try:
            assert entered.wait(WAIT)
            refused = run_turn(second)
            assert any("Unresolved durable operation conflict" in chunk for chunk in refused), refused
            assert not output_ids(refused)
            first_keys, second_keys = (preparations[holder.authority.request_id].conflict_keys
                                       for holder in (first, second))
            assert first_keys[0] != second_keys[0] and first_keys[1] == second_keys[1]
        finally:
            release.set()
        (doc_id,) = output_ids(pending.result(WAIT))

    duplicate, _ = document_turn(native_env, "fresh-duplicate", source_id=source.message_id)
    refused = run_turn(duplicate)
    assert any("already committed for the persisted turn" in chunk for chunk in refused), refused
    assert not output_ids(refused)
    assert starts == [first.authority.request_id]
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (1, 1, 1)
        (action,) = first.invocation.journal.actions
        witness = read_document_witness(raw, first.journal_invocation_id, action.action_id)
        assert witness.document_id == doc_id
        assert raw.execute("""SELECT d.current_content,v.id,v.content FROM documents d
            JOIN document_versions v ON d.id=v.document_id WHERE d.id=?""", (doc_id,)).fetchone() == (
            DOCUMENT_BODY, witness.version_id, DOCUMENT_BODY,
        )
        by_id = {execution.logical_execution_id: execution for execution in inventory(raw, first.authority, evidence)}
        (winning_operation,) = by_id[first.admission.cursor.logical_execution_id].operations
        (refused_operation,) = by_id[second.admission.cursor.logical_execution_id].operations
        assert winning_operation.disposition == "linked"
        assert refused_operation.disposition == "prepared" and refused_operation.entry_seq is None


@pytest.mark.parametrize("colliding_id", ["document_id", "version_id"])
def test_competing_global_id_is_rechecked_in_the_native_writer(native_env, monkeypatch, colliding_id):
    environment, _ = native_env
    _, _, _, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    first, _ = document_turn(native_env, "first")
    project_session(environment, "s2", "bob", "beta")
    second, _ = document_turn(native_env, "second", session="s2", owner="bob", project="beta")
    document_id, version_id = uuid4(), uuid4()
    ids = iter((document_id, version_id,
                document_id if colliding_id == "document_id" else uuid4(),
                version_id if colliding_id == "version_id" else uuid4()))
    first_entered, second_entered, first_finished = Event(), Event(), Event()
    preparations = {}
    commit = document_creation.commit_document_creation

    def order_writers(prepared):
        preparations[prepared.authority.owner] = prepared
        if prepared.authority.owner == "alice":
            first_entered.set()
            assert second_entered.wait(WAIT)
        else:
            second_entered.set()
            assert first_finished.wait(WAIT)
        return commit(prepared)

    monkeypatch.setattr(document_creation, "uuid4", lambda: next(ids))
    monkeypatch.setattr(document_creation, "commit_document_creation", order_writers)
    with ThreadPoolExecutor(max_workers=2) as callers:
        original = callers.submit(run_turn, first)
        try:
            assert first_entered.wait(WAIT)
            contender = callers.submit(run_turn, second)
            assert output_ids(original.result(WAIT)) == [str(document_id)]
        finally:
            first_finished.set()
        refused = contender.result(WAIT)
    assert any("Prepared document or version already exists" in chunk for chunk in refused), refused
    assert not output_ids(refused)
    assert set(preparations["alice"].conflict_keys).isdisjoint(preparations["bob"].conflict_keys)
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (1, 1, 1)
        _, winner = only_operation(raw, first, evidence)
        witness = read_document_witness(raw, winner.journal_invocation_id, winner.action_id)
        assert winner.producer_commit_ref == winner.result_ref == witness.reference
        assert (witness.owner, witness.document_id, witness.version_id) == ("alice", str(document_id), str(version_id))
        _, loser = only_operation(raw, second, evidence)
        assert loser.start_evidence == "entry_authorized"
        assert loser.producer_commit_ref is None and loser.result_ref is None


@pytest.mark.parametrize("colliding_id", ["document_id", "version_id"])
def test_historical_witness_refuses_id_reuse_after_document_deletion(native_env, monkeypatch, colliding_id):
    environment, _ = native_env
    _, database, _, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    first, _ = document_turn(native_env, "original")
    (doc_id,) = output_ids(run_turn(first))
    with read_only_database(path, allow_wal=True) as raw:
        _, first_operation = only_operation(raw, first, evidence)
        original = read_document_witness(raw, first_operation.journal_invocation_id, first_operation.action_id)
        stored_witness = raw.execute("SELECT * FROM b2_document_creations").fetchall()
    with closing(database.engine.raw_connection()) as raw:
        raw.execute("DELETE FROM documents WHERE id=?", (doc_id,))
        raw.commit()

    project_session(environment, "s2", "bob", "beta")
    second, _ = document_turn(native_env, "collision", session="s2", owner="bob", project="beta")
    ids = iter((
        original.document_id if colliding_id == "document_id" else uuid4(),
        original.version_id if colliding_id == "version_id" else uuid4(),
    ))
    monkeypatch.setattr(document_creation, "uuid4", lambda: next(ids))
    chunks = run_turn(second)
    assert any("Tool execution failed before a result could be confirmed." in chunk for chunk in chunks), chunks
    assert not any("UNIQUE constraint failed" in chunk for chunk in chunks)
    assert not output_ids(chunks)
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (0, 0, 1)
        assert raw.execute("SELECT * FROM b2_document_creations").fetchall() == stored_witness
        _, refused = only_operation(raw, second, evidence)
        assert refused.producer_commit_ref is None and refused.result_ref is None
        _, existing = only_operation(raw, first, evidence)
        assert existing.result_ref == existing.producer_commit_ref == original.reference


@pytest.mark.parametrize("fault,applied", [
    ("version-insert", False),
    ("witness-insert", False),
    ("pre-commit", False),
    ("commit-ack", True),
    ("cleanup-ack", True),
])
def test_writer_failures_preserve_exact_effect_facts(native_env, monkeypatch, fault, applied):
    environment, _ = native_env
    _, database, store, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    holder, source = document_turn(native_env, "failure")
    commit = document_creation.commit_document_creation
    attempts, committed_sessions = [], []
    writing = False

    def capture_attempt(prepared):
        nonlocal writing
        attempts.append(prepared)
        writing = True
        try:
            return commit(prepared)
        finally:
            writing = False

    def before_commit(_session):
        if writing:
            with store.inspect_snapshot() as raw:
                assert counts(raw) == (0, 0, 0)
            raise OSError("before native commit")

    def after_commit(session):
        if writing:
            committed_sessions.append(session)
            if fault == "commit-ack":
                raise OSError("after native SQLite commit")

    def fail_after_close(session):
        close(session)
        if session in committed_sessions:
            raise OSError("native session cleanup acknowledgment lost")

    with monkeypatch.context() as inject:
        inject.setattr(document_creation, "commit_document_creation", capture_attempt)
        if fault in {"version-insert", "witness-insert"}:
            table = "document_versions" if fault == "version-insert" else "b2_document_creations"
            with closing(database.engine.raw_connection()) as raw:
                raw.execute(f"""CREATE TRIGGER fail_native_insert BEFORE INSERT ON {table}
                    BEGIN SELECT RAISE(ABORT, 'injected native persistence failure'); END""")
                raw.commit()
        else:
            listeners = [("before_commit", before_commit)] if fault == "pre-commit" else [
                ("after_commit", after_commit),
            ]
            for name, callback in listeners:
                sql_event.listen(database.SessionLocal, name, callback)
            if fault == "cleanup-ack":
                session_type = database.SessionLocal.class_
                close = session_type.close
                inject.setattr(session_type, "close", fail_after_close)
        try:
            chunks = run_turn(holder)
        finally:
            if fault not in {"version-insert", "witness-insert"}:
                for name, callback in listeners:
                    sql_event.remove(database.SessionLocal, name, callback)

    assert not output_ids(chunks)
    assert len(attempts) == 1
    assert not store._inflight
    assert not holder.completion_decision.can_complete
    internal_detail = {
        "version-insert": "injected native persistence failure",
        "witness-insert": "injected native persistence failure",
        "pre-commit": "Document commit acknowledgment unavailable",
        "commit-ack": "Document commit acknowledgment unavailable",
        "cleanup-ack": "native session cleanup acknowledgment lost",
    }
    assert any("Tool execution failed before a result could be confirmed." in chunk for chunk in chunks), chunks
    assert not any(internal_detail[fault] in chunk for chunk in chunks)
    history = holder.invocation.journal.effects.history()
    (claim,) = history.claims
    outcome = history.latest_outcome(claim.effect_id)
    assert (outcome.execution, outcome.impact, outcome.cleanup) == (
        ExecutionOutcome.INTERRUPTED, Impact.POSSIBLE, CleanupState.UNKNOWN,
    )
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == ((1, 1, 1) if applied else (0, 0, 0))
        execution, operation = only_operation(raw, holder, evidence)
        assert execution.control_state != "closed" and not execution.resumable
        assert operation.disposition == "outcome_unknown" and operation.start_evidence == "entry_authorized"
        assert operation.result_ref is None
        witness = read_document_witness(raw, operation.journal_invocation_id, operation.action_id)
        if applied:
            assert witness.target == attempts[0].target
            assert operation.producer_commit_ref == witness.reference
        else:
            assert witness is None and operation.producer_commit_ref is None
    duplicate = store.admit(holder.authority, "failure", PreparedRequestV1("prep-1", "0" * 64, "main"))
    assert duplicate.ticket is None
    retry, _ = document_turn(native_env, "fresh-occurrence", source_id=source.message_id)
    monkeypatch.setattr(document_creation, "commit_document_creation", capture_attempt)
    refused = run_turn(retry)
    reason = "already committed for the persisted turn" if applied else "Unresolved durable operation conflict"
    assert any(reason in chunk for chunk in refused), refused
    assert not output_ids(refused) and len(attempts) == 1


def test_witness_inspection_failure_preserves_uncertainty_and_reopens_original_fact(native_env):
    environment, _ = native_env
    _, _, _, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha")
    holder, _ = document_turn(native_env, "inspect")
    (doc_id,) = output_ids(run_turn(holder))

    def deny_witness_reads(action, table, *_):
        if action == sqlite3.SQLITE_READ and table == "b2_document_creations":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with read_only_database(path, allow_wal=True) as raw:
        raw.set_authorizer(deny_witness_reads)
        execution, unavailable = only_operation(raw, holder, evidence)
        assert "referenced_effect_integrity_failure" in execution.issues
        assert unavailable.disposition == "unavailable"
        assert unavailable.producer_commit_ref is None and unavailable.result_ref is None
        assert not execution.resumable
    with read_only_database(path, allow_wal=True) as raw:
        _, original = only_operation(raw, holder, evidence)
        assert original.disposition == "linked" and original.producer_commit_ref == original.result_ref
        witness = read_document_witness(raw, original.journal_invocation_id, original.action_id)
        assert witness.document_id == doc_id and original.result_ref == witness.reference
        assert counts(raw) == (1, 1, 1)


def test_writer_refuses_project_revoked_after_durable_entry(native_env, monkeypatch):
    environment, _ = native_env
    _, database, _, evidence, path = environment
    project_session(environment, "s1", "alice", "alpha", project_owner="admin")
    holder, _ = document_turn(native_env, "revoked")
    commit = document_creation.commit_document_creation
    starts = []

    def revoke_then_commit(prepared):
        starts.append(prepared)
        with closing(database.engine.raw_connection()) as raw:
            revoke_project_member(raw, "alpha", "alice")
            raw.commit()
        return commit(prepared)

    monkeypatch.setattr(document_creation, "commit_document_creation", revoke_then_commit)
    chunks = run_turn(holder)
    assert len(starts) == 1 and not output_ids(chunks), chunks
    assert any("Persisted document source is no longer current" in chunk for chunk in chunks), chunks
    with read_only_database(path, allow_wal=True) as raw:
        assert counts(raw) == (0, 0, 0)
        execution, operation = only_operation(raw, holder, evidence)
        assert not execution.resumable and "durable_finalized" not in execution.event_kinds
        assert operation.start_evidence == "entry_authorized" and operation.entry_seq is not None
        assert operation.producer_commit_ref is None and operation.result_ref is None
