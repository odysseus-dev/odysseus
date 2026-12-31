"""A new message is not an answer to a waiting approval card.

It gives no permission, and it does not lift what applied to the run that asked.
The card names the text that its run had seen, because the chat does not always
hold that text any more: the turn can be deleted or was never stored.
"""
import pytest
from fastapi import HTTPException

from core.models import ChatMessage, Session
from src.prompt_security import untrusted_context_message
from src.tool_approvals import ToolApprovalStore, tool_approval_store
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_history import project_tool_history
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import call, candidate, frames, run, script  # noqa: F401
from tests.test_canonical_execution_candidate import request as engine_request
from tests.test_canonical_external_context_gate import _offer, tools  # noqa: F401
from tests.test_foreground_model_routing import _chat_stream_endpoint, _RouteRequest
from tests.test_tool_approvals import _pending
from tests.test_tool_history_gate_scope import _event
from tests.test_trust_order_after_trimming import gates  # noqa: F401

PAGE = "web page: https://news.example/a"


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's prompt-injection gate and authority assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def _address_allowed_after_a_note(gate):
    gate.observe_tool_result("manage_notes", {"output": "text", "exit_code": 0}, '{"action": "list"}')
    return gate.decision_for("youtube_tool").allowed


# --- the gate ----------------------------------------------------------------------


@pytest.mark.parametrize("inherited, allowed", [
    ((PAGE,), False),
    ((), False),  # not known counts as outside text
    (("create_document",), True),  # the run that asked had only seen its own text
    (("active editor document",), True),
])
def test_inherited_text_still_counts_when_the_chat_has_other_sources(inherited, allowed):
    gate = ToolRunSecurityContext(external_untrusted_context_seen=True, inherited_sources=inherited)
    gate.observe_messages([untrusted_context_message("tool result: create_document", "text")])
    assert _address_allowed_after_a_note(gate) is allowed
    assert not gate.decision_for("write_file").allowed


@pytest.mark.parametrize("inherited, allowed", [((PAGE,), False), (("active editor document",), True)])
def test_an_open_document_does_not_hide_inherited_text(inherited, allowed):
    """With only an open document in a run every read is allowed, also of passwords."""
    gate = ToolRunSecurityContext(external_untrusted_context_seen=True, inherited_sources=inherited)
    gate.observe_messages([untrusted_context_message("active editor document", "text")])
    assert gate.decision_for("vault_get").allowed is allowed


@pytest.mark.parametrize("other", ["tool result: create_document", "active editor document"])
@pytest.mark.parametrize("wrapper", [
    {"source": "web search results"}, {"source": "AGENTS.md", "provenance_origin": "external"}])
def test_a_stored_message_without_the_marker_counts_as_outside_text(wrapper, other):
    gate = ToolRunSecurityContext()
    gate.observe_messages([{"role": "user", "content": "text", "metadata": {"trusted": False, **wrapper}},
                           untrusted_context_message(other, "text")])
    assert gate.external_origin_seen and not gate.decision_for("vault_get").allowed
    assert not _address_allowed_after_a_note(gate)


# --- the engine: one run asks, the next one inherits ---------------------------------


def _chat_run(workspace, entry):
    # The shared request is an unattended terminal run, which never asks for its workspace tools.
    return _offer({**engine_request(workspace, entry), "client_runtime_context": {}}, "bash")


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("source, allowed", [(PAGE, False), ("tool result: create_document", True)])
async def test_the_next_message_keeps_what_applied_to_the_run_that_asked(
        monkeypatch, security_admin, gates, tools, entry, source, allowed):  # noqa: F811
    options = _chat_run(security_admin, entry)
    options["messages"] = [untrusted_context_message(source, "text"), *options["messages"]]
    script(monkeypatch, [frames(call("b", "bash", {"command": "printf ok"}))])
    _, events = await run(options, entry)
    card, = [event["data"] for event in events if event.get("type") == "ask_user"]

    taint, external_origin, sources = tool_approval_store.retire_for_session_with_sources(
        owner="alice", session_id=options["session_id"])
    assert tool_approval_store.peek(card["approval_id"]) is None

    # The turn with the card is gone. An earlier turn holds only the user's own text.
    history = [ChatMessage("user", "earlier"), ChatMessage("assistant", "answer", metadata={
        "tool_events": [_event("create_document", {"content": "x"}, 0)]}), ChatMessage("user", "next")]
    session = Session(options["session_id"], "chat", "http://test", "lifecycle-test", history=history)
    script(monkeypatch, [frames(answer="Answered.")])
    options = _chat_run(security_admin, entry)
    options.update(messages=project_tool_history(session.get_context_messages()), history_session=session,
                   messages_hold_history=True, external_untrusted_context_seen=taint,
                   external_origin_seen=external_origin, inherited_sources=sources)
    gates.clear()
    await run(options, entry)
    gate, = gates
    assert not tools  # nothing ran without permission
    assert not gate.decision_for("bash", '{"command": "printf ok"}').allowed
    assert _address_allowed_after_a_note(gate) is allowed


# --- the store -----------------------------------------------------------------------


def test_the_names_are_part_of_what_the_card_seals():
    store = ToolApprovalStore()
    pending = _pending(store, external_sources=[PAGE])
    grant = store.consume(pending.approval_id, decision="approve", owner="alice", session_id="session-1")
    action = {"owner": "alice", "session_id": "session-1", "tool_name": "bash", "content": "printf exact",
              "workspace": None}
    assert grant.matches(**action)
    object.__setattr__(grant.pending, "external_sources", ("create_document",))
    assert not grant.matches(**action)
    assert PAGE not in str(pending.public_payload())


def test_retiring_a_card_returns_its_names_once_and_only_to_its_owner():
    store = ToolApprovalStore()
    chat = {"owner": "alice", "session_id": "session-1"}
    _pending(store, external_sources=[PAGE, "manage_notes"])
    assert store.retire_for_session_with_sources(owner="bob", session_id="session-1") == (False, False, ())
    assert store.retire_for_session_with_sources(**chat) == (True, True, (PAGE, "manage_notes"))
    assert store.retire_for_session_with_sources(**chat) == (False, False, ())
    _pending(store, external_untrusted_context_seen=False, external_sources=[PAGE])
    assert store.retire_for_session_with_sources(**chat) == (False, False, ())


def test_a_card_without_names_counts_as_outside_text():
    store = ToolApprovalStore()
    _pending(store)
    taint, _, sources = store.retire_for_session_with_sources(owner="alice", session_id="session-1")
    gate = ToolRunSecurityContext(external_untrusted_context_seen=taint, inherited_sources=sources)
    gate.observe_messages([untrusted_context_message("tool result: create_document", "text")])
    assert not _address_allowed_after_a_note(gate)


# --- the chat route --------------------------------------------------------------------


@pytest.fixture
def chat(monkeypatch):
    """Send one message to a chat with a waiting card. Returns what the engine was started with."""
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", {})
    started = []

    async def engine(*_args, **options):
        started.append(options)
        yield 'data: {"delta": "done"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", engine)
    content = '{"content": "replacement"}'
    pending = tool_approval_store.create(
        owner="alice", session_id="session-1", origin_run_id="run-1", tool_name="update_document", content=content,
        workspace=None, external_untrusted_context_seen=True, external_sources=[PAGE],
        capabilities=capabilities_for_action("update_document", content))

    async def send(decision=None):
        request = _RouteRequest("agent")
        if decision:
            request._form.update(tool_approval_id=pending.approval_id, tool_approval_decision=decision,
                                 compare_mode="false")
        async for _ in (await endpoint(request)).body_iterator:
            pass
        return started.pop() if started else None

    yield send
    tool_approval_store.retire_for_session(owner="alice", session_id="session-1")


async def test_a_new_message_gives_no_permission_and_keeps_the_restrictions(chat):
    options = await chat()
    assert options["exact_approval"] is None
    assert options["external_untrusted_context_seen"] and options["inherited_sources"] == (PAGE,)
    with pytest.raises(HTTPException) as refused:
        await chat("approve")
    assert refused.value.status_code == 409
    # The card is gone, and the message after that starts without an inherited state.
    assert not (await chat())["external_untrusted_context_seen"]


async def test_an_approval_runs_the_sealed_action_under_the_same_restrictions(chat):
    options = await chat("approve")
    assert options["exact_approval"].pending.tool_name == "update_document"
    assert options["external_untrusted_context_seen"] and options["inherited_sources"] == (PAGE,)
    with pytest.raises(HTTPException) as refused:
        await chat("approve")
    assert refused.value.status_code == 409


async def test_a_denied_card_starts_nothing(chat):
    assert await chat("deny") is None
    with pytest.raises(HTTPException):
        await chat("approve")


def test_unnamed_inherited_sources_arm_private_read_after_outside():
    gate = ToolRunSecurityContext(
        external_untrusted_context_seen=True,
        inherited_sources=("prior tool results",),
    )
    assert gate.own_data_read is True
    assert gate.private_read_after_outside is True
    assert not gate.decision_for("youtube_tool").allowed


def test_pending_approval_seals_private_read_after_outside():
    store = ToolApprovalStore()
    pending = _pending(
        store,
        external_sources=[PAGE, "tool result: manage_notes"],
        private_read_after_outside=True,
    )
    assert pending.private_read_after_outside is True
    taint, origin, sources, priv = store.retire_for_session_with_provenance(
        owner="alice", session_id="session-1"
    )
    assert taint is True
    assert origin is True
    assert priv is True
    assert PAGE in sources


async def test_retired_card_propagates_private_read_after_outside_to_route(chat):
    options = await chat()
    assert options["external_untrusted_context_seen"] is True
    assert "own_data_read" in options
