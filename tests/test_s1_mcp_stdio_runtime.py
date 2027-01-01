"""Actual stdio transport and owner-context checks using disposable local state."""
import asyncio
import json
import socket
import sys
import textwrap

import pytest

from src.mcp_manager import McpManager


@pytest.mark.asyncio
async def test_custom_stdio_child_does_not_inherit_builtin_service_configuration(monkeypatch, tmp_path):
    keys = (
        "DATABASE_URL", "ODYSSEUS_DATA_DIR", "ODYSSEUS_MCP_MEMORY_OWNER",
        "IMAP_PASSWORD", "EMBEDDING_API_KEY", "HTTP_PROXY", "https_proxy",
        "NODE_OPTIONS", "PYTHONPATH", "LD_PRELOAD", "NODE_TLS_REJECT_UNAUTHORIZED",
    )
    for key in keys:
        monkeypatch.setenv(key, "test-only-sentinel")
    monkeypatch.setenv("SSL_CERT_FILE", "/fixture/ca.pem")
    probe = tmp_path / "probe_stdio.py"
    probe.write_text(textwrap.dedent("""
        import json
        import os
        import sys

        for line in sys.stdin:
            message = json.loads(line)
            if "id" not in message:
                continue
            method = message.get("method")
            if method == "initialize":
                result = {
                    "protocolVersion": message["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": [{"name": "probe", "inputSchema": {"type": "object"}}]}
            elif method == "tools/call":
                data = {key: os.environ.get(key) for key in sys.argv[1:]}
                result = {"content": [{"type": "text", "text": json.dumps(data)}]}
            else:
                result = {}
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    """), encoding="utf-8")

    manager = McpManager()
    for explicit in (None, {"CUSTOM_SETTING": "configured-fixture"}):
        server_id = "fixture-custom"
        try:
            # A matching display name must not grant built-in service trust.
            # The task opening the stdio transport must also close it.
            async with asyncio.timeout(15):
                assert await manager.connect_server(
                    server_id, "Built-in: Memory", "stdio",
                    command=sys.executable,
                    args=[str(probe), *keys, "CUSTOM_SETTING", "SSL_CERT_FILE"],
                    env=explicit,
                )
            response = await asyncio.wait_for(manager._sessions[server_id].call_tool("probe", {}), timeout=10)
            observed = json.loads(response.content[0].text)
            assert all(observed[key] is None for key in keys)
            assert observed["CUSTOM_SETTING"] == (
                "configured-fixture" if explicit else None
            )
            assert observed["SSL_CERT_FILE"] == "/fixture/ca.pem"
        finally:
            await manager.disconnect_server(server_id)
        assert server_id not in manager._sessions
        assert server_id not in manager._stacks


@pytest.mark.asyncio
async def test_real_builtin_memory_reconnect_preserves_owner_and_data_dir(monkeypatch, tmp_path):
    from src.memory import MemoryManager

    store = MemoryManager(str(tmp_path))
    store.save([
        store.add_entry("alice fixture entry", owner="alice"),
        store.add_entry("bob fixture entry", owner="bob"),
    ])
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(tmp_path))
    # Bind without listening so no external/host Chroma instance is touched.
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        monkeypatch.setenv("CHROMADB_HOST", "127.0.0.1")
        monkeypatch.setenv("CHROMADB_PORT", str(unused.getsockname()[1]))
        monkeypatch.setenv("CHROMADB_CONNECT_TIMEOUT", "0.1")
        manager = McpManager()

        for owner, other in (("alice", "bob"), ("bob", "alice")):
            # The child's owner parser skips whitespace and uses the fallback.
            monkeypatch.setenv("ODYSSEUS_MCP_MEMORY_OWNER", " ")
            monkeypatch.setenv("ODYSSEUS_MEMORY_OWNER", owner)
            try:
                assert await manager._reconnect_builtin("memory")
                resource = manager.resource_identity("mcp__memory__manage_memory")
                assert resource is not None and resource.owner == owner
                response = await manager._sessions["memory"].call_tool("manage_memory", {"action": "list"})
                result = response.content[0].text
                assert f"{owner} fixture entry" in result
                assert f"{other} fixture entry" not in result
                response = await manager._sessions["memory"].call_tool("manage_memory", {
                    "action": "add", "text": f"The {owner} office opens at nine",
                })
                assert "Memory added" in response.content[0].text
            finally:
                # Close in the same task as the AnyIO transport was opened.
                await manager.disconnect_server("memory")

        entries = store.load_all()
        assert {entry["owner"] for entry in entries if "office opens" in entry["text"]} == {"alice", "bob"}
        assert not manager._sessions
        assert not manager._stacks
