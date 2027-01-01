"""The portable gateway works without Tailscale, published app ports or systemd."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp import DummyCookieJar, web
from aiohttp.test_utils import TestClient, TestServer

import portable
import portable_config
import routes
import workers


class Settings(unittest.TestCase):
    def test_setup_links_only_target_known_local_installations(self):
        local = "http://localhost:7090"
        compose = "http://odysseus:7000"
        with patch.dict(os.environ, AW_APP_PORT="7511"):
            self.assertEqual(portable_config.setup_link(local, compose), "http://localhost:7511/login")
            self.assertIsNone(portable_config.setup_link("https://workers.example.test", compose))
            self.assertIsNone(portable_config.setup_link(local, "http://internal.example.test"))
            for host in ("host.docker.internal", "127.0.0.1"):
                self.assertEqual(portable_config.setup_link(local, f"http://{host}:7800"),
                                 "http://localhost:7800/login")
        for port in ("7090", "65536", "0", "443/redirect", "other.example.test"):
            with patch.dict(os.environ, AW_APP_PORT=port):
                self.assertIsNone(portable_config.setup_link(local, compose))

    def test_origins(self):
        for value in ("https://example.test", "http://localhost:7090", "http://127.0.0.1:8765"):
            self.assertEqual(portable_config._origin(value + "/", local_http=True), value)
        for value in ("http://example.test", "https://user@example.test", "https://example.test/a",
                      "https://example.test?x", "file://localhost", "http://127.0.0.1:0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                portable_config._origin(value, local_http=True)

    def test_subpath_support_required(self):
        check = portable_config.check_engine
        self.addCleanup(check.cache_clear)
        for results in (["1.44 linux"], ["1.49 windows"], ["1.48 linux", "v2.20.0"]):
            check.cache_clear()
            with patch("subprocess.check_output", side_effect=results), self.assertRaises(RuntimeError):
                check()

    def test_shared_port_links_do_not_change_tailscale(self):
        state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, AW_STATE_VOLUME="test-volume", AW_ORIGIN="https://portal.example.test"))
        serve = self.enterContext(patch.object(routes, "_serve", side_effect=AssertionError))
        wid = "bc"*12
        (state / f"{wid}.slug").write_text("demo-link")
        url = routes.set_published(state,wid,True)
        self.assertEqual(url,"https://portal.example.test/apps/demo-link/")
        self.assertEqual(routes.resolve(state,"demo-link"),"8700")
        routes.set_published(state,wid,False)
        self.assertIsNone(routes.link(state,wid))
        serve.assert_not_called()


class PortableGateway(unittest.IsolatedAsyncioTestCase):
    async def test_first_run_guides_to_original_setup_then_allows_login(self):
        configured = False
        requests = []

        async def upstream(req):
            requests.append((req.method, req.path))
            if req.path == "/api/auth/status":
                return web.json_response({"configured": configured, "authenticated": False})
            return web.Response(text="Existing administrator sign-in")

        app = web.Application()
        app.router.add_route("*", "/{rest:.*}", upstream)
        server = await self.enterAsyncContext(TestServer(app))
        self.enterContext(patch.object(workers, "STATE", Path(self.enterContext(TemporaryDirectory()))))
        self.enterContext(patch.object(portable.WorkerPortal, "lifecycle", portable.Portal.lifecycle))
        address = str(server.make_url("/")).rstrip("/")
        for origin in ("http://localhost:7090", "https://workers.example.test"):
            with patch.dict(os.environ, AW_ORIGIN=origin, AW_UPSTREAM=address):
                gateway = portable.WorkerPortal()
            client = await self.enterAsyncContext(TestClient(TestServer(gateway.application())))
            headers = {"Host": gateway.host, "Origin": origin}
            configured = False
            page = await client.get("/login", headers=headers)
            self.assertEqual(page.status, 200)
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            body = await page.text()
            self.assertIn("Continue to Workers sign-in", body)
            self.assertNotIn("<form", body)
            if origin.startswith("https:"):
                self.assertNotIn("localhost", body)
                self.assertNotIn("127.0.0.1", body)
            else:
                self.assertIn(f'href="http://localhost:{server.port}/login"', body)
            for path in ("/api/auth/setup", "/api/auth/signup"):
                blocked = await client.post(path, headers=headers, json={})
                self.assertEqual(blocked.status, 401)
                self.assertNotIn(("POST", path), requests)
            configured = True
            login = await client.get("/login", headers=headers)
            self.assertEqual(await login.text(), "Existing administrator sign-in")

    async def test_login_cookie_and_host_filter(self):
        async def upstream(req):
            if req.path == "/api/auth/status":
                return web.json_response(dict(auth_enabled=True, username="admin", is_admin=True,
                                               authenticated=req.cookies.get("odysseus_session")=="test"))
            if req.path == "/api/auth/login":
                await req.read()
                response=web.json_response({"ok":True})
                response.set_cookie("odysseus_session","test")
                return response
            return web.Response(text="<body></body>", content_type="text/html")

        server = web.Application()
        server.router.add_route("*", "/{path:.*}", upstream)
        mock = await self.enterAsyncContext(TestServer(server))
        self.enterContext(patch.object(workers,"STATE",Path(self.enterContext(TemporaryDirectory()))))
        origin = "http://localhost:7019"
        self.enterContext(patch.dict(os.environ, AW_ORIGIN=origin, AW_UPSTREAM=str(mock.make_url("/"))))
        gateway = portable.WorkerPortal()
        self.enterContext(patch.object(gateway,"lifecycle",portable.Portal.lifecycle.__get__(gateway)))
        client = await self.enterAsyncContext(TestClient(TestServer(gateway.application()),cookie_jar=DummyCookieJar()))
        hdr = {"Host":"localhost:7019","Origin":origin}
        bad = {"Host":"example.test","X-Forwarded-Host":"localhost:7019"}
        self.assertEqual((await client.get("/",headers=bad)).status,403)
        self.assertEqual((await client.get("/",headers=hdr,allow_redirects=False)).status,303)
        login = await client.post("/api/auth/login",headers=hdr,json={})
        cookie = login.cookies[gateway.cookie_name]
        self.assertTrue(cookie["httponly"])
        self.assertFalse(cookie["secure"])
        self.assertNotIn("odysseus_session",login.cookies)
        html = await client.get("/",headers={**hdr, "Cookie":gateway.cookie_name+"="+cookie.value})
        self.assertIn("/_workers/launcher.js?",await html.text())
        with patch.dict(os.environ, AW_ORIGIN="https://portal.example.test"):
            secure = portable.WorkerPortal()
            self.assertTrue(secure.secure_cookies)
            self.assertTrue(secure.cookie_name.startswith("__Host-"))
            self.assertTrue(secure.apps.secure)
