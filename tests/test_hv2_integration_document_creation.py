"""Live SQLite tests for the dormant native document writer boundary."""
import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest
from sqlalchemy import event
from starlette.requests import Request

from core.models import ChatMessage
from src.agent_runtime.authority import ExactOperation, bind_request_authority, request_authority_for_http
from src.agent_runtime.document_creation import (
    DocumentCommitUnknown, commit_document_creation, prepare_document_creation,
)
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.sources import read_source_reference
from src.agent_runtime.owned_resources import admit_owned_operation, bind_owned_operation
from src.agent_runtime.remote_resources import bind_backend_for_operation, bind_backend_operation
from src.agent_runtime.resources import ResourceIdentityError
from src.tool_approvals import document_content_digest
from tests.helpers.database import enable_native_document_durability, isolated_session_database


TURN = "Create a document titled Plan with an outline."
BODY = "first section\nsecond section"
TOOL_INPUT = f"<title>Plan</title><language>markdown</language><content>{BODY}</content>"


@pytest.fixture
def document_env(tmp_path):
    with isolated_session_database(tmp_path) as (manager, database):
        enable_native_document_durability(database.engine)
        manager.create_session("chat", "Test conversation", "http://inert", "model", owner="alice")
        message = ChatMessage("user", TURN)
        manager.add_message("chat", message)
        path = Path(database.engine.url.database)
        effects = path.parent / "effects"
        effects.mkdir()
        ownership = LocalDomainOwnership.acquire(path, effects, enabled=True)
        request = Request({"type": "http", "headers": []})
        request.state.current_user = "alice"
        authority = request_authority_for_http(request, TURN, owner="alice", session_id="chat")
        with database.engine.raw_connection() as connection:
            source = read_source_reference(connection.driver_connection, authority, message.metadata["_db_id"])
        yield manager, database, ownership, authority, source


@contextmanager
def prepared_document(environment, *, content=TOOL_INPUT, source=None):
    _, database, ownership, authority, attached_source = environment
    operation = ExactOperation.normalize("create_document", content)
    effective = authority.restrict()
    assert effective.permits(operation)
    owned = admit_owned_operation(effective, operation)
    backend = bind_backend_for_operation(effective, operation)
    with (bind_request_authority(effective), bind_owned_operation(owned), bind_backend_operation(backend),
          database.engine.raw_connection() as connection):
        snapshot = connection.driver_connection
        snapshot.execute("BEGIN")
        with prepare_document_creation(snapshot, ownership, source or attached_source) as prepared:
            snapshot.rollback()
            yield prepared


def stored_documents(database):
    with database.engine.raw_connection() as raw:
        docs = raw.execute("SELECT id,owner,session_id,title,language,current_content,version_count FROM documents").fetchall()
        versions = raw.execute("SELECT id,document_id,version_number,content FROM document_versions").fetchall()
    return docs, versions


async def test_native_document_writer_fences_the_exact_turn_and_commits_one_revision(document_env, monkeypatch):
    from src.agent_tools import document_tools
    from src import event_bus

    _, database, ownership, _, _ = document_env
    dispatched_events = []
    monkeypatch.setattr(document_tools, "_active_document_id", None)
    monkeypatch.setattr(event_bus, "fire_event", lambda *args: dispatched_events.append(args))
    write_transactions = []

    def prove_writer_lock(_connection, _cursor, statement, *_):
        if statement.startswith("INSERT INTO documents "):
            with sqlite3.connect(ownership.database_path, timeout=0) as other:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    other.execute("UPDATE sessions SET owner='bob' WHERE id='chat'")
            write_transactions.append(statement)

    event.listen(database.engine, "before_cursor_execute", prove_writer_lock)
    try:
        with prepared_document(document_env) as prepared:
            with pytest.raises(ResourceIdentityError, match="Exact live document"):
                commit_document_creation(replace(prepared))
            with bind_request_authority(prepared.authority.restrict(disabled_tools={"create_document"})):
                with pytest.raises(ResourceIdentityError, match="Exact live document"):
                    commit_document_creation(prepared)

            async def copied_context():
                return commit_document_creation(prepared)

            with pytest.raises(ResourceIdentityError, match="Exact live document"):
                await asyncio.create_task(copied_context())

            result = commit_document_creation(prepared)
            with pytest.raises(ResourceIdentityError, match="already exists"):
                commit_document_creation(prepared)
        with pytest.raises(ResourceIdentityError, match="Exact live document"):
            commit_document_creation(prepared)
    finally:
        event.remove(database.engine, "before_cursor_execute", prove_writer_lock)

    target = prepared.resource
    assert result.preparation is prepared and result.content_sha256 == document_content_digest(BODY)
    assert stored_documents(database) == (
        [(target.record_id, "alice", "chat", "Plan", "markdown", BODY, 1)],
        [(target.revision, target.record_id, 1, BODY)],
    )
    assert len(write_transactions) == 1
    assert dispatched_events == [] and document_tools.get_active_document() is None


@pytest.mark.parametrize("change", ["same-id-replacement", "retention-replacement", "history-replacement", "metadata", "owner"])
async def test_writer_refuses_invalidated_source_between_preparation_and_mutation(document_env, change):
    manager, database, _, _, source = document_env
    with prepared_document(document_env) as prepared:
        if change in {"same-id-replacement", "retention-replacement"}:
            if change == "retention-replacement":
                from src.cleanup_service import CleanupConfig, cleanup_old_sessions

                cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
                with database.SessionLocal() as db:
                    chat = db.get(database.Session, "chat")
                    chat.archived = True
                    chat.created_at = chat.last_accessed = cutoff
                    db.add_all(database.Session(id=f"recent-{index}", owner="alice", name="Recent",
                                                endpoint_url="inert", model="model")
                               for index in range(CleanupConfig.PRESERVE_RECENT_COUNT))
                    db.commit()
                removed, _ = await cleanup_old_sessions(manager, owner="alice")
                assert removed == 1
            else:
                assert manager.delete_session("chat")
            manager.create_session("chat", "Replacement", "http://inert", "model", owner="alice")
            manager.add_message("chat", ChatMessage("user", TURN))
        elif change == "history-replacement":
            assert manager.replace_messages("chat", [ChatMessage("user", TURN)])
        else:
            with database.engine.raw_connection() as raw:
                if change == "owner":
                    raw.execute("UPDATE sessions SET owner='bob' WHERE id='chat'")
                else:
                    raw.execute('UPDATE chat_messages SET metadata=? WHERE id=?',
                                ('{"trusted":false}', source.message_id))
                raw.commit()
        with pytest.raises(ResourceIdentityError, match="source is no longer current"):
            commit_document_creation(prepared)
    assert stored_documents(database) == ([], [])


async def test_document_writer_rejects_unqualified_database_and_non_user_anchor(document_env):
    manager, database, ownership, authority, _ = document_env
    non_user = ChatMessage("assistant", TURN)
    manager.add_message("chat", non_user)
    with database.engine.raw_connection() as raw:
        source = read_source_reference(raw, authority, non_user.metadata["_db_id"])
    with pytest.raises(ResourceIdentityError, match="source is no longer current"):
        with prepared_document(document_env, source=source):
            pytest.fail("prepared an assistant message as trusted ingress")

    with prepared_document(document_env) as prepared, closing(sqlite3.connect(ownership.database_path)) as raw:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute("BEGIN")
        with pytest.raises(ResourceIdentityError, match="foreign-key domain"):
            prepared.require_current(raw)
    assert stored_documents(database) == ([], [])


@pytest.mark.parametrize("metadata", [{"trusted": False}, {"tool_gate_untrusted": True}])
async def test_resolved_source_reference_alone_does_not_qualify_untrusted_scope(document_env, metadata):
    manager, database, _, authority, _ = document_env
    message = ChatMessage("user", TURN, metadata)
    manager.add_message("chat", message)
    with database.engine.raw_connection() as raw:
        source = read_source_reference(raw, authority, message.metadata["_db_id"])
    with pytest.raises(ResourceIdentityError, match="outside the qualified document scope"):
        with prepared_document(document_env, source=source):
            pytest.fail("qualified imported or unbound project history")
    assert stored_documents(database) == ([], [])


async def test_project_marked_document_source_without_membership_is_unavailable(document_env):
    from src.agent_runtime.durability.contracts import Conflict

    manager, database, _, authority, _ = document_env
    message = ChatMessage("user", TURN, {"project_id": "unverified"})
    manager.add_message("chat", message)
    with database.engine.raw_connection() as raw:
        with pytest.raises(Conflict, match="authoritative membership binding"):
            read_source_reference(raw, authority, message.metadata["_db_id"])
    assert stored_documents(database) == ([], [])


async def test_positive_document_creation_in_authorized_project_session(document_env):
    """F-05: Positive M2 document creation in project-bound sessions with verified authority."""
    from src.agent_runtime.project_authority import (
        ensure_project_tables, create_project, bind_session_project, revoke_project_member,
    )
    from src.agent_runtime.document_witness import DOCUMENT_CREATION, DocumentCreationWitness

    manager, database, ownership, _, _ = document_env

    # Setup project and bind session
    with database.engine.raw_connection() as raw:
        ensure_project_tables(raw)
        create_project(raw, "proj-alpha", "alice", "Alpha Project")
        bind_session_project(raw, "chat", "proj-alpha", "alice")
        raw.commit()

    # Add trusted message carrying project_id metadata
    msg = ChatMessage("user", "Create a document titled Alpha Plan.",
                      metadata={"trusted": True, "project_id": "proj-alpha"})
    manager.add_message("chat", msg)

    request = Request({"type": "http", "headers": []})
    request.state.current_user = "alice"
    auth = request_authority_for_http(request, msg.content, owner="alice", session_id="chat", project_id="proj-alpha")

    with database.engine.raw_connection() as raw:
        source = read_source_reference(raw, auth, msg.metadata["_db_id"])

    operation = ExactOperation.normalize("create_document", TOOL_INPUT)
    effective = auth.restrict()
    assert effective.permits(operation)
    owned = admit_owned_operation(effective, operation)
    backend = bind_backend_for_operation(effective, operation)
    with (bind_request_authority(effective), bind_owned_operation(owned), bind_backend_operation(backend),
          database.engine.raw_connection() as connection):
        snapshot = connection.driver_connection
        snapshot.execute("BEGIN")
        with prepare_document_creation(snapshot, ownership, source) as prepared:
            snapshot.rollback()
            result = commit_document_creation(prepared)
            assert result is not None

    # Document was created successfully in project-bound session
    docs, vers = stored_documents(database)
    assert len(docs) == 1
    assert docs[0][0] == prepared.resource.record_id
    assert docs[0][1] == "alice"
    assert docs[0][2] == "chat"
    assert len(vers) == 1
    assert vers[0][2] == 1


async def test_document_writer_refuses_legacy_table_without_cascade(document_env):
    _, database, ownership, _, _ = document_env
    with prepared_document(document_env) as prepared, closing(sqlite3.connect(ownership.database_path)) as raw:
        raw.executescript("""ALTER TABLE chat_messages RENAME TO old_chat_messages;
            CREATE TABLE chat_messages AS SELECT * FROM old_chat_messages;""")
        with pytest.raises(ResourceIdentityError, match="lacks the session delete cascade"):
            commit_document_creation(prepared)
    assert stored_documents(database) == ([], [])


async def test_failed_version_insert_rolls_back_native_document(document_env):
    _, database, _, _, _ = document_env

    def fail_version(_connection, _cursor, statement, *_):
        if statement.startswith("INSERT INTO document_versions "):
            raise RuntimeError("version insert fault")

    event.listen(database.engine, "before_cursor_execute", fail_version)
    try:
        with prepared_document(document_env) as prepared:
            with pytest.raises(RuntimeError, match="version insert fault"):
                commit_document_creation(prepared)
    finally:
        event.remove(database.engine, "before_cursor_execute", fail_version)
    assert stored_documents(database) == ([], [])


async def test_lost_native_commit_ack_returns_no_witness_or_duplicate(document_env):
    _, database, _, _, _ = document_env

    def lose_ack(_session):
        raise RuntimeError("lost document acknowledgment")

    with prepared_document(document_env) as prepared:
        event.listen(database.SessionLocal, "after_commit", lose_ack)
        try:
            with pytest.raises(DocumentCommitUnknown, match="acknowledgment unavailable"):
                commit_document_creation(prepared)
        finally:
            event.remove(database.SessionLocal, "after_commit", lose_ack)
        with pytest.raises(ResourceIdentityError, match="already exists"):
            commit_document_creation(prepared)

    documents, versions = stored_documents(database)
    assert [doc[0] for doc in documents] == [prepared.resource.record_id]
    assert [version[0] for version in versions] == [prepared.resource.revision]


async def test_legacy_gate08_create_still_returns_document_and_fires_event(document_env, monkeypatch):
    from src.agent_tools import document_tools
    from src import event_bus
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_execution import execute_tool_block
    from src.tool_types import ToolBlock

    _, database, _, authority, _ = document_env
    dispatched_events = []
    monkeypatch.setattr(document_tools, "_active_document_id", None)
    monkeypatch.setattr(event_bus, "fire_event", lambda *args: dispatched_events.append(args))
    _, result = await execute_tool_block(ToolBlock("create_document", TOOL_INPUT), owner="alice", session_id="chat",
                                         request_authority=authority, security_context=ToolRunSecurityContext())
    assert result["content"] == BODY and result["version"] == 1
    assert document_tools.get_active_document() == result["doc_id"]
    assert dispatched_events == [("document_created", "alice")]
    documents, versions = stored_documents(database)
    assert [row[0] for row in documents] == [result["doc_id"]]
    assert [row[1] for row in versions] == [result["doc_id"]]


@pytest.mark.parametrize(("title", "body"), [
    ("Draft", ""), ("Draft", " \n\t "), ("markdown", "python"),
    ("Draft", "  <title>literal</title></content>\n "),
])
@pytest.mark.parametrize("continued", [False, True])
async def test_structured_document_persists_exact_body(document_env, monkeypatch, title, body, continued):
    from src.agent_tools import document_tools
    from src import event_bus
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
    from src.tool_execution import execute_tool_block
    from src.tool_schemas import function_call_to_tool_block

    _, database, _, authority, _ = document_env
    events = []
    monkeypatch.setattr(document_tools, "_active_document_id", None)
    monkeypatch.setattr(event_bus, "fire_event", lambda *args: events.append(args))
    block = function_call_to_tool_block("create_document", {"title": title, "content": body})
    assert block is not None
    approval = None
    if continued:
        store = ToolApprovalStore()
        pending = store.create(
            owner="alice", session_id="chat", origin_run_id="document-turn",
            tool_name=block.tool_type, content=block.content, workspace=None,
            external_untrusted_context_seen=True,
            capabilities=capabilities_for_action(block.tool_type, block.content),
            request_authority=authority,
        )
        approval = store.consume(pending.approval_id, decision="approve_task", owner="alice", session_id="chat")
        assert approval is not None
    _, result = await execute_tool_block(block, owner="alice", session_id="chat",
                                         request_authority=authority, exact_approval=approval,
                                         security_context=ToolRunSecurityContext(
                                             external_untrusted_context_seen=continued))
    assert (result["title"], result["language"], result["content"]) == (title, "markdown", body)
    documents, versions = stored_documents(database)
    assert [(row[3], row[5], row[6]) for row in documents] == [(title, body, 1)]
    assert [(row[1], row[-1]) for row in versions] == [(result["doc_id"], body)]
    assert document_tools.get_active_document() == result["doc_id"]
    assert events == [("document_created", "alice")]


@pytest.mark.parametrize("body", ["", " \n\t ", "python"])
async def test_native_preparation_and_commit_preserve_structured_body(document_env, body):
    from src.tool_schemas import function_call_to_tool_block

    block = function_call_to_tool_block("create_document", {"title": "Draft", "content": body})
    assert block is not None
    _, database, _, _, _ = document_env
    with prepared_document(document_env, content=block.content) as prepared:
        assert prepared.draft.content == body
        assert prepared.draft.language == "markdown"
        committed = commit_document_creation(prepared)
        assert committed.preparation is prepared
    documents, versions = stored_documents(database)
    assert [row[5] for row in documents] == [body]
    assert [row[-1] for row in versions] == [body]


@pytest.mark.parametrize("raw", [
    "", " \n\t", "\nmarkdown\nbody", "<language>markdown</language><content>Body</content>",
    "<title></title><content></content>", "<title>Draft</title>",
    "<title>A</title><title>B</title><content>Body</content>",
    "<title>Draft</title><content>Unclosed", '{"title":"Draft"}',
    '{"title":"Draft","content":false}', '{"title":"Draft","title":"Other","content":""}',
])
async def test_invalid_document_leaves_no_effects(document_env, monkeypatch, raw):
    from src.agent_tools import document_tools
    from src import event_bus
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_execution import execute_tool_block
    from src.tool_types import ToolBlock

    _, database, _, authority, _ = document_env
    events = []
    monkeypatch.setattr(document_tools, "_active_document_id", "previous")
    monkeypatch.setattr(event_bus, "fire_event", lambda *args: events.append(args))
    _, result = await execute_tool_block(ToolBlock("create_document", raw), owner="alice", session_id="chat",
                                         request_authority=authority, security_context=ToolRunSecurityContext())
    assert result.get("error")
    assert stored_documents(database) == ([], [])
    assert document_tools.get_active_document() == "previous"
    assert events == []


@pytest.mark.parametrize("held", [False, True], ids=["unenrolled-effect", "durable-refusal"])
async def test_real_b3_document_dispatch_respects_the_durable_boundary(document_env, monkeypatch, held):
    from src.agent_runtime.durability.contracts import Conflict, PreparedRequestV1
    from src.agent_runtime.durability.evidence import EffectEvidence
    from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
    from src.agent_runtime.effect_log import EffectLog
    from src.agent_runtime.invocation import ExecutionInvocation
    from src.agent_runtime.invocation_holder import ExecutionInvocationHolder
    from src.agent_runtime.journal import ActionJournal
    from tests.test_canonical_execution_candidate import call, frames, run, script
    from tests.test_hv2_integration_canonical_runtime import consume, execution_events, finalize

    manager, database, ownership, authority, source = document_env
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    requested = call("new-plan", "create_document", {"title": "Plan", "language": "markdown", "content": BODY})
    rounds = [frames(requested)] if held else [frames(requested), frames(answer="Created the plan.")]
    requests = script(monkeypatch, rounds)

    if not held:
        _, events = await run({"endpoint_url": "http://inert", "model": "model",
                               "messages": [{"role": "user", "content": TURN}], "owner": "alice",
                               "session_id": "chat", "max_rounds": 2, "request_authority": authority})
        assert len(requests) == 2
        assert len([event for event in events if event.get("type") == "tool_start"]) == 1
        documents, versions = stored_documents(database)
        assert [row[-2] for row in documents] == [BODY]
        assert [row[-1] for row in versions] == [BODY]
        return

    def session_matches(connection, owner, session):
        return connection.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?", (session, owner)).fetchone() is not None

    effects = ownership.path.parent
    store = ExecutionStore(database.engine.raw_connection, settings=StorageSettings("WAL", "FULL", 100),
                           ownership=ownership, session_binding=session_matches,
                           evidence=EffectEvidence(effects), enabled=True)
    store.initialize()
    admission = store.admit(authority, "document-turn", PreparedRequestV1(source.message_id, source.content_digest, "main"))
    journal = ActionJournal(effects=EffectLog(uuid4().hex, directory=effects))
    holder = ExecutionInvocationHolder(store, admission, ExecutionInvocation(journal, authority))
    chunks = await consume(holder, messages=[{"role": "user", "content": TURN}])
    assert len(requests) == 1
    assert any("Durable resource currentness proof unavailable" in chunk for chunk in chunks)
    (state,) = holder._dispatches.values()
    assert state.task.done() and state.settled and state.action.execution_id is None
    assert state.effective is not None and state.effective.is_policy_restriction_of(authority)
    with pytest.raises(Conflict, match="unacknowledged"):
        await finalize(holder, manager)
    kinds = {kind for _, kind, _, _ in execution_events(database, holder)}
    assert "execution_blocked" in kinds
    assert not kinds & {"operation_prepared", "dispatch_granted", "result_saved", "durable_finalized"}
    assert stored_documents(database) == ([], [])
