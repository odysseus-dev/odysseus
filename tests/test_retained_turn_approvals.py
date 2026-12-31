"""Approval decisions on the next turn, including after a change of history format."""
import json
from types import SimpleNamespace

import pytest

from backend.agent.capabilities import approval_eligible
from backend.agent.compact_history import conversation, replayed_history_gate_messages
from core.models import ChatMessage
from src import context_compactor
from src.agent_runtime import execution_policy
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_history import project_tool_history
from tests import approval_security_helpers
from tests import test_user_mcp_proposals as mcp
from tests.test_compact_history_provenance import _call, _gate_after, _result, _stored_turn
from tests.test_manager_change_proposals import _authority, _operation

security_admin = approval_security_helpers.security_admin
harbor = mcp.harbor
trusted = mcp.trusted

PDF = ("pdf_extract", json.dumps({"url": "https://example.test/report.pdf", "query": "total"}))
PAGE = ("private_browser", json.dumps({"action": "open", "url": "https://example.test/"}))


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's authority and prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def _saved(*tools):
    # Persisted primary-engine turns have the tool names but no native call IDs.
    events = [{"round": i, "tool": tool, "command": '{"action":"list"}', "output": "text", "exit_code": 0}
              for i, tool in enumerate(tools, 1)]
    return [{"role": "user", "content": "Look this up."},
            {"role": "assistant", "content": "Done.", "metadata": {"tool_events": events}}]


@pytest.fixture(params=["saved", "engine-switch", "compacted"])
def next_turn(request):
    history = _saved("web_search", "manage_notes")
    if request.param == "saved":
        projected = project_tool_history(history)
        assert any(row.get("metadata", {}).get("source") == "prior tool results" for row in projected)
        return _gate_after(projected)
    if request.param == "compacted":
        history = _stored_turn("Look this up.", [
            _call("search", "web_search", {"query": "tides"}), _result("search", "text " * 1600),
            _call("notes", "manage_notes", {"action": "list"}), _result("notes", "notes"),
        ])
    messages = conversation(SimpleNamespace(history=history), [{"role": "user", "content": "Next."}])
    # The compact engine sees only the final prose, never the original results.
    assert [row["role"] for row in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == "Done."
    return _gate_after(replayed_history_gate_messages(messages))


@pytest.mark.parametrize("tool", [
    "manage_calendar", "manage_research", "search_chats", "manage_documents", "manage_contact", "tail_serve_output",
])
def test_personal_tools_can_return_outside_text_before_a_note_read(tool):
    live = ToolRunSecurityContext()
    live.observe_tool_result(tool, {"output": "text", "exit_code": 0}, '{"action":"list"}')
    for gate in (live, _gate_after(project_tool_history(_saved(tool)))):
        assert gate.images_as_links
        gate.observe_tool_result("manage_notes", {"output": "notes", "exit_code": 0}, '{"action":"list"}')
        assert not gate.decision_for(*PDF).allowed


def test_replay_preserves_the_order_of_search_and_private_read(next_turn):
    assert not next_turn.decision_for(*PAGE).allowed
    assert not next_turn.decision_for(*PDF).allowed
    assert next_turn.own_data_read and next_turn.images_as_links
    assert next_turn.decision_for("web_search", '{"query":"weather"}').allowed


async def test_summary_without_tool_names_retains_the_private_read(monkeypatch):
    async def summarize(*args, **kwargs):
        return "A summary about tides."

    monkeypatch.setattr(context_compactor, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(context_compactor, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(context_compactor, "llm_call_async", summarize)
    rows = _saved("web_search", "manage_notes") + [
        {"role": "user", "content": "Next."}, {"role": "assistant", "content": "Recent."},
    ]
    session = SimpleNamespace(history=[ChatMessage(**row) for row in rows])
    compacted, _, changed = await context_compactor.maybe_compact(
        session, "http://test", "test", rows, context_length=1, persist=False, compaction_state={})
    assert changed
    summary = next(row for row in compacted if "tides" in row["content"])
    assert summary["metadata"]["source"] == "compacted tool context"
    gate = _gate_after([summary])
    assert gate.own_data_read and not gate.decision_for(*PAGE).allowed
    assert not gate.decision_for(*PDF).allowed


def test_trusted_read_needs_a_closed_world_declaration_after_replay(next_turn, trusted):
    tool = trusted._tools["a1b2c3d4"][0]
    assert trusted.is_trusted_read(mcp.READ)
    for hints in ({}, {"openWorldHint": True}, {"openWorldHint": "false"}):
        tool["annotations"] = {"readOnlyHint": True, **hints}
        assert not next_turn.decision_for(mcp.READ, "{}").allowed
    tool["annotations"] = {"readOnlyHint": True, "openWorldHint": False}
    assert next_turn.decision_for(mcp.READ, "{}").allowed


@pytest.mark.parametrize("tool, arguments", [
    ("manage_contact", {"action": "add", "name": "Alice", "email": "alice@example.test"}),
    ("manage_calendar", {"action": "update_event", "uid": "1", "summary": "Meeting"}),
    ("manage_tasks", {"action": "pause", "task_id": "1"}),
])
def test_yolo_keeps_unrequested_changes_as_proposals(next_turn, security_admin, monkeypatch, tmp_path,
                                                     tool, arguments):
    monkeypatch.setattr(execution_policy, "_store_path", lambda: str(tmp_path / "policies.json"))
    workspace = str(security_admin)
    yolo = execution_policy.set_policy("alice", "chat", "yolo", workspace=workspace).binding()
    authority = _authority("Search for harbour news and summarize it.", workspace=workspace, autonomy=yolo)
    operation = _operation(tool, arguments)
    assert authority.autonomy == yolo
    assert authority.permits(_operation("manage_notes", {"action": "add", "title": "Tides"}))
    assert not authority.permits(operation)
    assert approval_eligible(authority, operation, security=next_turn)


@pytest.mark.parametrize("tools, allowed", [
    (("web_search",), True), (("manage_notes",), True),
    (("web_search", "manage_notes"), False),
    # One result can hold an invitation and a private event.
    (("manage_calendar",), False),
    # The order does not matter: what a page asked for can follow the note.
    (("manage_notes", "web_search"), False),
    # What the server returned counts as both, in this message and in later ones.
    ((mcp.READ,), False),
])
def test_a_trusted_read_asks_once_private_data_meets_outside_text(trusted, tools, allowed):
    live = ToolRunSecurityContext()
    for tool in tools:
        live.observe_tool_result(tool, {"output": "text", "exit_code": 0}, '{"action":"list"}')
    saved = _gate_after(project_tool_history(_saved(*tools)))
    switched = _gate_after(replayed_history_gate_messages(
        conversation(SimpleNamespace(history=_saved(*tools)), [{"role": "user", "content": "Next."}])))
    inherited = ToolRunSecurityContext(external_untrusted_context_seen=True, inherited_sources=tools)
    for gate in (live, saved, switched, inherited):
        assert gate.decision_for(mcp.READ, "{}").allowed is allowed

    trusted._tools["a1b2c3d4"][0]["annotations"] = {"readOnlyHint": True, "openWorldHint": False}
    for gate in (live, saved, switched, inherited):
        assert gate.decision_for(mcp.READ, "{}").allowed
