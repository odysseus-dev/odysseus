"""Verify that MCP reconnect via the agent tool passes full server metadata."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

import pytest


def test_reconnect_passes_full_server_config():
    """do_manage_mcp reconnect must pass name/transport/command/args/env/url."""
    from src.agent_tools.admin_tools import do_manage_mcp

    fake_mcp = MagicMock()
    fake_mcp.disconnect_server = AsyncMock()
    fake_mcp.connect_server = AsyncMock(return_value=True)
    fake_mcp.get_server_status = MagicMock(return_value={"tool_count": 3})

    fake_srv = SimpleNamespace(
        id="srv-123",
        name="test-server",
        transport="stdio",
        command="/usr/bin/test",
        args=json.dumps(["--flag"]),
        env=json.dumps({"KEY": "val"}),
        url=None,
    )

    fake_db = MagicMock()
    fake_db.query.return_value.filter.return_value.first.return_value = fake_srv

    with patch("src.agent_tools.admin_tools.get_mcp_manager", return_value=fake_mcp), \
         patch("core.database.SessionLocal", return_value=fake_db):
        result = asyncio.run(do_manage_mcp(
            json.dumps({"action": "reconnect", "server_id": "srv-123"})
        ))

    assert result["exit_code"] == 0
    fake_mcp.connect_server.assert_called_once_with(
        server_id="srv-123",
        name="test-server",
        transport="stdio",
        command="/usr/bin/test",
        args=["--flag"],
        env={"KEY": "val"},
        url=None,
    )


@pytest.fixture
def toggle(monkeypatch):
    from src.agent_tools import admin_tools

    server = SimpleNamespace(
        id="demo", name="Calculator", transport="stdio", command="calculator",
        args='["--quiet"]', env='{"MODE": "demo"}', url=None, is_enabled=False,
    )
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = server
    manager = MagicMock()
    manager.get_server_status.return_value = {"status": "disconnected"}
    manager.connect_server = AsyncMock(return_value=True)
    manager.disconnect_server = AsyncMock()
    monkeypatch.setattr("core.database.SessionLocal", lambda: db)
    monkeypatch.setattr(admin_tools, "get_mcp_manager", lambda: manager)

    async def run(action, **extra):
        return await admin_tools.do_manage_mcp(json.dumps(dict(action=action, server_id="demo", **extra)))

    return run, manager, server, db


@pytest.mark.asyncio
async def test_enable_uses_only_saved_config_after_commit(toggle):
    run, manager, server, db = toggle

    async def connect(**kwargs):
        assert server.is_enabled
        db.commit.assert_called_once()
        db.close.assert_called_once()
        return True

    manager.connect_server.side_effect = connect
    result = await run("enable", command="ignored", args=["ignored"], env={"MODE": "ignored"})
    assert result["exit_code"] == 0
    manager.connect_server.assert_awaited_once_with(
        server_id="demo", name="Calculator", transport="stdio", command="calculator",
        args=["--quiet"], env={"MODE": "demo"}, url=None,
    )


@pytest.mark.asyncio
async def test_disable_drops_live_connection_even_with_bad_saved_args(toggle):
    run, manager, server, db = toggle
    server.is_enabled = True
    server.args = "invalid"
    result = await run("disable")
    assert result["exit_code"] == 0 and not server.is_enabled
    db.commit.assert_called_once()
    manager.disconnect_server.assert_awaited_once_with("demo")
    manager.connect_server.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["connected", "connecting", "needs_auth"])
async def test_enable_preserves_existing_connection_or_authorization(toggle, status):
    run, manager, server, _ = toggle
    server.is_enabled = True
    manager.get_server_status.return_value = {"status": status}
    result = await run("enable")
    assert result["exit_code"] == 0
    manager.connect_server.assert_not_awaited()
    manager.disconnect_server.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["needs_auth", "error"])
async def test_enable_remote_reports_pending_or_failed_connection(toggle, status):
    run, manager, server, _ = toggle
    server.transport, server.url = "http", "https://example.test/mcp"
    server.command = server.args = server.env = None
    manager.connect_server.return_value = False
    manager.get_server_status.side_effect = [
        {"status": "disconnected"}, {"status": status, "error": "private detail"},
    ]
    result = await run("enable")
    assert server.is_enabled
    manager.connect_server.assert_awaited_once_with(
        server_id="demo", name="Calculator", transport="http", command=None,
        args=[], env={}, url=server.url,
    )
    assert "private detail" not in str(result)
    if status == "needs_auth":
        assert result["exit_code"] == 0 and "authoriz" in result["response"]
    else:
        assert result["exit_code"] == 1 and "enabled" in result["error"]


@pytest.mark.asyncio
async def test_failed_commit_does_not_change_live_state(toggle):
    run, manager, _, db = toggle
    db.commit.side_effect = RuntimeError("write failed")
    with pytest.raises(RuntimeError, match="write failed"):
        await run("disable")
    db.close.assert_called_once()
    manager.disconnect_server.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("args,env", [("invalid", "{}"), ("{}", "{}"), ("[]", "[]")])
async def test_enable_rejects_invalid_saved_config_before_commit(toggle, args, env):
    run, manager, server, db = toggle
    server.args, server.env = args, env
    result = await run("enable")
    assert result["exit_code"] == 1 and not server.is_enabled
    db.commit.assert_not_called()
    manager.connect_server.assert_not_awaited()


@pytest.mark.asyncio
async def test_disable_reports_live_failure_without_exposing_details(toggle):
    run, manager, server, db = toggle
    server.is_enabled = True
    manager.disconnect_server.side_effect = RuntimeError("private detail")
    result = await run("disable")
    db.commit.assert_called_once()
    assert not server.is_enabled and result["exit_code"] == 1
    assert "disabled" in result["error"] and "private detail" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [("enable", "disable"), ("disable", "enable")])
@pytest.mark.parametrize("settings_call", [None, "first", "second"])
async def test_overlapping_toggles_finish_in_order(toggle, monkeypatch, first, second, settings_call):
    from routes.mcp import mcp_routes

    run, manager, server, db = toggle
    monkeypatch.setattr(mcp_routes, "SessionLocal", lambda: db)
    monkeypatch.setattr(mcp_routes, "require_admin", lambda request: None)
    router = mcp_routes.setup_mcp_routes(manager)
    endpoint = next(r.endpoint for r in router.routes if r.name == "toggle_server")

    async def invoke(action, order):
        if settings_call == order:
            result = await endpoint("demo", SimpleNamespace(headers={}), str(action == "enable"))
            assert result == {"id": "demo", "is_enabled": action == "enable"}
        else:
            assert (await run(action))["exit_code"] == 0

    started, resume = asyncio.Event(), asyncio.Event()
    server.is_enabled = first == "disable"
    live = {"status": "connected" if server.is_enabled else "disconnected"}
    manager.get_server_status.return_value = live

    async def change(status):
        if not started.is_set():
            started.set()
            await resume.wait()
        live["status"] = status
        return True

    async def connect(**kwargs):
        return await change("connected")

    async def disconnect(sid):
        await change("disconnected")

    manager.connect_server.side_effect = connect
    manager.disconnect_server.side_effect = disconnect
    one = asyncio.create_task(invoke(first, "first"))
    await asyncio.wait_for(started.wait(), timeout=2)
    two = asyncio.create_task(invoke(second, "second"))
    await asyncio.sleep(0)
    resume.set()
    await asyncio.gather(one, two)
    assert server.is_enabled == (second == "enable")
    assert live["status"] == ("connected" if server.is_enabled else "disconnected")


@pytest.mark.asyncio
async def test_interrupted_handshake_does_not_cancel_agent(toggle):
    run, manager, _, _ = toggle
    manager.connect_server.side_effect = asyncio.CancelledError
    result = await run("enable")
    assert result["exit_code"] == 1
    assert "interrupted" in result["error"]


@pytest.mark.asyncio
async def test_cancelling_the_agent_still_interrupts_enable(toggle):
    run, manager, _, _ = toggle
    started = asyncio.Event()

    async def connect(**kwargs):
        started.set()
        await asyncio.Event().wait()

    manager.connect_server.side_effect = connect
    task = asyncio.create_task(run("enable"))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await run("disable"))["exit_code"] == 0


@pytest.mark.asyncio
async def test_agent_cancellation_during_stdio_shutdown(toggle):
    run, manager, _, _ = toggle
    closing = asyncio.Event()

    async def disconnect(sid):
        closing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass  # The manager tolerates a cancelled stdio owner during cleanup.

    manager.disconnect_server.side_effect = disconnect
    task = asyncio.create_task(run("disable"))
    await asyncio.wait_for(closing.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_sse_toggle_owns_transport_outside_agent_and_settings(toggle, monkeypatch):
    from src.agent_tools import admin_tools
    from src.mcp_manager import McpManager

    run, _, server, _ = toggle
    server.transport, server.url = "sse", "https://example.test/sse"
    manager = McpManager()
    monkeypatch.setattr(admin_tools, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr("src.mcp_manager.check_outbound_url", lambda url: (True, ""))
    opened, closed = [], []

    async def close():
        closed.append(asyncio.current_task())

    async def connect(sid, name, url):
        opened.append(asyncio.current_task())
        manager._stacks[sid] = SimpleNamespace(aclose=close)
        manager._connections[sid] = {"name": name, "status": "connected"}
        return True

    monkeypatch.setattr(manager, "_connect_sse", connect)
    assert (await run("enable"))["exit_code"] == 0
    assert (await asyncio.create_task(run("disable")))["exit_code"] == 0
    assert opened and opened == closed
    assert opened[0] is not asyncio.current_task()
    assert opened[0].done()
    assert not manager._owner_tasks


@pytest.mark.asyncio
async def test_disable_during_background_startup_stays_disconnected(toggle, monkeypatch):
    from src import mcp_manager
    from src.agent_tools import admin_tools

    run, _, server, db = toggle
    manager = mcp_manager.McpManager()
    server.is_enabled = True
    server.transport = "http"
    db.query.return_value.filter.return_value.all.return_value = [server]
    db.get.return_value = server
    monkeypatch.setattr(mcp_manager, "SessionLocal", lambda: db)
    monkeypatch.setattr(admin_tools, "get_mcp_manager", lambda: manager)
    started, resume = asyncio.Event(), asyncio.Event()

    async def connect(server_id, **kwargs):
        started.set()
        await resume.wait()
        manager._connections[server_id] = {"status": "connected"}
        return True

    monkeypatch.setattr(manager, "connect_server", connect)
    startup = asyncio.create_task(manager.connect_all_enabled())
    await asyncio.wait_for(started.wait(), timeout=2)
    disable = asyncio.create_task(run("disable"))
    await asyncio.sleep(0)
    resume.set()
    await startup
    assert (await disable)["exit_code"] == 0
    assert not server.is_enabled
    assert manager.get_server_status(server.id)["status"] == "disconnected"
