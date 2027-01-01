"""Synthetic MCP transport and Odysseus registration tests on loopback only."""

import asyncio
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from aiohttp import ClientSession as HttpSession, DummyCookieJar, web
from aiohttp.test_utils import TestServer, unused_port
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import portable_mcp as bridge
import workers


class PrivateMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("asyncio", "httpx", "aiohttp.access", "uvicorn.error"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
            logger.setLevel(logging.WARNING)
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(workers, "STATE", self.state))
        self.port = unused_port()
        self.enterContext(patch.dict(os.environ, AW_MCP_HOST="127.0.0.1", AW_MCP_BIND="127.0.0.1",
                                     AW_MCP_PORT=str(self.port)))

    def test_persistent_key_and_scoped_url(self):
        url = bridge._endpoint()
        key = self.state / "portable-mcp.key"
        self.assertEqual(len(key.read_bytes()), 32)
        self.assertNotIn(key.read_bytes().hex(), url)
        self.assertEqual(bridge._endpoint(), url)
        with patch.dict(os.environ, AW_MCP_HOST="agent-workers"):
            self.assertNotEqual(urlsplit(url).path, urlsplit(bridge._endpoint()).path)
        if os.name == "posix":
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            key.chmod(0o644)
            with self.assertRaises(ValueError):
                bridge._endpoint()
            key.chmod(0o600)
        key.write_bytes(b"unexpected")
        with self.assertRaises(ValueError):
            bridge._endpoint()
        self.assertEqual(key.read_bytes(), b"unexpected")

    async def test_real_client_discovery_and_call(self):
        self.enterContext(patch.object(workers, "templates", return_value=["example-template"]))
        async with bridge.serve(), httpx.AsyncClient(trust_env=False, timeout=10) as client:
            url = bridge._endpoint()
            base = f"http://127.0.0.1:{self.port}"
            for path in ("/mcp", "/mcp/unknown", "/_workers/api/state"):
                self.assertEqual((await client.post(base + path, json={})).status_code, 404)
            async with streamable_http_client(url, http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    self.assertEqual({t.name for t in tools}, {t.name for t in await workers.server.list_tools()})
                    self.assertFalse({"worker_delete", "set_internet", "approval_code"} & {t.name for t in tools})
                    result = await session.call_tool("app_templates", {})
                    self.assertFalse(result.isError)
                    self.assertIn("example-template", str(result.content))

    async def test_private_service_hostname_and_rebinding_guard(self):
        self.enterContext(patch.dict(os.environ, AW_MCP_HOST="agent-workers"))
        async with bridge.serve(), httpx.AsyncClient(trust_env=False, timeout=10) as client:
            service = urlsplit(bridge._endpoint())
            url = f"http://127.0.0.1:{self.port}" + service.path
            headers = {"Accept": "application/json, text/event-stream", "Host": service.netloc}
            data = {"jsonrpc": "2.0", "method": "ping", "id": 1}
            for extra, expected in (({}, 200), ({"Host": "unexpected.invalid"}, 421),
                                    ({"Origin": "https://unexpected.invalid"}, 403)):
                response = await client.post(url, json=data, headers={**headers, **extra})
                self.assertEqual(response.status_code, expected)

    async def test_admin_registration_reconnect_and_idempotence(self):
        auth = {"Cookie": "odysseus_session=synthetic"}
        servers, changes = [], []

        async def registry(request):
            if request.cookies.get("odysseus_session") != "synthetic":
                raise web.HTTPForbidden()
            if request.method == "GET":
                return web.json_response(servers)
            fields = dict(await request.post())
            changes.append((request.path, fields))
            if request.path == "/api/mcp/servers":
                servers.append({**fields, "id": "example-id", "status": "connected", "is_enabled": True})
            elif request.path == "/api/mcp/servers/example-id/reconnect":
                servers[-1]["status"] = "connected"
            else:
                raise web.HTTPNotFound()
            return web.json_response({"connected": True})

        app = web.Application()
        app.router.add_route("*", "/{rest:.*}", registry)
        upstream = await self.enterAsyncContext(TestServer(app))
        client = await self.enterAsyncContext(HttpSession(cookie_jar=DummyCookieJar(), trust_env=False))
        portal = SimpleNamespace(client=client, upstream=str(upstream.make_url("/")).rstrip("/"),
                                 connect_lock=asyncio.Lock())
        self.assertEqual(await bridge.agent_status(portal, {}), ("unknown", None))
        with self.assertRaises(ValueError):
            await bridge.connect(portal, {})
        servers.append({"id": "unrelated", "transport": "http", "url": "http://other.invalid/mcp"})
        self.assertEqual(await bridge.agent_status(portal, auth), ("unconfigured", None))
        results = await asyncio.gather(bridge.connect(portal, auth), bridge.connect(portal, auth))
        self.assertEqual(results, [{"agent": "connected"}] * 2)
        self.assertEqual(changes, [("/api/mcp/servers", {
            "name": "Agent Workers", "transport": "http", "url": bridge._endpoint(),
        })])
        servers[-1]["status"] = "disconnected"
        self.assertEqual(await bridge.connect(portal, auth), {"agent": "connected"})
        self.assertEqual(changes[-1], ("/api/mcp/servers/example-id/reconnect", {}))
        servers[-1]["is_enabled"] = False
        with self.assertRaisesRegex(ValueError, "Enable"):
            await bridge.connect(portal, auth)
        self.assertEqual(len(changes), 2)
