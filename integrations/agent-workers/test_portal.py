"""Exercise the portal on loopback with simulated Odysseus and worker services."""

import base64
import json
import logging
import unittest
from unittest.mock import patch

from aiohttp import DummyCookieJar, WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

import portal


HOST = "server.example.test"
OWNER = "owner@example.test"
ORIGIN = f"https://{HOST}"
WID = "1a" * 12
FORWARDED = {"Tailscale-User-Login": OWNER, "X-Forwarded-Host": HOST,
             "X-Forwarded-Proto": "https"}
ACTION = {"Origin": ORIGIN, "X-Worker-Action": "1"}
TOKEN = "upstream-test-cookie"


class PortalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name in ("asyncio", "aiohttp.access"):
            logger = logging.getLogger(name)
            self.addCleanup(logger.setLevel, logger.level)
            logger.setLevel(logging.WARNING)
        self.seen = []
        self.agent = None
        self.posts = []
        self.admin = True
        self.enabled = True
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.odysseus)
        server = await self.enterAsyncContext(TestServer(app))
        self.upstream = str(server.make_url("/")).rstrip("/")
        self.proxy = portal.Portal(HOST, OWNER, self.upstream)
        self.client = await self.enterAsyncContext(TestClient(
            TestServer(self.proxy.application()), cookie_jar=DummyCookieJar()))
        self.enterContext(patch.object(portal.workers, "worker_list", return_value=[]))

    async def odysseus(self, req):
        self.seen.append((req.path, req.headers))
        if req.path == "/":
            return web.Response(text="<html><body>Workspace</body></html>",
                                content_type="text/html", headers={"ETag": '"original"'})
        if req.path in ("/login", "/logout"):
            result = web.json_response({"ok": True})
            result.set_cookie("odysseus_session", TOKEN if req.path == "/login" else "")
            result.set_cookie("extra", "do-not-forward")
            return result
        if req.cookies.get("odysseus_session") != TOKEN:
            raise web.HTTPUnauthorized()
        if req.path == "/api/auth/status":
            return web.json_response({"username": "test", "auth_enabled": self.enabled,
                                      "is_admin": self.admin})
        if req.path == "/api/mcp/servers" and req.method == "GET":
            return web.json_response([self.agent] if self.agent else [])
        if req.method == "POST" and req.path.startswith("/api/mcp/servers"):
            self.posts.append((req.path, dict(await req.post())))
            self.agent = {"command": "python3", "args": self.proxy.relay,
                          "status": "connected", "id": "local-server"}
            return web.json_response({"ok": True})
        raise web.HTTPNotFound()

    async def login(self):
        response = await self.client.post("/login", headers={**FORWARDED, "Origin": ORIGIN},
                                          json={"username": "test"})
        self.assertEqual(response.status, 200)
        self.assertEqual(set(response.cookies), {portal.COOKIE})
        cookie = response.cookies[portal.COOKIE]
        self.assertTrue(cookie["secure"] and cookie["httponly"])
        self.assertEqual(cookie["path"], "/")
        self.assertEqual(cookie["samesite"].lower(), "lax")
        self.assertNotIn(TOKEN, str(response.headers))
        self.assertEqual(self.seen[-1][1]["Origin"], self.upstream)
        return {**FORWARDED, "Cookie": f"{portal.COOKIE}={cookie.value}; other=unrelated"}

    async def test_tailscale_identity_host_and_protocol(self):
        for headers in ({}, {**FORWARDED, "Tailscale-User-Login": "other@example.test"},
                        {**FORWARDED, "X-Forwarded-Host": "other.example.test"},
                        {**FORWARDED, "X-Forwarded-Proto": "http"}):
            with self.subTest(headers=headers):
                result = await self.client.get("/", headers=headers)
                self.assertEqual(result.status, 403)
        self.assertEqual(self.seen, [])

    async def test_launcher_and_session_isolation(self):
        headers = await self.login()
        response = await self.client.get("/", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertNotIn("ETag", response.headers)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        source = await response.text()
        for script in ("launcher.js", "browser-mode.js"):
            self.assertEqual(source.count("/_workers/" + script), 1)
            self.assertLess(source.index(script), source.index("</body>"))
        forwarded = self.seen[-1][1]
        self.assertEqual(forwarded.getall("Cookie"), ["odysseus_session=" + TOKEN])
        self.assertFalse(any(k.lower().startswith(("tailscale-", "x-forwarded-"))
                             for k in forwarded))
        await self.client.get("/", headers={**FORWARDED, "Cookie": "odysseus_session=another"})
        self.assertNotIn("Cookie", self.seen[-1][1])
        await self.client.post("/logout", headers={**headers, "Origin": ORIGIN})
        result = await self.client.get("/_workers/api/state", headers=headers)
        self.assertEqual(result.status, 403)

    async def test_only_signed_in_admin_has_controls(self):
        headers = await self.login()
        for creds, admin, enabled, status in (
            (FORWARDED, True, True, 403), (headers, False, True, 403),
            (headers, True, False, 403), (headers, True, True, 200),
        ):
            self.admin, self.enabled = admin, enabled
            response = await self.client.get("/_workers/api/state", headers=creds)
            self.assertEqual(response.status, status)
        self.assertEqual((await response.json())["agent"], "unconfigured")
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_actions_require_origin_header_and_json(self):
        headers = await self.login()
        endpoint = "/_workers/api/connect"
        for changes in ({"Origin": ORIGIN}, {"X-Worker-Action": "1"},
                        {**ACTION, "Origin": "https://other.example.test"},
                        {**ACTION, "X-Worker-Action": "0"},
                        {**ACTION, "Content-Type": "text/plain"}):
            response = await self.client.post(endpoint, headers={**headers, **changes}, json={})
            self.assertEqual(response.status, 403)
        self.assertEqual(self.posts, [])

    async def test_start_and_pause_use_the_selected_worker(self):
        headers = {**await self.login(), **ACTION}
        record = {"workspace": WID, "app_in_browser": "http://app.test:8000/"}
        with (patch.object(portal.workers, "start", return_value=record) as start,
              patch.object(portal.workers, "open_app") as open_app,
              patch.object(portal.workers, "set_paused") as pause):
            response = await self.client.post("/_workers/api/start", headers=headers,
                                              json={"template": "guestbook"})
            self.assertEqual((await response.json())["workspace"], WID)
            start.assert_called_once_with("guestbook")
            open_app.assert_awaited_once_with(record)
            endpoint = f"/_workers/api/{WID}/pause"
            invalid = await self.client.post(endpoint, headers=headers, json={"paused": "yes"})
            self.assertEqual(invalid.status, 400)
            pause.assert_not_called()
            for value in (True, False):
                response = await self.client.post(endpoint, headers=headers, json={"paused": value})
                self.assertEqual(await response.json(), {"paused": value})
                pause.assert_called_with(WID, value)

    async def test_state_includes_custom_template_details(self):
        details = [{"id": "invoices", "title": "Invoices", "description": "Review invoices",
                    "extends": "internal-tools"}]
        templates = ["guestbook", "invoices"]
        with (patch.object(portal.workers, "templates", return_value=templates),
              patch.object(portal.workers, "template_details", return_value=details)):
            result = await self.client.get("/_workers/api/state", headers=await self.login())
            self.assertEqual(result.status, 200)
            body = await result.json()
            self.assertEqual(body["templates"], templates)
            self.assertEqual(body["template_details"], details)

    async def test_app_access_requires_admin_origin_and_action_header(self):
        endpoint = f"/_workers/api/{WID}/access"
        headers = await self.login()
        authorized = {**headers, **ACTION}
        body = {"mode": "builtin", "confirm": WID}
        with patch.object(portal.workers, "configure_access") as configure:
            for creds in ({**FORWARDED, **ACTION}, {**headers, "Origin": ORIGIN},
                          {**headers, "X-Worker-Action": "1"},
                          {**authorized, "Origin": "https://other.example.test"}):
                response = await self.client.post(endpoint, headers=creds, json=body)
                self.assertEqual(response.status, 403)
            self.admin = False
            response = await self.client.post(endpoint, headers=authorized, json=body)
            self.assertEqual(response.status, 403)
            configure.assert_not_called()

    async def test_app_access_accepts_only_the_selected_mode_fields(self):
        endpoint = f"/_workers/api/{WID}/access"
        headers = {**await self.login(), **ACTION}
        password = " a test password with spaces "
        with patch.object(portal.workers, "configure_access") as configure:
            for invalid in ({}, {"mode": "unset"}, {"mode": "password"}, {"mode": "builtin"},
                            {"mode": "public"}, {"mode": "public", "confirm": "b" * 24},
                            {"mode": "public", "confirm": WID, "password": password},
                            {"mode": "password", "password": password, "confirm": WID},
                            {"mode": "builtin", "confirm": "b" * 24},
                            {"mode": "builtin", "confirm": WID, "extra": True}):
                response = await self.client.post(endpoint, headers=headers, json=invalid)
                self.assertEqual(response.status, 400)
                self.assertNotIn(password, await response.text())
            configure.assert_not_called()
            for mode, fields in (("password", {"password": password}), ("builtin", {"confirm": WID}),
                                 ("public", {"confirm": WID})):
                row = {"id": WID, "access_mode": mode, "has_app_password": mode == "password"}
                configure.return_value = row
                response = await self.client.post(endpoint, headers=headers, json={"mode": mode, **fields})
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.json(), row)
                self.assertNotIn(password, await response.text())
                configure.assert_called_once_with(WID, mode, **fields)
                configure.reset_mock()

    async def test_rename_requires_operator_and_passes_both_labels(self):
        endpoint = f"/_workers/api/{WID}/rename"
        headers = await self.login()
        authorized = {**headers, **ACTION}
        labels = {"name": "Editorial", "app_name": "Drafts"}
        result = {"id": WID, **labels}
        with patch.object(portal.workers, "rename", return_value=result) as rename:
            for creds in ({**FORWARDED, **ACTION}, {**headers, "Origin": ORIGIN},
                          {**authorized, "Origin": "https://other.example.test"}):
                denial = await self.client.post(endpoint, headers=creds, json=labels)
                self.assertEqual(denial.status, 403)
            self.admin = False
            denial = await self.client.post(endpoint, headers=authorized, json=labels)
            self.assertEqual(denial.status, 403)
            rename.assert_not_called()
            self.admin = True
            response = await self.client.post(endpoint, headers=authorized, json=labels)
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), result)
            rename.assert_called_once_with(WID, "Editorial", "Drafts")
            rename.side_effect = ValueError("Another worker uses that name.")
            duplicate = await self.client.post(endpoint, headers=authorized, json=labels)
            self.assertEqual(duplicate.status, 400)
            self.assertIn("Another worker", (await duplicate.json())["error"])

    async def test_stop_and_resume_require_admin_and_keep_the_selected_worker(self):
        headers = {**await self.login(), **ACTION}
        with patch.object(portal.workers, "delete") as delete:
            for action, stopped in (("stop", True), ("resume", False)):
                endpoint = f"/_workers/api/{WID}/{action}"
                result = {"id": WID, "name": "Editorial", "app_name": "Drafts",
                          "persistent": True, "stopped": stopped, "internet": True}
                with patch.object(portal.workers, action, return_value=result) as transition:
                    self.admin = False
                    denial = await self.client.post(endpoint, headers=headers, json={})
                    self.assertEqual(denial.status, 403)
                    self.admin = True
                    for invalid in ({**headers, "Origin": "https://other.example.test"},
                                    {**headers, "X-Worker-Action": "0"}):
                        denial = await self.client.post(endpoint, headers=invalid, json={})
                        self.assertEqual(denial.status, 403)
                    transition.assert_not_called()
                    response = await self.client.post(endpoint, headers=headers, json={})
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await response.json(), result)
                    transition.assert_called_once_with(WID)
                    transition.side_effect = RuntimeError("Docker offline")
                    failed = await self.client.post(endpoint, headers=headers, json={})
                    self.assertEqual(failed.status, 502)
                    self.assertEqual(await failed.json(), {"error": "Docker offline"})
            delete.assert_not_called()

    async def test_delete_requires_exact_confirmation_and_admin(self):
        endpoint = f"/_workers/api/{WID}/delete"
        headers = {**await self.login(), **ACTION}
        with patch.object(portal.workers, "delete") as delete:
            self.admin = False
            denial = await self.client.post(endpoint, headers=headers, json={"confirm": WID})
            self.assertEqual(denial.status, 403)
            self.admin = True
            for body in ({}, {"confirm": True}, {"confirm": WID[:8]}, {"confirm": "b" * 24}):
                response = await self.client.post(endpoint, headers=headers, json=body)
                self.assertEqual(response.status, 400)
            delete.assert_not_called()
            response = await self.client.post(endpoint, headers=headers, json={"confirm": WID})
            self.assertEqual(await response.json(), {"deleted": WID})
            delete.assert_called_once_with(WID)

    async def test_delete_propagates_shutdown_failure(self):
        with patch.object(portal.workers, "delete", side_effect=RuntimeError("Docker offline")):
            response = await self.client.post(f"/_workers/api/{WID}/delete",
                                              headers={**await self.login(), **ACTION},
                                              json={"confirm": WID})
            self.assertEqual(response.status, 502)
            self.assertEqual(await response.json(), {"error": "Docker offline"})

    async def test_stopped_workers_do_not_open_browser_or_terminal_connections(self):
        headers = await self.login()
        with (patch.object(portal.workers, "is_stopped", return_value=True),
              patch.object(portal.workers, "url") as upstream):
            for mode in ("browser", "terminal"):
                with self.assertRaises(WSServerHandshakeError) as failure:
                    await self.client.ws_connect(f"/_workers/ws/{WID}/{mode}", headers=headers,
                                                 origin=ORIGIN)
                self.assertEqual(failure.exception.status, 409)
            upstream.assert_not_called()

    async def test_connect_registers_once_then_reconnects(self):
        headers = {**await self.login(), **ACTION}

        async def connect():
            result = await self.client.post("/_workers/api/connect", headers=headers, json={})
            self.assertEqual(result.status, 200)
            self.assertEqual((await result.json())["agent"], "connected")

        await connect()
        await connect()
        self.assertEqual(len(self.posts), 1)
        path, form = self.posts[0]
        self.assertEqual(path, "/api/mcp/servers")
        self.assertEqual(form["transport"], "stdio")
        self.assertEqual(form["command"], "python3")
        self.assertEqual(json.loads(form["args"]), portal.RELAY)
        self.assertEqual(json.loads(form["env"]), {})
        self.agent["status"] = "disconnected"
        await connect()
        self.assertEqual(self.posts[1][0], "/api/mcp/servers/local-server/reconnect")

    async def test_native_registration_uses_local_relay(self):
        self.proxy.relay = portal.Portal(HOST, OWNER, native=True).relay
        headers = {**await self.login(), **ACTION}
        for _ in range(2):
            response = await self.client.post("/_workers/api/connect", headers=headers, json={})
            self.assertEqual((await response.json())["agent"], "connected")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(json.loads(self.posts[0][1]["args"]), ["-I", "-u", "/var/lib/agent-workers-odysseus/relay.py"])

    async def test_persistent_switch_needs_operator_approval(self):
        headers = {**await self.login(), **ACTION}
        endpoint = f"/_workers/api/{WID}/internet"
        approval = {"enabled": True, "password": "operator-test"}
        with (patch.object(portal.workers, "approval_code", return_value="operator-test"),
              patch.object(portal.workers, "set_internet", side_effect=[None, 0]) as grant):
            self.admin = False
            self.assertEqual((await self.client.post(endpoint, headers=headers, json=approval)).status, 403)
            self.admin = True
            for body in ({"enabled": 1}, {"enabled": "true"}, {"enabled": None},
                         {"enabled": True}, {"enabled": True, "password": "bad"},
                         {**approval, "minutes": 0}):
                response = await self.client.post(endpoint, headers=headers, json=body)
                self.assertEqual(response.status, 400)
            grant.assert_not_called()
            response = await self.client.post(endpoint, headers=headers, json=approval)
            self.assertEqual(await response.json(), {"internet": True, "expires": None})
            grant.assert_called_once_with(WID, "on")
            response = await self.client.post(endpoint, headers=headers, json={"enabled": False})
            self.assertEqual(await response.json(), {"internet": False, "expires": 0})
            grant.assert_called_with(WID, 0)

    async def test_operator_approval_and_revoke(self):
        headers = {**await self.login(), **ACTION}
        endpoint = f"/_workers/api/{WID}/internet"
        with (patch.object(portal.workers, "approval_code", return_value="operator-test"),
              patch.object(portal.workers, "set_internet", return_value=123) as grant):
            for data in ({"minutes": True}, {"minutes": 15}, {"minutes": 15, "password": "bad"}):
                result = await self.client.post(endpoint, headers=headers, json=data)
                self.assertEqual(result.status, 400)
            grant.assert_not_called()
            await self.client.post(endpoint, headers=headers,
                                   json={"minutes": 15, "password": "operator-test"})
            grant.assert_called_once_with(WID, 15)
            await self.client.post(endpoint, headers=headers, json={"minutes": 0})
            grant.assert_called_with(WID, 0)

    async def test_websockets_keep_sessions_separate(self):
        calls = []

        async def echo(req):
            calls.append((req.path, req.headers))
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            async for message in ws:
                if isinstance(message.data, bytes):
                    await ws.send_bytes(message.data)
                else:
                    await ws.send_str(message.data)
            return ws

        app = web.Application()
        app.router.add_get("/{path:.*}", echo)
        server = await self.enterAsyncContext(TestServer(app))
        address = str(server.make_url("/")).rstrip("/")
        headers = await self.login()
        path = f"/_workers/ws/{WID}/"
        self.enterContext(patch.object(portal.workers, "url", return_value=address))
        self.enterContext(patch.object(portal.workers, "load", return_value={"password": "test"}))
        for creds in (headers, {**FORWARDED, "Origin": ORIGIN}):
            with self.assertRaises(WSServerHandshakeError) as error:
                await self.client.ws_connect(path + "browser", headers=creds)
            self.assertEqual(error.exception.status, 403)
        self.assertEqual(calls, [])
        for name, target in (("browser", "/websockify"), ("terminal", "/v1/shell/ws")):
            async with self.client.ws_connect(path + name, headers=headers, origin=ORIGIN) as ws:
                await ws.send_bytes(b"test")
                self.assertEqual(await ws.receive_bytes(timeout=2), b"test")
                await ws.send_str("message")
                self.assertEqual(await ws.receive_str(timeout=2), "message")
            upstream_path, sent = calls[-1]
            self.assertEqual(upstream_path, target)
            self.assertEqual(sent["Authorization"], "Basic " + base64.b64encode(b"worker:test").decode())
            self.assertNotIn("Cookie", sent)
            self.assertNotIn("Tailscale-User-Login", sent)


if __name__ == "__main__":
    unittest.main()
