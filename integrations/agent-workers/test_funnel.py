"""Loopback integration tests for the optional Odysseus-admin Funnel."""

import asyncio
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp import DummyCookieJar, web, WSMsgType, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

import app_access
import portal
import public_gateway
import routes
from test_portal import ACTION, HOST, ORIGIN, TOKEN, WID
import workers


FORWARDED = {"X-Forwarded-Host": HOST, "X-Forwarded-Proto": "https"}
STATE = "/_workers/api/state"
CONNECT = "/_workers/api/connect"


class FunnelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name in ("asyncio", "aiohttp.access"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
            logger.setLevel(logging.WARNING)
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(workers, "STATE", self.state))
        self.enterContext(patch.object(workers, "worker_list", return_value=[{"id": WID}]))
        self.admin = True
        self.seen = []
        app = web.Application()
        app.router.add_route("*", "/{rest:.*}", self.odysseus)
        upstream = await self.enterAsyncContext(TestServer(app))
        self.public = public_gateway.PublicPortal(HOST, self.state, enable_workers=True)
        self.public.upstream = str(upstream.make_url("/")).rstrip("/")
        self.action = self.enterContext(patch.object(self.public, "action", return_value={"agent": "connected"}))
        self.client = await self.enterAsyncContext(TestClient(
            TestServer(self.public.application()), cookie_jar=DummyCookieJar()))

    async def odysseus(self, req):
        self.seen.append((req.method, req.path))
        if req.path == "/login" and req.method == "GET":
            return web.Response(text="<html><body>Odysseus sign-in</body></html>", content_type="text/html")
        if req.path == "/v1/shell/ws":
            sock = web.WebSocketResponse()
            await sock.prepare(req)
            await sock.send_str("terminal ready")
            async for _ in sock:
                pass
            return sock
        if req.path == "/api/auth/login" and req.method == "POST":
            await req.read()
            response = web.json_response({"ok": True, "username": "test", "is_admin": self.admin})
            response.set_cookie("odysseus_session", TOKEN)
            return response
        logged_in = req.cookies.get("odysseus_session") == TOKEN
        if req.path == "/api/auth/status":
            return web.json_response({"auth_enabled": True, "authenticated": logged_in,
                                      "username": "test" if logged_in else None,
                                      "is_admin": logged_in and self.admin, "can_manage_settings": logged_in})
        if not logged_in:
            raise web.HTTPUnauthorized()
        if req.path == "/api/auth/logout":
            return web.json_response({"ok": True})
        if req.path == "/":
            return web.Response(text="<html><body>Workspace</body></html>", content_type="text/html")
        if req.path == "/api/mcp/servers":
            return web.json_response([])
        raise web.HTTPNotFound()

    async def login(self):
        response = await self.client.post("/api/auth/login", headers={**FORWARDED, "Origin": ORIGIN},
                                          json={"username": "test", "password": "example"}, allow_redirects=False)
        if not self.admin and response.status in (401, 403):
            return FORWARDED
        self.assertEqual(response.status, 200)
        self.assertNotIn(TOKEN, str(response.headers))
        cookie = response.cookies[self.public.cookie_name]
        self.assertTrue(cookie["secure"] and cookie["httponly"])
        return {**FORWARDED, "Cookie": f"{self.public.cookie_name}={cookie.value}"}

    async def assert_no_controls(self, headers):
        state = await self.client.get(STATE, headers=headers, allow_redirects=False)
        self.assertIn(state.status, (401, 403))
        result = await self.client.post(CONNECT, headers={**headers, **ACTION}, json={}, allow_redirects=False)
        self.assertIn(result.status, (401, 403))
        self.action.assert_not_awaited()

    async def test_signed_out_visitors_reach_only_odysseus_login(self):
        for path in ("/", "/apps/", "/_workers/"):
            response = await self.client.get(path, headers=FORWARDED, allow_redirects=False)
            self.assertIn(response.status, (302, 303))
            self.assertEqual(response.headers["Location"], "/login")
        await self.assert_no_controls(FORWARDED)
        denied = await self.client.get("/api/mcp/servers", headers=FORWARDED, allow_redirects=False)
        self.assertIn(denied.status, (401, 403))
        self.assertNotIn(("GET", "/api/mcp/servers"), self.seen)
        page = await self.client.get("/login", headers=FORWARDED, allow_redirects=False)
        self.assertEqual(page.status, 200)
        self.assertIn("Odysseus sign-in", await page.text())
        status = await self.client.get("/api/auth/status", headers=FORWARDED)
        self.assertEqual(status.status, 200)
        self.assertFalse((await status.json()).get("username"))

    async def test_login_requires_same_origin_before_forwarding(self):
        for origin in ({}, {"Origin": "null"}, {"Origin": ORIGIN + ":8444"}):
            response = await self.client.post("/api/auth/login", headers={**FORWARDED, **origin},
                                              json={"username": "test"}, allow_redirects=False)
            self.assertEqual(response.status, 403)
        self.assertNotIn(("POST", "/api/auth/login"), self.seen)

    async def test_admin_can_use_launcher_panel_and_api_without_owner_gate(self):
        headers = await self.login()
        home = await self.client.get("/", headers=headers, allow_redirects=False)
        self.assertEqual(home.status, 200)
        self.assertEqual((await home.text()).count("/_workers/launcher.js"), 1)
        panel = await self.client.get("/_workers/", headers=headers, allow_redirects=False)
        self.assertEqual(panel.status, 200)
        self.assertIn("/_workers/panel.js", await panel.text())
        state = await self.client.get(STATE, headers=headers)
        self.assertEqual(state.status, 200)
        self.assertEqual((await state.json())["workers"], [{"id": WID}])

    async def test_connect_requires_origin_action_header_and_json(self):
        headers = await self.login()
        for extra in ({"X-Worker-Action": "1"}, {"Origin": ORIGIN}, {**ACTION, "Origin": "null"},
                      {**ACTION, "Origin": "https://elsewhere.test"}, {**ACTION, "Content-Type": "text/plain"}):
            response = await self.client.post(CONNECT, headers={**headers, **extra}, json={})
            self.assertEqual(response.status, 403)
        self.action.assert_not_awaited()
        response = await self.client.post(CONNECT, headers={**headers, **ACTION}, json={})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"agent": "connected"})
        self.action.assert_awaited_once_with("api/connect", {}, {"Cookie": "odysseus_session=" + TOKEN})

    async def test_settings_permission_does_not_grant_admin_access(self):
        self.admin = False
        await self.assert_no_controls(await self.login())

    async def test_admin_demotion_with_an_existing_session(self):
        headers = await self.login()
        self.assertEqual((await self.client.get(STATE, headers=headers)).status, 200)
        self.admin = False
        await self.assert_no_controls(headers)

    async def test_app_session_does_not_grant_worker_controls(self):
        routes._save(self.state, {"8700": WID})
        app_access.set_builtin(self.state, WID)
        apps = self.public.apps
        session = apps._new(WID, "8700", app_access.read(self.state, WID))
        self.assertIs(apps.current(session.sid, "8700"), session)
        await self.assert_no_controls({**FORWARDED, "Cookie": f"{apps.prefix}8700={session.sid}"})

    async def test_public_link_never_grants_catalog_or_workers(self):
        routes._save(self.state, {"8700": WID})
        workers.state_file(WID).write_text('{"id":"'+WID+'","template":"modern-web","app_port":5173}')
        app_access.set_public(self.state, WID)
        res = await self.client.get("/apps/8700/",headers=FORWARDED)
        self.assertIn("sandbox=", await res.text())
        key = "__Host-aw_share_8700"
        headers = {**FORWARDED, "Cookie":key+"="+res.cookies[key].value}
        await self.assert_no_controls(headers)
        out = await self.client.get("/apps/", headers=headers, allow_redirects=False)
        self.assertEqual(out.headers.get("Location"),"/login")
        index = await self.client.get("/apps/",headers=await self.login())
        html = await index.text()
        self.assertIn('href="/_workers/"', html)
        self.assertNotIn("Sign out of gateway",html)

    async def test_login_throttled_after_failures(self):
        self.admin = False
        for _ in range(5):
            await self.login()
        res = await self.client.post("/api/auth/login", headers={**FORWARDED, **ACTION}, json={})
        self.assertEqual(res.status,429)
        self.assertEqual(self.seen.count(("POST", "/api/auth/login")),5)

    async def test_terminal_requires_origin_and_disconnects_on_logout(self):
        self.enterContext(patch.object(workers, "load", return_value={"password":"temporary"}))
        self.enterContext(patch.object(workers, "url", return_value=self.public.upstream))
        endpoint = f"/_workers/ws/{WID}/terminal"
        auth = await self.login()
        for headers in (auth, {**FORWARDED, **ACTION}, {**auth, "Origin":"null"}):
            with self.assertRaises(WSServerHandshakeError):
                await self.client.ws_connect(endpoint,headers=headers)
        socket = await self.client.ws_connect(endpoint,headers={**auth, **ACTION})
        self.assertEqual(await socket.receive_str(timeout=3),"terminal ready")
        res = await self.client.post("/api/auth/logout",headers={**auth, **ACTION},json={})
        self.assertEqual(res.status,200)
        self.assertIn((await asyncio.wait_for(socket.receive(), 3)).type, (WSMsgType.CLOSE,WSMsgType.CLOSED))
        await self.assert_no_controls(auth)

    @unittest.skipUnless(os.name == "posix", "Unix action relay")
    async def test_action_relay(self):
        sock = str(self.state / "actions.sock")
        self.enterContext(patch.object(portal, "ACTION_SOCKET", sock))
        self.enterContext(patch.object(public_gateway, "ACTION_SOCKET", sock))
        enabled = self.enterContext(patch.object(workers,"funnel_workers",return_value=True))
        private = portal.Portal(HOST, "owner", self.public.upstream)
        app = private.application()
        app.cleanup_ctx.append(private.action_listener)
        await self.enterAsyncContext(TestServer(app))
        self.enterContext(patch.object(self.public,"action",public_gateway.PublicPortal.action.__get__(self.public)))
        headers = {**(await self.login()), **ACTION}
        paused = self.enterContext(patch.object(workers,"set_paused"))
        endpoint = f"/_workers/api/{WID}/pause"
        res = await self.client.post(endpoint,headers=headers,json={"paused":True})
        self.assertEqual(res.status,200)
        paused.assert_called_once_with(WID,True)
        enabled.return_value = False
        res = await self.client.post(endpoint,headers=headers,json={"paused":False})
        self.assertEqual(res.status,403)
        paused.assert_called_once()
