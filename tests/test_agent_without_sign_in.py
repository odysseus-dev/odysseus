"""AUTH_ENABLED=false: nobody is signed in, and the agent acts as the local operator.

The startup sweep stores the chats and records of such an install under the
account that exists. The same calls stay refused while sign-in is on.
"""
import json
from types import SimpleNamespace

import pytest

from src.agent_runtime.authority import (
    ExactOperation, RequestAuthority, create_request_authority, restore_task_authority, seal_task_authority,
    task_operation,
)
from src.agent_runtime.canonical_history import validate_raw_history
from src.agent_runtime.owned_resources import admit_owned_operation, resolve_owned_operation
from src.agent_runtime.resources import ResourceIdentityError
from src.owner_identity import (
    DEFAULT_LOCAL_OWNER, acting_owner, is_local_operator, owns_record, record_owner_for,
)
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.helpers.database import isolated_session_database
from tests.test_canonical_execution_candidate import DONE, frames, request, run, script
from tests.test_owned_resource_identity import records  # noqa: F401


@pytest.fixture
def no_sign_in(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")


@pytest.fixture
def sign_in(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")


def test_a_missing_user_is_the_local_operator_only_without_sign_in(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert acting_owner(None) == acting_owner(" ") == DEFAULT_LOCAL_OWNER
    assert acting_owner(" Alice ") == "alice"
    assert is_local_operator(DEFAULT_LOCAL_OWNER) and not is_local_operator("alice")
    assert owns_record(DEFAULT_LOCAL_OWNER, "alice") and owns_record(DEFAULT_LOCAL_OWNER, None)
    assert not owns_record("alice", "bob") and not owns_record("alice", None)
    assert record_owner_for(DEFAULT_LOCAL_OWNER) is None and record_owner_for("alice") == "alice"

    monkeypatch.setenv("AUTH_ENABLED", "true")
    assert acting_owner(None) == ""
    # The reserved name gives nothing by itself.
    assert not is_local_operator(DEFAULT_LOCAL_OWNER)
    assert not owns_record(DEFAULT_LOCAL_OWNER, "alice") and not owns_record("", "alice")
    assert record_owner_for(DEFAULT_LOCAL_OWNER) == DEFAULT_LOCAL_OWNER


def _history(owner, *, authority, session_id="chat", message_owner=None):
    session = SimpleNamespace(id=session_id, owner=owner,
                              get_context_messages=lambda: [{"role": "user", "content": "Earlier"}])
    message = {"role": "user", "content": "Now",
               "metadata": {"owner": message_owner} if message_owner else {}}
    return validate_raw_history([message], session, authority=authority)


def test_a_chat_that_the_sweep_gave_to_an_account_goes_on(no_sign_in):
    authority = RequestAuthority.empty(owner=None, session_id="chat")
    messages = _history("alice", authority=authority, message_owner="alice")
    assert [m["content"] for m in messages] == ["Earlier", "Now"]
    # Only the owner is not compared: another chat is still another chat.
    with pytest.raises(ValueError, match="session identity mismatch"):
        _history("alice", authority=authority, session_id="another")


def test_a_named_caller_is_still_compared_without_sign_in(no_sign_in):
    authority = RequestAuthority.empty(owner="bob", session_id="chat")
    with pytest.raises(ValueError, match="owner mismatch"):
        _history("alice", authority=authority)
    with pytest.raises(ValueError, match="Message owner mismatch"):
        _history("bob", authority=authority, message_owner="alice")


@pytest.mark.parametrize("caller", [None, "", DEFAULT_LOCAL_OWNER, "bob"])
def test_history_of_another_account_stays_closed_with_sign_in(sign_in, caller):
    authority = RequestAuthority.empty(owner=caller, session_id="chat")
    with pytest.raises(ValueError, match="owner mismatch"):
        _history("alice", authority=authority)


@pytest.mark.parametrize("auth, answered", [("false", True), ("true", False)])
async def test_the_agent_answers_in_a_chat_of_the_account(monkeypatch, security_admin, auth, answered):  # noqa: F811
    from core.models import ChatMessage, Session

    monkeypatch.setenv("AUTH_ENABLED", auth)
    session = Session(id="candidate", name="fixture", endpoint_url="http://test", model="fixture",
                      owner="alice", history=[ChatMessage("user", "First"), ChatMessage("assistant", "One")])
    options = request(security_admin, "main", history_session=session,
                      messages=[{"role": "user", "content": "And now?"}])
    options.update(owner=None, request_authority=RequestAuthority.empty(
        owner=None, session_id="candidate", workspace=str(security_admin)))
    requests = script(monkeypatch, [frames(answer="Done")])
    chunks, _ = await run(options)
    assert (DONE in chunks) is answered and len(requests) == int(answered)
    if answered:
        assert {"First", "One", "And now?"} <= {m["content"] for m in requests[0][0]["messages"]}


OWNED = [
    ("manage_notes", {"action": "update", "id": "note-one", "content": "changed"}),
    ("manage_documents", {"action": "read", "document_id": "d1"}),
    ("manage_session", {"action": "rename", "session_id": "other", "value": "New"}),
]


@pytest.mark.parametrize("tool, args", OWNED)
def test_records_of_the_account_are_within_reach_without_sign_in(records, no_sign_in, tool, args):  # noqa: F811
    operation = ExactOperation.normalize(tool, json.dumps(args))
    bound = resolve_owned_operation(operation, owner=acting_owner(None), thread_id="s")
    assert bound.owner == DEFAULT_LOCAL_OWNER
    with pytest.raises(ResourceIdentityError):
        resolve_owned_operation(operation, owner="bob", thread_id="foreign")


@pytest.mark.parametrize("owner", ["", DEFAULT_LOCAL_OWNER, "bob"])
@pytest.mark.parametrize("tool, args", OWNED)
def test_records_of_the_account_stay_closed_with_sign_in(records, sign_in, owner, tool, args):  # noqa: F811
    with pytest.raises(ResourceIdentityError):
        resolve_owned_operation(ExactOperation.normalize(tool, json.dumps(args)), owner=owner, thread_id="s")


async def test_new_records_are_saved_the_way_the_panels_save_them(records, no_sign_in):  # noqa: F811
    from core.database import Note

    authority = create_request_authority("Create a note called Trip that says pack.", owner=None, session_id="s")
    operation = ExactOperation.normalize("manage_notes", json.dumps(
        {"action": "add", "title": "Trip", "content": "pack"}))
    assert authority.permits(operation) and admit_owned_operation(authority, operation).owner == DEFAULT_LOCAL_OWNER
    from src import tool_execution as execution
    from src.tool_types import ToolBlock

    _, result = await execution.execute_tool_block(
        ToolBlock("manage_notes", operation.input), owner=None, session_id="s", request_authority=authority,
        security_context=execution.NO_TOOL_SECURITY_CONTEXT)
    assert not result.get("error"), result
    with records() as db:
        # Without an owner, so that the sweep can still give it to an account.
        assert db.query(Note).filter(Note.title == "Trip").one().owner is None


@pytest.mark.parametrize("auth, offered", [("false", True), ("true", False)])
def test_approval_cards_need_a_user_only_with_sign_in(monkeypatch, auth, offered):
    monkeypatch.setenv("AUTH_ENABLED", auth)
    authority = create_request_authority(
        "Remember that I prefer tea.", owner=None, session_id="s", canonical_catalog=True,
        allow_manager_proposals=True)
    assert bool(authority.owned_scopes) is offered


def test_the_local_operator_answers_their_own_card(no_sign_in):
    store = ToolApprovalStore()
    content = json.dumps({"action": "delete", "id": "note-one"})

    def pending(owner):
        return store.create(owner=owner, session_id="s", origin_run_id="run", tool_name="manage_notes",
                            content=content, workspace=None, external_untrusted_context_seen=True,
                            capabilities=capabilities_for_action("manage_notes", content))

    card = pending(None)
    assert card.owner == DEFAULT_LOCAL_OWNER
    assert store.consume(card.approval_id, decision="approve", owner="bob", session_id="s") is None
    assert store.consume(card.approval_id, decision="approve", owner=None, session_id="other") is None
    assert store.consume(card.approval_id, decision="approve", owner=None, session_id="s") is not None


@pytest.mark.parametrize("auth, visible", [("false", {"d1", "d2", "private"}), ("true", set())])
def test_document_tools_without_a_user(monkeypatch, records, auth, visible):  # noqa: F811
    from core.database import Document
    from src.agent_tools.document_tools import _get_owned_document

    monkeypatch.setenv("AUTH_ENABLED", auth)
    with records() as db:
        assert {i for i in ("d1", "d2", "private") if _get_owned_document(db, Document, i, None)} == visible


@pytest.mark.parametrize("auth, allowed", [("false", True), ("true", False)])
def test_a_chat_and_its_file_may_be_stored_under_different_owners(monkeypatch, tmp_path, auth, allowed):
    from src.upload_handler import UploadHandler

    folder = tmp_path / "uploads"
    folder.mkdir()
    rows = {}
    for number, owner in (("a", None), ("b", "alice")):
        path = folder / (number * 32 + ".txt")
        path.write_text("text")
        rows[number] = {"id": path.name, "path": str(path), "name": "a.txt", "mime": "text/plain",
                        "owner": owner, "hash": number}
    (folder / "uploads.json").write_text(json.dumps(rows))
    handler = UploadHandler(str(tmp_path), str(folder))
    monkeypatch.setenv("AUTH_ENABLED", auth)
    # Uploaded without sign-in, sent in a chat that the sweep has claimed; and
    # a file of the account, read by the local operator.
    assert (handler.resolve_upload(rows["a"]["id"], owner="alice", allow_admin=False) is not None) is allowed
    assert (handler.resolve_upload(rows["b"]["id"], owner=None, allow_admin=False) is not None) is allowed
    assert handler.resolve_upload(rows["b"]["id"], owner="alice", allow_admin=False) is not None


@pytest.mark.parametrize("auth", ["false", "true"])
def test_an_answer_is_saved_when_the_sweep_claims_its_chat_meanwhile(monkeypatch, tmp_path, auth):
    from core.models import ChatMessage
    from routes import session_routes
    from routes.chat_helpers import accumulate_token_usage

    monkeypatch.setenv("AUTH_ENABLED", auth)
    user = "bob" if auth == "true" else None
    http = SimpleNamespace(state=SimpleNamespace(current_user=user))
    with isolated_session_database(tmp_path) as (manager, database):
        monkeypatch.setattr(session_routes, "SessionLocal", database.SessionLocal)
        monkeypatch.setattr("routes.chat_helpers.SessionLocal", database.SessionLocal)
        session = manager.create_session("chat", "Chat", "http://test", "model", owner=user)
        identity = session_routes._verify_session_owner(http, "chat")
        with database.SessionLocal() as db:
            db.get(database.Session, "chat").owner = "alice"
            db.commit()
        database.set_session_mode("chat", "agent", session_identity=identity)
        accumulate_token_usage("chat", {"output_tokens": 7}, session_identity=identity)
        saved = manager.add_stream_message(session, ChatMessage("assistant", "The answer"), identity)
        with database.SessionLocal() as db:
            row = db.get(database.Session, "chat")
            stored = (row.mode, row.total_output_tokens or 0, db.query(database.ChatMessage).count())
        if auth == "false":
            assert saved and stored == ("agent", 7, 1)
            assert session_routes._verify_session_owner(http, "chat") == identity
        else:
            # With accounts, a chat that now belongs to someone else is closed.
            assert not saved and stored == (None, 0, 0)


def test_a_deleted_and_recreated_chat_is_another_chat_without_sign_in(monkeypatch, tmp_path, no_sign_in):
    from core.models import ChatMessage
    from routes import session_routes

    http = SimpleNamespace(state=SimpleNamespace(current_user=None))
    with isolated_session_database(tmp_path) as (manager, database):
        monkeypatch.setattr(session_routes, "SessionLocal", database.SessionLocal)
        session = manager.create_session("chat", "Old", "http://test", "model", owner=None)
        identity = session_routes._verify_session_owner(http, "chat")
        manager.delete_session("chat")
        manager.create_session("chat", "New", "http://test", "model", owner=None)
        assert session_routes._verify_session_owner(http, "chat") != identity
        assert not manager.add_stream_message(session, ChatMessage("assistant", "Late"), identity)


@pytest.mark.parametrize("stored_owner", ["", DEFAULT_LOCAL_OWNER])
@pytest.mark.parametrize("task_owner", [None, "alice"])
def test_a_scheduled_task_keeps_its_permission_after_the_sweep(monkeypatch, security_admin, stored_owner, task_owner):
    """Saved by this or an earlier version, and stored under the account since."""
    monkeypatch.setenv("AUTH_ENABLED", "false")

    def stored(*task):
        snapshot = json.loads(seal_task_authority(*task, owner=None))
        text = json.dumps(snapshot).replace(f'"{DEFAULT_LOCAL_OWNER}"', json.dumps(stored_owner))
        return text, *task

    action = stored("", "action", "daily_brief")
    prompt = stored("List my notes", "llm", None)
    listing = ExactOperation.normalize("manage_notes", '{"action": "list"}')

    assert restore_task_authority(*action, owner=task_owner).permits(task_operation("action", "daily_brief", ""))
    authority = restore_task_authority(*prompt, owner=task_owner, session_id="run")
    assert authority.bound_to(owner=task_owner, session_id="run") and authority.permits(listing)
    assert [(scope.namespace, scope.owner) for scope in authority.owned_scopes] == [
        ("notes", acting_owner(task_owner))]

    # With accounts, an unnamed task gives no account any permission.
    monkeypatch.setenv("AUTH_ENABLED", "true")
    assert not restore_task_authority(*action, owner="alice").grants
    assert not restore_task_authority(*prompt, owner="alice", session_id="run").grants
