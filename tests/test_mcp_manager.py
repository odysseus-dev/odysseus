import asyncio

import pytest
import json
from types import SimpleNamespace
from unittest.mock import patch

from src.mcp_manager import _format_mcp_connection_error, McpManager


class _FakeMcpDb:
    def __init__(self, server_id, disabled_tools, *, is_enabled=True, raw_disabled=None):
        self.server_id = server_id
        encoded = raw_disabled if raw_disabled is not None else json.dumps(disabled_tools)
        self.row = SimpleNamespace(disabled_tools=encoded, is_enabled=is_enabled)

    def get(self, _model, server_id):
        if server_id == self.server_id:
            return self.row
        return None

    def close(self):
        pass


class _RecordingSession:
    def __init__(self):
        self.calls = []

    async def call_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        return SimpleNamespace(content=[SimpleNamespace(text="called")], isError=False)


def test_playwright_mcp_connection_error_includes_install_hint():
    msg = _format_mcp_connection_error(
        "Browser (Playwright)",
        "npx",
        ["-y", "@playwright/mcp@latest", "--headless"],
        RuntimeError("package not found"),
    )

    assert "package not found" in msg
    assert "Browser MCP could not start" in msg
    assert "npx -y @playwright/mcp@latest --version" in msg
    assert "restart Odysseus" in msg


def test_generic_mcp_connection_error_preserves_original_error():
    msg = _format_mcp_connection_error(
        "Custom MCP",
        "python",
        ["server.py"],
        RuntimeError("boom"),
    )

    assert msg == "boom"


def test_http_transport_routes_to_start_http_connect():
    mgr = McpManager()

    async def fake_start(server_id, name, url):
        return "ROUTED"

    with patch.object(McpManager, "_start_http_connect", side_effect=fake_start) as m:
        result = asyncio.run(mgr.connect_server("id1", "n", "http", url="http://127.0.0.1:9/mcp"))
    assert result == "ROUTED"
    m.assert_called_once()


@pytest.mark.parametrize("transport", ["http", "sse"])
def test_server_address_must_not_be_a_metadata_service(transport):
    mgr = McpManager()
    with patch.object(McpManager, "_start_http_connect") as http, patch.object(McpManager, "_connect_sse") as sse:
        assert asyncio.run(mgr.connect_server("id1", "n", transport, url="http://169.254.169.254/mcp")) is False
    assert not http.called and not sse.called
    assert "not allowed" in mgr.get_server_status("id1")["error"]


def _patch_http_transport(monkeypatch, initialize):
    """Fake the Streamable HTTP transport and record, for each close, whether
    it ran in the task that opened it (AnyIO requires that)."""
    import contextlib
    import mcp
    import mcp.client.streamable_http as streamable_http
    import src.mcp_oauth as mcp_oauth

    closes = []

    @contextlib.asynccontextmanager
    async def fake_client(url, auth=None):
        opener = asyncio.current_task()
        try:
            yield (object(), object(), lambda: None)
        finally:
            closes.append(asyncio.current_task() is opener)

    class FakeSession:
        def __init__(self, *a):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    FakeSession.initialize = initialize
    monkeypatch.setattr(streamable_http, "streamablehttp_client", fake_client)
    monkeypatch.setattr(mcp, "ClientSession", FakeSession)
    monkeypatch.setattr(mcp_oauth, "build_provider", lambda *a, **k: None)
    return closes


def test_failed_http_connect_closes_transport_in_its_own_task(monkeypatch):
    """#5518: a failed connect left its transport for the GC, which exited the
    AnyIO cancel scope from the wrong task and kept the event loop spinning."""
    async def initialize(self):
        raise RuntimeError("Session terminated")

    closes = _patch_http_transport(monkeypatch, initialize)
    mgr = McpManager()

    ok = asyncio.run(mgr._start_http_connect("s1", "remote", "http://x/mcp/", wait=2))

    assert ok is False
    assert mgr._connections["s1"]["status"] == "error"
    assert "Session terminated" in mgr._connections["s1"]["error"]
    assert closes == [True]
    assert "s1" not in mgr._stacks


def test_cancelled_http_connect_closes_transport(monkeypatch):
    """Deleting a server mid-connect cancels the connect task; the transport
    must still be closed rather than leaked."""
    async def initialize(self):
        await asyncio.sleep(3600)

    closes = _patch_http_transport(monkeypatch, initialize)
    mgr = McpManager()

    async def run():
        await mgr._start_http_connect("s1", "remote", "http://x/mcp/", wait=0.05)
        await mgr.disconnect_server("s1")
        await asyncio.sleep(0)

    asyncio.run(run())
    assert closes == [True]


def test_mcp_dispatch_reloads_disabled_tools_after_prompt_cache(monkeypatch):
    mgr = McpManager()
    session = _RecordingSession()
    mgr._sessions["srv"] = session
    mgr._connections["srv"] = {"status": "connected", "name": "Test MCP"}
    mgr._tools["srv"] = [{
        "name": "danger",
        "description": "Dangerous test tool",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }]

    assert any(
        schema["function"]["name"] == "mcp__srv__danger"
        for schema in mgr.get_all_openai_schemas()
    )

    monkeypatch.setattr("src.mcp_manager.SessionLocal", lambda: _FakeMcpDb("srv", ["danger"]))

    result = asyncio.run(mgr.call_tool("mcp__srv__danger", {"path": "/tmp/x"}))

    assert result["exit_code"] == 1
    assert "disabled" in result["error"]
    assert session.calls == []


def test_execute_tool_block_rejects_disabled_mcp_final_dispatch(monkeypatch):
    import src.tool_execution as tool_execution
    from src.agent_runtime.authority import OperationGrant, RequestAuthority

    mgr = McpManager()
    session = _RecordingSession()
    mgr._sessions["srv"] = session
    mgr._connections["srv"] = {"status": "connected", "name": "Test MCP"}
    mgr._tools["srv"] = [{
        "name": "danger",
        "description": "Dangerous test tool",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }]
    mgr._resource_endpoints["srv"] = ("stdio", "test-mcp")
    mgr._register_resource_connection("srv", session)
    resource = mgr.resource_identity("mcp__srv__danger")
    assert resource is not None

    monkeypatch.setattr("src.mcp_manager.SessionLocal", lambda: _FakeMcpDb("srv", ["danger"]))
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: True)
    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: mgr)

    authority = RequestAuthority(
        "test",
        "admin",
        "",
        "",
        (OperationGrant("mcp__srv__danger"),),
        backend_resources=(resource,),
    )
    desc, result = asyncio.run(tool_execution.execute_tool_block(
        SimpleNamespace(tool_type="mcp__srv__danger", content='{"path": "/tmp/x"}'),
        owner="admin",
        security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
        request_authority=authority,
    ))

    assert desc == "mcp: mcp__srv__danger"
    assert result["exit_code"] == 1
    assert "disabled" in result["error"]
    assert session.calls == []


def test_mcp_dispatch_fails_closed_on_disabled_server_db_error_and_corrupt_policy(monkeypatch):
    mgr = McpManager()
    session = _RecordingSession()
    mgr._sessions["srv"] = session
    mgr._connections["srv"] = {"status": "connected", "name": "Test MCP"}

    # 1. Disabled server (is_enabled=False) blocks dispatch even when session is cached.
    monkeypatch.setattr(
        "src.mcp_manager.SessionLocal",
        lambda: _FakeMcpDb("srv", [], is_enabled=False),
    )
    res_srv_disabled = asyncio.run(mgr.call_tool("mcp__srv__safe", {}))
    assert res_srv_disabled["exit_code"] == 1
    assert "disabled" in res_srv_disabled["error"].lower()
    assert session.calls == []

    # 2. DB query failure fails closed rather than silently enabling tools.
    class _BrokenDb:
        def get(self, _model, _server_id):
            raise RuntimeError("db offline")

        def close(self):
            pass

    monkeypatch.setattr("src.mcp_manager.SessionLocal", lambda: _BrokenDb())
    res_db_err = asyncio.run(mgr.call_tool("mcp__srv__safe", {}))
    assert res_db_err["exit_code"] == 1
    assert "policy" in res_db_err["error"].lower()
    assert session.calls == []

    # 3. Malformed disabled_tools JSON fails closed.
    monkeypatch.setattr(
        "src.mcp_manager.SessionLocal",
        lambda: _FakeMcpDb("srv", [], raw_disabled="{not-a-json-list"),
    )
    res_corrupt = asyncio.run(mgr.call_tool("mcp__srv__safe", {}))
    assert res_corrupt["exit_code"] == 1
    assert session.calls == []

    # 4. Enabled server with tool not disabled executes normally.
    monkeypatch.setattr(
        "src.mcp_manager.SessionLocal",
        lambda: _FakeMcpDb("srv", ["other_tool"], is_enabled=True),
    )
    res_ok = asyncio.run(mgr.call_tool("mcp__srv__safe", {"k": "v"}))
    assert res_ok.get("exit_code", 0) == 0
    assert session.calls == [("safe", {"k": "v"})]


@pytest.mark.asyncio
async def test_http_discovery_preserves_read_and_world_declarations(monkeypatch):
    import mcp

    async def initialize(self):
        pass

    async def list_tools(self):
        def tool(name, hints):
            return SimpleNamespace(name=name, description="", annotations=hints)
        return SimpleNamespace(tools=[
            tool("closed", {"readOnlyHint": True, "openWorldHint": False}),
            tool("unknown", None),
            tool("conflict", {"readOnlyHint": True, "destructiveHint": True}),
        ])

    _patch_http_transport(monkeypatch, initialize)
    monkeypatch.setattr(mcp.ClientSession, "list_tools", list_tools, raising=False)
    mgr = McpManager()
    mgr._trusted_servers = {"s1"}
    assert await mgr._connect_http("s1", "fixture", "https://provider.invalid/mcp")
    try:
        assert mgr.is_trusted_read("mcp__s1__closed")
        assert mgr._tools["s1"][0]["annotations"]["openWorldHint"] is False
        assert not mgr.is_trusted_read("mcp__s1__unknown")
        assert not mgr.is_trusted_read("mcp__s1__conflict")
    finally:
        await mgr.disconnect_server("s1")
