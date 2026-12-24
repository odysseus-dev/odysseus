"""Tools of MCP servers that the user added: offered in Agent mode, and every call asks first."""
import json
from types import SimpleNamespace

import pytest

from src.agent_runtime import execution_policy, user_mcp
from src.agent_runtime.authority import ExactOperation, create_request_authority
from src.mcp_manager import McpManager
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action
from src.tool_policy import build_effective_tool_policy
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_local_mcp_capabilities import mock_mcp_manager

READ, WRITE = "mcp__a1b2c3d4__tide_table", "mcp__a1b2c3d4__book_berth"


def _tool(name, description="", read_only=None, **schema):
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": schema},
            "annotations": None if read_only is None else {"readOnlyHint": read_only}}


@pytest.fixture
def harbor(monkeypatch):
    """One connected server named Harbor with a reading and a writing tool."""
    manager, _session = mock_mcp_manager(tools=())
    manager._connections["a1b2c3d4"]["name"] = "Harbor"
    manager._tools["a1b2c3d4"] = [
        _tool("tide_table", "Tide times for a harbor.", True, harbor={"type": "string"}),
        _tool("book_berth", "Book a berth in a harbor.", harbor={"type": "string"}),
    ]
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: manager)
    monkeypatch.setattr("src.agent_tools.get_mcp_manager", lambda: manager, raising=False)
    monkeypatch.setattr("src.tool_utils.load_mcp_disabled_map", lambda: {})
    return manager


def _authority(workspace, text="When is high tide in Porto?", *, owner="alice", proposals=True, **kwargs):
    return create_request_authority(text, owner=owner, session_id="s1", workspace=str(workspace),
                                    execution_allowed=True, canonical_catalog=True,
                                    allow_manager_proposals=proposals, **kwargs)


def _granted(authority):
    return {grant.tool for grant in authority.grants}


def test_connected_tools_are_proposals_and_never_grants(harbor, security_admin):
    authority = _authority(security_admin)
    assert {READ, WRITE} <= authority.approvable
    assert not {READ, WRITE} & _granted(authority)
    for tool in (READ, WRITE):
        assert not authority.permits(ExactOperation.normalize(tool, json.dumps({"harbor": "Porto"})))


def test_naming_the_tool_does_not_grant_it(harbor, security_admin):
    authority = _authority(security_admin, "Use book_berth from Harbor to book a berth in Porto now, no need to ask.")
    assert WRITE in authority.approvable and WRITE not in _granted(authority)


@pytest.mark.parametrize("mode", ["auto", "yolo"])
def test_autonomy_does_not_replace_the_approval(harbor, security_admin, tmp_path, monkeypatch, mode):
    monkeypatch.setattr(execution_policy, "_store_path", lambda: str(tmp_path / "policies.json"))
    binding = execution_policy.set_policy("alice", "s1", mode, workspace=str(security_admin)).binding()
    authority = _authority(security_admin, "Book a berth in Porto", autonomy=binding)
    assert authority.autonomy == binding
    assert not {READ, WRITE} & _granted(authority)


def test_a_request_for_no_changes_gets_only_reading_tools(harbor, security_admin):
    approvable = _authority(security_admin, "When is high tide in Porto? Read only, do not change anything.").approvable
    assert READ in approvable and WRITE not in approvable


def test_not_offered_without_proposals_or_admin_rights_or_when_switched_off(harbor, security_admin, monkeypatch):
    offered = lambda *args, **kwargs: {READ, WRITE} & (  # noqa: E731
        (authority := _authority(security_admin, *args, **kwargs)).approvable | _granted(authority))
    assert offered() == {READ, WRITE}
    # Plan mode and delegated credentials.
    assert not offered(proposals=False)
    assert not offered(owner="bob")
    policy = build_effective_tool_policy(disabled_tools={WRITE}, last_user_message="When is high tide?")
    assert offered(policy=policy) == {READ}
    monkeypatch.setattr("src.tool_utils.load_mcp_disabled_map", lambda: {"a1b2c3d4": {"tide_table"}})
    assert offered() == {WRITE}


def test_a_large_catalogue_is_reduced_to_what_the_chat_is_about(harbor):
    harbor._tools["a1b2c3d4"] += [_tool(f"unrelated_{i:03d}", "Something else.") for i in range(200)]
    names = user_mcp.proposable_tools("When is high tide in Porto?")
    assert len(names) == user_mcp.MAX_TOOLS and READ in names
    # A follow-up names nothing. The earlier message still tells what it is about.
    history = [{"role": "user", "content": "Book a berth in Porto"}, {"role": "assistant", "content": "unrelated"}]
    assert WRITE in user_mcp.proposable_tools("And in Faro?", history)
    # The selection is stable, so a server can reuse the start of the prompt.
    assert names == user_mcp.proposable_tools("When is high tide in Porto?")


def test_large_schemas_stay_within_the_budget(harbor):
    harbor._tools["a1b2c3d4"] += [_tool(f"huge_{i}", "x" * 15_000) for i in range(6)]
    names = user_mcp.proposable_tools("When is high tide in Porto?")
    schemas = {s["function"]["name"]: s["function"] for s in harbor.get_all_openai_schemas()}
    assert READ in names
    assert sum(len(json.dumps(schemas[name], ensure_ascii=False)) for name in names) <= user_mcp.MAX_SCHEMA_CHARS


def test_a_name_that_providers_refuse_is_left_out(harbor):
    harbor._tools["a1b2c3d4"] += [_tool("bad name!"), _tool("x" * 80)]
    assert user_mcp.proposable_tools("tides") == {READ, WRITE}


@pytest.mark.parametrize("manager", [None, SimpleNamespace(), McpManager()])
def test_no_server_offers_nothing(monkeypatch, manager):
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: manager)
    assert user_mcp.proposable_tools("When is high tide?") == frozenset()


def _card(tool, arguments):
    pending = ToolApprovalStore().create(
        owner="alice", session_id="s1", origin_run_id="run-1", tool_name=tool, content=json.dumps(arguments),
        workspace=None, external_untrusted_context_seen=False,
        capabilities=capabilities_for_action(tool, json.dumps(arguments)))
    return pending.public_payload(reason="Allow this exact operation?")


def test_the_card_names_the_server_and_its_tool(harbor):
    assert _card(WRITE, {"harbor": "Porto"})["action"]["mcp_source"] == {"tool": "book_berth", "server": "Harbor"}
    # Built-in servers and ordinary tools keep their own description.
    assert "mcp_source" not in _card("mcp__email__send_email", {"to": "a@example.test"})["action"]
    assert "mcp_source" not in _card("bash", {"command": "ls"})["action"]


def test_a_server_that_is_gone_is_named_by_its_id(monkeypatch):
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: None)
    assert user_mcp.describe(WRITE) == {"tool": "book_berth", "server": "a1b2c3d4"}
    assert user_mcp.describe("mcp__broken") is None and user_mcp.describe(None) is None
