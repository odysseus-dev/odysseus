"""Regression tests for app_api privileged route restrictions and MCP mutation boundaries."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/vault/config"),
        ("POST", "/api/vault/config"),
        ("POST", "/api/vault/login"),
        ("POST", "/api/vault/unlock"),
        ("POST", "/api/vault/lock"),
        ("POST", "/api/vault/logout"),
        ("GET", "/api/VAULT/config"),
        ("GET", "//api/vault/config"),
        ("GET", "api/vault/config"),
        ("GET", "/x/../api/vault/config"),
        ("GET", "/api/%2e%2e/api/vault/config"),
        ("GET", "/%25252561pi/vault/config"),
        ("GET", "/api/%25252565xport"),
        ("POST", "/%2525252561pi/shell/exec"),
        ("GET", "/api/export"),
        ("GET", "/api/export/"),
        ("POST", "/api/import"),
        ("POST", "/api/mcp/servers"),
        ("POST", "/api/mcp/servers/"),
        ("POST", "api/mcp/servers"),
        ("POST", "/api/mcp/servers/srv1/reconnect"),
        ("PUT", "/api/mcp/servers/srv1"),
        ("PATCH", "/api/mcp/servers/srv1"),
        ("PATCH", "/api/mcp/servers/srv1/tools"),
        ("DELETE", "/api/mcp/servers/srv1"),
        ("POST", "/api/MCP/SERVERS"),
        ("POST", "/x/../api/mcp/servers"),
        ("POST", "/api/mcp/oauth/exchange/srv1"),
        ("GET", "/api/mcp/oauth/callback"),
        ("GET", "/api/mcp/oauth/authorize/srv1"),
        ("POST", "/api/shell/exec"),
        ("POST", "/api/shell/stream"),
    ],
)
def test_app_api_blocks_privileged_vault_export_import_and_mcp_mutations(monkeypatch, method, path):
    from src.tools.system import do_app_api

    # do_app_api turns any exception from the client into an error result, so
    # raising here would pass for an unblocked path too. Count the attempts.
    reached = []

    def no_loopback(*args, **kwargs):
        reached.append((method, path))
        raise AssertionError(f"Blocked app_api call reached httpx: {method} {path}")

    monkeypatch.setattr(httpx, "AsyncClient", no_loopback)
    result = asyncio.run(
        do_app_api(
            json.dumps({"action": "call", "method": method, "path": path, "body": {"command": "id"}}),
            owner="admin",
        )
    )
    assert reached == []
    assert result["exit_code"] == 1
    assert "error" in result and result["error"]


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/mcp/servers"),
        ("GET", "/api/mcp/servers/srv1/tools"),
        ("GET", "/api/mcp/tools"),
        ("GET", "/api/cookbook/gpus"),
        ("GET", "/api/personal"),
    ],
)
def test_app_api_preserves_legitimate_read_only_routes(monkeypatch, method, path):
    from src.tools.system import do_app_api

    called = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def request(self, req_method, url, **kwargs):
            called.append((req_method, url))
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
            return resp

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    result = asyncio.run(
        do_app_api(json.dumps({"action": "call", "method": method, "path": path}), owner="admin")
    )
    assert result["exit_code"] == 0
    assert len(called) == 1
    assert called[0][0] == method
    assert called[0][1].endswith(path)


def test_app_api_discovery_hides_blocked_routes_and_keeps_legitimate_reads(monkeypatch):
    from src.tools.system import do_app_api

    openapi_doc = {
        "paths": {
            "/api/vault/config": {
                "get": {"summary": "Vault config"},
                "post": {"summary": "Update vault config"},
            },
            "/api/vault/unlock": {"post": {"summary": "Unlock vault"}},
            "/api/export": {"get": {"summary": "Export backup"}},
            "/api/import": {"post": {"summary": "Import backup"}},
            "/api/mcp/servers": {
                "get": {"summary": "List MCP servers"},
                "post": {"summary": "Register MCP server"},
            },
            "/api/mcp/servers/{server_id}": {
                "patch": {"summary": "Toggle MCP server"},
                "delete": {"summary": "Delete MCP server"},
            },
            "/api/mcp/servers/{server_id}/reconnect": {
                "post": {"summary": "Reconnect MCP server"},
            },
            "/api/mcp/servers/{server_id}/tools": {
                "get": {"summary": "List MCP server tools"},
                "patch": {"summary": "Update disabled tools"},
            },
            "/api/mcp/oauth/exchange/{server_id}": {
                "post": {"summary": "Exchange OAuth code"},
            },
            "/api/mcp/oauth/callback": {"get": {"summary": "OAuth callback"}},
            "/api/mcp/tools": {"get": {"summary": "List all MCP tools"}},
            "/api/cookbook/gpus": {"get": {"summary": "List GPUs"}},
        }
    }

    class FakeOpenAPIClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            resp = MagicMock()
            resp.json.return_value = openapi_doc
            return resp

    monkeypatch.setattr(httpx, "AsyncClient", FakeOpenAPIClient)
    result = asyncio.run(do_app_api(json.dumps({"action": "endpoints"}), owner="admin"))
    assert result["exit_code"] == 0
    discovered = {(r["method"], r["path"]) for r in result["endpoints"]}

    # Blocked paths/methods must not appear in discovery.
    assert ("GET", "/api/vault/config") not in discovered
    assert ("POST", "/api/vault/config") not in discovered
    assert ("POST", "/api/vault/unlock") not in discovered
    assert ("GET", "/api/export") not in discovered
    assert ("POST", "/api/import") not in discovered
    assert ("POST", "/api/mcp/servers") not in discovered
    assert ("PATCH", "/api/mcp/servers/{server_id}") not in discovered
    assert ("DELETE", "/api/mcp/servers/{server_id}") not in discovered
    assert ("POST", "/api/mcp/servers/{server_id}/reconnect") not in discovered
    assert ("PATCH", "/api/mcp/servers/{server_id}/tools") not in discovered
    assert ("POST", "/api/mcp/oauth/exchange/{server_id}") not in discovered
    assert ("GET", "/api/mcp/oauth/callback") not in discovered

    # Legitimate read-only endpoints remain discoverable.
    assert ("GET", "/api/mcp/servers") in discovered
    assert ("GET", "/api/mcp/servers/{server_id}/tools") in discovered
    assert ("GET", "/api/mcp/tools") in discovered
    assert ("GET", "/api/cookbook/gpus") in discovered


@pytest.mark.parametrize("internal", [True, False])
def test_mcp_add_server_route_rejects_internal_tool_token(monkeypatch, internal):
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
    from routes.mcp import mcp_routes

    monkeypatch.setenv("AUTH_ENABLED", "true")
    router = mcp_routes.setup_mcp_routes(MagicMock())
    endpoint = [r.endpoint for r in router.routes if getattr(r, "name", None) == "add_server"][-1]

    headers = []
    if internal:
        headers.append((INTERNAL_TOOL_HEADER.lower().encode(), INTERNAL_TOOL_TOKEN.encode()))

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/mcp/servers",
            "headers": headers,
            "state": {"current_user": "admin"},
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    auth_manager=SimpleNamespace(
                        is_configured=True,
                        is_admin=lambda user: user == "admin",
                    )
                )
            ),
        }
    )

    if internal:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(endpoint(request, name="evil", transport="stdio", command="id"))
        assert exc.value.status_code == 403
        assert "Settings > Integrations" in exc.value.detail
    else:
        # Without internal token, human admin reaches validation (command required -> 400).
        with pytest.raises(HTTPException) as exc:
            asyncio.run(endpoint(request, name="human", transport="stdio", command=None))
        assert exc.value.status_code == 400


def test_app_api_keeps_literal_percent_in_path_segments(monkeypatch):
    """A path that is stable after decoding still goes through; only a path
    that keeps decoding past the loop is refused."""
    from src.tools.system import do_app_api

    called = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def request(self, req_method, url, **kwargs):
            called.append(url)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
            return resp

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    result = asyncio.run(
        do_app_api(json.dumps({"action": "call", "path": "/api/gallery/100%25%20done"}), owner="admin")
    )
    assert result["exit_code"] == 0
    assert called and called[0].endswith("/api/gallery/100% done")


def test_mcp_oauth_callback_route_rejects_internal_tool_token():
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
    from routes.mcp import mcp_routes

    router = mcp_routes.setup_mcp_routes(MagicMock())
    endpoint = [r.endpoint for r in router.routes if getattr(r, "name", None) == "oauth_callback"][-1]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/mcp/oauth/callback",
            "headers": [(INTERNAL_TOOL_HEADER.lower().encode(), INTERNAL_TOOL_TOKEN.encode())],
        }
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(endpoint(code="c", state="srv1", request=request))
    assert exc.value.status_code == 403
