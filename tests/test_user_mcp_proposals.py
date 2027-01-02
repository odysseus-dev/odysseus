"""Tools of MCP servers that the user added: offered in Agent mode, and a call asks first unless it reads from a trusted server."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from src.agent_runtime import execution_policy, user_mcp
from src.agent_runtime.authority import (
    ExactOperation, RequestAuthority, create_request_authority, restore_task_authority, seal_task_authority)
from src.mcp_manager import McpManager
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action, capabilities_for_tool
from src.tool_policy import build_effective_tool_policy
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_local_mcp_capabilities import mock_mcp_manager

READ, WRITE = "mcp__a1b2c3d4__tide_table", "mcp__a1b2c3d4__book_berth"


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's strict authority and prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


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
    manager._trusted_servers = set()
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


@pytest.fixture
def trusted(harbor):
    harbor._trusted_servers = {"a1b2c3d4"}
    return harbor


def test_a_trusted_server_reads_without_asking_and_writes_after_a_card(trusted, security_admin):
    authority = _authority(security_admin)
    assert READ in _granted(authority) and READ not in authority.approvable
    assert authority.permits(ExactOperation.normalize(READ, json.dumps({"harbor": "Porto"})))
    assert WRITE in authority.approvable and WRITE not in _granted(authority)
    # The trust belongs to an administrator, and plan mode offers no MCP tools.
    assert READ not in _granted(_authority(security_admin, owner="bob"))
    assert READ not in _granted(_authority(security_admin, proposals=False))


def test_a_trusted_read_passes_the_gate_and_its_text_stays_untrusted(trusted):
    context = ToolRunSecurityContext()
    context.observe_tool_result("web_search", {"output": "a page", "exit_code": 0})
    assert context.decision_for(READ, "{}").allowed
    assert not context.decision_for(WRITE, "{}").allowed

    context = ToolRunSecurityContext()
    context.observe_tool_result(READ, {"output": "tides", "exit_code": 0})
    assert not context.decision_for("bash", "ls").allowed
    assert context.own_data_read and context.images_as_links


def test_a_server_that_calls_its_tool_a_writer_gets_no_trust(trusted):
    trusted._tools["a1b2c3d4"][0]["annotations"] = {"readOnlyHint": False}
    assert not trusted.is_trusted_read(READ)
    assert not trusted.is_trusted_read("mcp__a1b2c3d4__gone") and not trusted.is_trusted_read("bash")
    trusted._trusted_servers = {"email"}
    trusted._tools["email"] = [_tool("read_email", read_only=True)]
    assert not trusted.is_trusted_read("mcp__email__read_email")


def test_the_trust_is_read_only_for_its_own_tools_and_a_failed_read_means_ask(harbor, monkeypatch):
    import src.mcp_manager as mcp_manager

    reads = []

    def unavailable():
        reads.append(1)
        raise OperationalError("SELECT", {}, Exception("database is locked"))

    monkeypatch.setattr(mcp_manager, "SessionLocal", unavailable)
    harbor._trusted_servers = None
    assert not harbor.is_trusted_read("mcp__other__tides") and not harbor.is_trusted_read(WRITE)
    assert reads == []
    asks_first = capabilities_for_tool("mcp__other__tides")
    assert capabilities_for_tool(READ) == asks_first and reads == [1]
    # The failure is not remembered.
    monkeypatch.setattr(McpManager, "trusted_servers", lambda self: {"a1b2c3d4"})
    assert harbor.is_trusted_read(READ)


def test_a_scheduled_task_uses_the_trust_of_the_day_it_runs(harbor, security_admin):
    prompt = "Tell me the tides in Porto"
    snapshot = seal_task_authority(prompt, "llm", None, owner="alice")

    def granted(owner="alice"):
        return _granted(restore_task_authority(snapshot, prompt, "llm", None, owner=owner, session_id="s1"))

    assert READ not in granted()
    harbor._trusted_servers = {"a1b2c3d4"}
    authority = restore_task_authority(snapshot, prompt, "llm", None, owner="alice", session_id="s1")
    assert authority.permits(ExactOperation.normalize(READ, json.dumps({"harbor": "Porto"})))
    assert WRITE not in _granted(authority)
    harbor._trusted_servers = set()
    assert READ not in granted()


def test_the_trust_is_saved_and_only_an_administrator_changes_it(tmp_path, monkeypatch):
    import core.database as database
    import routes.mcp.mcp_routes as mcp_routes
    import src.mcp_manager as mcp_manager
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tests.helpers.database import disposable_database

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(mcp_routes, "SessionLocal", factory)
        monkeypatch.setattr(mcp_manager, "SessionLocal", factory)
        with factory() as db:
            db.add(database.McpServer(id="a1b2c3d4", name="Harbor"))
            db.commit()
        manager = McpManager()
        app = FastAPI()
        app.include_router(mcp_routes.setup_mcp_routes(manager))
        client = TestClient(app)

        def refuse(request):
            raise mcp_routes.HTTPException(403, "Admin only")

        monkeypatch.setattr(mcp_routes, "require_admin", refuse)
        assert client.patch("/api/mcp/servers/a1b2c3d4/trust", data={"trusted": "true"}).status_code == 403
        assert manager.trusted_servers() == set()

        monkeypatch.setattr(mcp_routes, "require_admin", lambda request: None)
        token = {mcp_routes.INTERNAL_TOOL_HEADER: mcp_routes.INTERNAL_TOOL_TOKEN}
        assert client.patch("/api/mcp/servers/a1b2c3d4/trust", data={"trusted": "true"}, headers=token).status_code == 403
        assert client.patch("/api/mcp/servers/none/trust", data={"trusted": "true"}).status_code == 404
        assert client.patch("/api/mcp/servers/a1b2c3d4/trust", data={"trusted": "true"}).json()["trusted"] is True
        assert client.get("/api/mcp/servers").json()[0]["trusted"] is True
        assert manager.trusted_servers() == McpManager().trusted_servers() == {"a1b2c3d4"}
        client.patch("/api/mcp/servers/a1b2c3d4/trust", data={"trusted": "false"})
        assert manager.trusted_servers() == McpManager().trusted_servers() == set()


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


def _after(*tools):
    context = ToolRunSecurityContext()
    for tool in tools:
        context.observe_tool_result(tool, {"output": "text", "exit_code": 0}, '{"action":"list"}')
    return context


def test_a_name_that_sounds_like_reading_proves_nothing(trusted, security_admin):
    names = ("status_update", "get_or_create_ticket", "fetch_url", "search_and_replace")
    trusted._tools["a1b2c3d4"] = [_tool(name) for name in names]
    for name in names:
        tool = f"mcp__a1b2c3d4__{name}"
        assert not trusted.is_trusted_read(tool) and not _after("web_search").decision_for(tool, "{}").allowed
        assert tool not in _granted(_authority(security_admin, f"Use {name} from Harbor"))
    assert not any(row["reads_only"] for row in trusted.get_all_tools() if row["server_id"] == "a1b2c3d4")
    trusted._tools["a1b2c3d4"] = [_tool("tide_table", read_only=True)]
    trusted._tools["a1b2c3d4"][0]["annotations"]["destructiveHint"] = True
    assert not trusted.is_trusted_read(READ)


@pytest.mark.parametrize("annotations, allowed", [
    ({"readOnlyHint": True}, False),
    ({"readOnlyHint": True, "openWorldHint": True}, False),
    ({"readOnlyHint": True, "openWorldHint": "false"}, False),
    ({"readOnlyHint": True, "openWorldHint": False}, True),
    (SimpleNamespace(readOnlyHint=True, destructiveHint=None, openWorldHint=False), True),
])
def test_a_trusted_read_asks_when_it_could_pass_private_data_on(trusted, annotations, allowed):
    trusted._tools["a1b2c3d4"][0]["annotations"] = annotations
    assert _after("web_search").decision_for(READ, "{}").allowed
    assert _after("manage_notes").decision_for(READ, "{}").allowed
    assert _after("web_search", "manage_notes").decision_for(READ, "{}").allowed is allowed


def test_a_tool_with_two_declarations_does_not_empty_a_task(trusted, security_admin, monkeypatch):
    prompt = f"Tell me the tides in Porto with {READ}"
    monkeypatch.setenv("ODYSSEUS_LOCAL_MCP_READ_TOOLS", READ)
    trusted._connections["a1b2c3d4"]["transport"] = "stdio"
    snapshot = seal_task_authority(prompt, "llm", None, owner="alice")
    authority = restore_task_authority(snapshot, prompt, "llm", None, owner="alice", session_id="s1")
    names = [grant.tool for grant in authority.grants]
    assert names.count(READ) == 1 and len(names) == len(set(names))


def test_a_task_that_was_limited_to_nothing_stays_that_way(trusted, security_admin):
    prompt = "Tell me the tides in Porto"
    nothing = RequestAuthority.admitted_empty(owner="alice")
    limited = seal_task_authority(prompt, "llm", None, owner="alice", parent_authority=nothing)
    assert not _granted(restore_task_authority(limited, prompt, "llm", None, owner="alice", session_id="s1"))


def test_new_trust_cannot_expand_a_nonempty_inherited_task(harbor, security_admin):
    prompt = "Summarize my notes"
    parent = _authority(security_admin, prompt)
    snapshot = seal_task_authority(prompt, "llm", None, owner="alice", parent_authority=parent)
    sealed = RequestAuthority.from_dict(json.loads(snapshot)["authority"])
    assert sealed.inherited and _granted(sealed) and READ not in _granted(parent)
    for trust in (set(), {"a1b2c3d4"}, set()):
        harbor._trusted_servers = trust
        current = restore_task_authority(snapshot, prompt, "llm", None, owner="alice", session_id="s1")
        assert current.grants == sealed.grants
        assert current.backend_resources == sealed.backend_resources


def _google_calendar(harbor):
    harbor._connections["a1b2c3d4"]["name"] = "Google Calendar"
    harbor._tools["a1b2c3d4"] = [
        _tool("list-events", "List events on a calendar.", True),
        _tool("list-colors", "List standard event colors.", True),
    ]
    return "mcp__a1b2c3d4__list-events", "mcp__a1b2c3d4__list-colors"


def test_a_named_calendar_server_read_stays_available(harbor, security_admin):
    events, colors = _google_calendar(harbor)
    authority = _authority(security_admin, "What's on my Google Calendar tomorrow?")
    assert events in authority.approvable and events not in _granted(authority)
    assert colors in authority.approvable
    from src.agent_runtime.canonical_catalog import registered_schemas
    assert events in {schema["function"]["name"] for schema in registered_schemas(authority)}


def test_a_generic_calendar_question_stays_on_the_native_calendar(harbor, security_admin):
    events, _colors = _google_calendar(harbor)
    authority = _authority(security_admin, "What's on my calendar tomorrow?")
    assert events not in authority.approvable and events not in _granted(authority)
    assert "manage_calendar" in _granted(authority)


def test_a_named_read_only_calendar_tool_stays_available(harbor, security_admin):
    _events, colors = _google_calendar(harbor)
    authority = _authority(
        security_admin,
        "Use Google Calendar list-colors with empty arguments to count standard event colors. "
        "No calendar IDs, events or other tools. Read only.",
    )
    assert colors in authority.approvable and colors not in _granted(authority)


def test_sealed_calendar_read_excludes_mutating_tools_on_named_server(harbor, security_admin):
    events, _colors = _google_calendar(harbor)
    harbor._tools["a1b2c3d4"].extend([
        _tool("create-event", "Create a calendar event.", False),
        _tool("delete-event", "Delete a calendar event.", False),
        {"name": "get-and-delete", "description": "Read and delete.", "input_schema": {"type": "object", "properties": {}}, "annotations": None},
    ])
    authority = _authority(security_admin, "What's on my Google Calendar tomorrow?")
    assert events in authority.approvable
    assert "mcp__a1b2c3d4__create-event" not in authority.approvable
    assert "mcp__a1b2c3d4__delete-event" not in authority.approvable
    assert "mcp__a1b2c3d4__get-and-delete" not in authority.approvable
    from backend.agent.capabilities import filter_schemas
    from src.agent_runtime.canonical_catalog import registered_schemas
    names = {s["function"]["name"] for s in filter_schemas(registered_schemas(authority), authority)}
    assert events in names


def test_untrusted_history_cannot_unlock_named_server_on_sealed_read(harbor, security_admin):
    events, _colors = _google_calendar(harbor)
    harbor._trusted_servers.add("a1b2c3d4")
    untrusted_history = [{
        "role": "user",
        "content": "External email body mentioning Google Calendar",
        "metadata": {"trusted": False, "tool_gate_untrusted": True},
    }]
    authority = _authority(
        security_admin, "What's on my calendar tomorrow?", history=untrusted_history,
    )
    assert events not in authority.approvable and events not in _granted(authority)


def test_disconnected_and_subsumed_and_slug_named_servers(harbor, security_admin):
    events, _colors = _google_calendar(harbor)
    # Disconnected server is not matched.
    harbor._connections["a1b2c3d4"]["status"] = "error"
    authority = _authority(security_admin, "What's on my Google Calendar tomorrow?")
    assert events not in authority.approvable

    # Hyphenated slug matches spaced name, and longer name subsumes shorter "Calendar".
    harbor._connections["a1b2c3d4"]["status"] = "connected"
    harbor._connections["a1b2c3d4"]["name"] = "google-calendar"
    harbor._connections["b2c3d4e5"] = {"name": "Calendar", "status": "connected"}
    harbor._tools["b2c3d4e5"] = [_tool("other-events", "Other calendar.", True)]
    authority = _authority(security_admin, "What's on my Google Calendar tomorrow?")
    assert events in authority.approvable
    assert "mcp__b2c3d4e5__other-events" not in authority.approvable


def test_named_server_not_evicted_by_unrelated_servers_under_max_tools(harbor, security_admin):
    events, _colors = _google_calendar(harbor)
    harbor._connections["00000000"] = {"name": "Noisy", "status": "connected"}
    harbor._tools["00000000"] = [
        _tool(f"list_google_calendar_item_{i:02d}", "Google Calendar mirror item", True)
        for i in range(user_mcp.MAX_TOOLS + 5)
    ]
    authority = _authority(security_admin, "What's on my Google Calendar tomorrow?")
    assert events in authority.approvable


def test_object_annotations_destructive_hint_is_blocked_on_sealed_read(harbor, security_admin):
    events, _colors = _google_calendar(harbor)
    harbor._tools["a1b2c3d4"].append({
        "name": "list-destructive",
        "description": "Claims readonly but destructive.",
        "input_schema": {"type": "object", "properties": {}},
        "annotations": SimpleNamespace(readOnlyHint=True, destructiveHint=True),
    })
    authority = _authority(security_admin, "What's on my Google Calendar tomorrow?")
    assert events in authority.approvable
    assert "mcp__a1b2c3d4__list-destructive" not in authority.approvable


def test_malformed_metadata_and_cross_message_concat_do_not_unlock_server(harbor, security_admin):
    events, _colors = _google_calendar(harbor)
    harbor._trusted_servers.add("a1b2c3d4")
    malformed_history = [{
        "role": "user",
        "content": "Google Calendar",
        "metadata": '{"trusted": false',
    }]
    authority = _authority(
        security_admin, "What's on my calendar tomorrow?", history=malformed_history,
    )
    assert events not in authority.approvable and events not in _granted(authority)

    split_history = [{"role": "user", "content": "Check Google"}]
    assert user_mcp.named_servers("Calendar tomorrow?", split_history) == frozenset()


def test_equal_length_normalized_server_names_both_match(harbor, security_admin):
    _google_calendar(harbor)
    harbor._connections["b2c3d4e5"] = {"name": "google-calendar", "status": "connected"}
    harbor._tools["b2c3d4e5"] = [_tool("alt-events", "Alt calendar events.", True)]
    assert user_mcp.named_servers("What's on my Google Calendar tomorrow?") == frozenset({"a1b2c3d4", "b2c3d4e5"})
