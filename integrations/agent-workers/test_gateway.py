"""Offline tests for the public/private app boundaries."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import DummyCookieJar, web
from aiohttp.test_utils import TestClient, TestServer
import app_gateway
import app_access
import public_gateway
import workers
import gate
import routes


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.enterContext(patch.object(workers, "STATE", self.state))
        self.wid = "1f"*12
        self.host = "node.example.ts.net"
        self.headers = {"X-Forwarded-Proto": "https","X-Forwarded-Host": self.host}
        (self.state / "portal.conf").write_text('{"host":"node.example.ts.net:8444"}')
        routes._save(self.state, {"8700":self.wid})
        workers.state_file(self.wid).write_text('{"id":"'+self.wid+'","template":"modern-web","app_port":5173}')
        self.password = gate.generate_password(self.state).read_text().strip()
        app_access.set_builtin(self.state, self.wid)
        self.incoming = []

        async def echo(req):
            self.incoming.append(dict(req.headers))
            if req.path == "/api/return":
                return web.Response(status=303, headers={"Location": "http://app.test/account?from=login"})
            if req.path == "/api/external":
                return web.Response(status=303, headers={"Location": "https://external.example/login"})
            if req.path == "/api/sign-in":
                response = web.Response(text="ok")
                response.set_cookie("native", "app-session", path="/", secure=True, httponly=True)
                return response
            if req.path == "/api/profile":
                allowed = (req.cookies.get("native") == "app-session"
                           or req.headers.get("Authorization") == "Bearer app-credential")
                return web.Response(status=200 if allowed else 401)
            response = web.Response(text=req.path, content_type="text/html")
            response.set_cookie("forbidden", "bad")
            return response

        app = web.Application()
        app.router.add_route("*", "/{rest:.*}", echo)
        upstream = await self.enterAsyncContext(TestServer(app))
        target = str(upstream.make_url("/")).rstrip("/")
        self.enterContext(patch("app_gateway.destination",return_value=(target, "modern-web")))
        self.public = public_gateway.PublicPortal(self.host, self.state)
        self.public.upstream = target
        self.client = await self.enterAsyncContext(TestClient(
            TestServer(self.public.application()), cookie_jar=DummyCookieJar()))

    async def login(self):
        headers = {**self.headers, "Origin":"https://"+self.host}
        result = await self.client.post("/_entry/login", data={"password":self.password},headers=headers,
                                        allow_redirects=False)
        self.assertEqual(result.status,303)
        return {**headers,"Cookie":gate.COOKIE+"="+result.cookies[gate.COOKIE].value}

    async def test_gate_precedes_catalog_and_odysseus(self):
        for path in ("/", "/apps/", "/api/auth/status", "/_workers/api/state"):
            res = await self.client.get(path, headers=self.headers,allow_redirects=False)
            self.assertIn(res.status,(303,401))
        self.assertFalse(self.incoming)
        auth = await self.login()
        denied = await self.client.get("/_workers/api/state",headers=auth)
        self.assertEqual(denied.status,404)
        page = await self.client.get("/",headers=auth)
        self.assertEqual(await page.text(),"/")
        self.assertNotIn("Cookie",self.incoming[-1])
        self.assertEqual((await self.client.get("/",headers={**auth,"Origin":"null"})).status,403)
        index = await self.client.get("/apps/",headers=auth)
        self.assertIn("https://"+self.host+"/apps/8700/", await index.text())

    async def test_same_public_origin_and_stable_names(self):
        workers.rename(self.wid, "Amber Fox", "Glide Tasks")
        workers.reserve_slug(workers.load(self.wid))
        workers.rename(self.wid, "Amber Fox", "Renamed")
        workers.reserve_slug(workers.load(self.wid))
        row = workers.describe(workers.load(self.wid))
        self.assertEqual(row["standalone_url"], "https://" + self.host + "/apps/glide-tasks/")
        self.assertEqual(row["tailnet_url"], "https://" + self.host + ":8700/")
        headers = await self.login()
        res = await self.client.get("/apps/glide-tasks/", headers=headers)
        self.assertIn("Renamed", await res.text())
        self.assertEqual((await self.client.get("/apps/8700/",headers=headers)).status,200)
        routes._save(self.state, {"8700":None})
        self.assertEqual((await self.client.get("/apps/glide-tasks/",headers=headers)).status,404)

    async def test_standalone_app_fills_window_for_visitors_and_owners(self):
        workers.rename(self.wid, "Amber Fox", "Example app")
        workers.reserve_slug(workers.load(self.wid))
        app_access.set_public(self.state, self.wid)
        for headers in (self.headers, await self.login()):
            page = await self.client.get("/apps/example-app/", headers=headers)
            self.assertEqual(page.status, 200)
            html = await page.text()
            self.assertIn("<title>Example app</title>", html)
            self.assertRegex(html, r'(?s)<body>\s*<iframe title="Example app" [^>]+></iframe>\s*</body>')
            self.assertIn("height:100dvh", html)
            self.assertIn('sandbox="allow-scripts allow-forms allow-downloads"', html)
            self.assertIn('referrerpolicy="no-referrer"', html)
            self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])

    async def test_logout_confirmation_is_separate_and_requires_same_origin_post(self):
        workers.rename(self.wid, "Amber Fox", "Example app")
        workers.reserve_slug(workers.load(self.wid))
        home = "/apps/example-app/"
        logout = home + "_access/logout"
        guest = await self.client.get(logout, headers=self.headers, allow_redirects=False)
        self.assertEqual((guest.status, guest.headers["Location"]), (303, home))
        self.assertFalse(self.public.apps.sessions)
        first = await self.client.get(home, headers=self.headers)
        cookie = "__Host-aw_share_8700"
        headers = {**self.headers, "Cookie": cookie + "=" + first.cookies[cookie].value}
        url = f"/_frame/{next(iter(self.public.frames))}/"
        page = await self.client.get(logout, headers=headers)
        self.assertEqual(page.status, 200)
        html = await page.text()
        self.assertIn(f'<form action="{logout}" method="post">', html)
        self.assertIn(f'<a href="{home}">Return to app</a>', html)
        self.assertNotIn("<iframe", html)
        self.assertEqual((await self.client.head(logout, headers=headers)).status, 200)
        denied = await self.client.post(logout, headers={**headers, "Origin": "null"}, allow_redirects=False)
        self.assertEqual(denied.status, 403)
        self.assertEqual((await self.client.get(url, headers=self.headers)).status, 200)
        result = await self.client.post(logout, headers={**headers, "Origin": "https://" + self.host},
                                        allow_redirects=False)
        self.assertEqual((result.status, result.headers["Location"]), (303, home))
        self.assertEqual(result.cookies[cookie].value, "")
        self.assertEqual((await self.client.get(url, headers=self.headers)).status, 410)

    async def test_gateway_logout_ends_app_sessions_in_the_same_browser(self):
        hdr = await self.login()
        resp = await self.client.get("/apps/8700/",headers=hdr)
        key = next(iter(self.public.frames))
        cookie = "__Host-aw_share_8700"
        hdr["Cookie"] += f"; {cookie}={resp.cookies[cookie].value}"
        await self.client.post("/_entry/logout",headers=hdr,allow_redirects=False)
        self.assertEqual((await self.client.get(f"/_frame/{key}/",headers=hdr)).status,410)

    async def test_native_redirects_stay_in_own_frame(self):
        await self.client.get("/apps/8700/",headers=self.headers)
        frame = f"/_frame/{next(iter(self.public.frames))}/"
        resp = await self.client.get(frame+"api/return",headers=self.headers,allow_redirects=False)
        self.assertEqual(resp.status,303)
        self.assertEqual(resp.headers["Location"],"https://"+self.host+frame+"account?from=login")
        resp = await self.client.get(frame+"api/external",headers=self.headers,allow_redirects=False)
        self.assertEqual(resp.status,502)

    async def test_opaque_frame_revoked_on_signout(self):
        headers = await self.login()
        resp = await self.client.get("/apps/8700/",headers=headers)
        markup = await resp.text()
        self.assertIn("sandbox=",markup)
        self.assertNotIn("allow-same-origin",markup)
        key = next(iter(self.public.frames))
        url = f"/_frame/{key}/api/tasks"
        cross = {**headers, "Origin":"null", "Authorization":"Basic TEST"}
        res = await self.client.get(url, headers=cross)
        self.assertEqual(await res.text(),"/api/tasks")
        self.assertIn("sandbox",res.headers["Content-Security-Policy"])
        self.assertNotIn("Set-Cookie",res.headers)
        for name in ("Authorization","Cookie","X-Forwarded-Host"):
            self.assertNotIn(name,self.incoming[-1])
        await self.client.post("/_entry/logout",headers=headers,allow_redirects=False)
        self.assertEqual((await self.client.get(url,headers=cross)).status,200)
        cookie = "__Host-aw_share_8700"
        headers["Cookie"] = f"{cookie}={resp.cookies[cookie].value}"
        await self.client.post("/apps/8700/_access/logout", headers=headers, allow_redirects=False)
        self.assertEqual((await self.client.get(url,headers=cross)).status,410)

    async def test_app_login_without_owner_and_invalidating_changes(self):
        pw = "A separate password for this app"
        with patch("app_access._derive", side_effect=lambda raw,salt: __import__("hashlib").sha256(raw+salt).digest()):
            app_access.set_password(self.state,self.wid,pw)
            owner = await self.login()
            headers = {**self.headers,"Origin":"https://"+self.host}
            for credentials in (self.headers,owner):
                res = await self.client.get("/apps/8700/",headers=credentials)
                self.assertIn("App password", await res.text())
            async def enter(password, hdr=headers):
                return await self.client.post("/apps/8700/_access/login", data={"password":password},
                                              headers=hdr,allow_redirects=False)
            self.assertEqual((await enter(pw,self.headers)).status,403)
            self.assertEqual((await enter(self.password)).status,401)
            auth = await enter(pw)
            self.assertEqual(auth.status,303)
            key = "__Host-aw_share_8700"
            self.assertTrue(auth.cookies[key]["secure"] and auth.cookies[key]["httponly"])
            headers["Cookie"] = key+"="+auth.cookies[key].value
            self.assertIn("sandbox=",await (await self.client.get("/apps/8700/",headers=headers)).text())
            for path in ("/", "/apps/"):
                self.assertEqual((await self.client.get(path,headers=headers,allow_redirects=False)).status,303)
            old = "/_frame/"+next(iter(self.public.frames))+"/api/profile"
            app_access.set_password(self.state,self.wid,pw+"2")
            self.assertEqual((await self.client.get(old,headers=self.headers)).status,410)
            self.assertIn("App password",await (await self.client.get("/apps/8700/",headers=headers)).text())
            self.assertEqual((await enter(pw)).status,401)
            self.assertEqual((await enter(pw+"2")).status,303)
            workers.state_file(self.wid).with_suffix(".access").unlink()
            self.assertEqual((await self.client.get("/apps/8700/",headers=owner)).status,403)

    async def test_native_session_isolation_and_rotation(self):
        async def open_app(headers):
            resp=await self.client.get("/apps/8700/", headers=headers)
            self.assertIn("sandbox=", await resp.text())
            token = next(reversed(self.public.frames))
            return "/_frame/"+token+"/api/",resp.cookies["__Host-aw_share_8700"].value

        a, sid = await open_app(self.headers)
        b, _ = await open_app(self.headers)
        hdr = {**self.headers,"Origin":"null", "Cookie":gate.COOKIE+"=unused"}
        self.assertEqual((await self.client.get(a+"profile",headers=hdr)).status,401)
        res = await self.client.post(a+"sign-in",headers=hdr)
        self.assertNotIn("Set-Cookie",res.headers)
        self.assertEqual((await self.client.get(a+"profile",headers=hdr)).status,200)
        self.assertEqual(self.incoming[-1]["Cookie"],"native=app-session")
        self.assertEqual((await self.client.get(b+"profile",headers=hdr)).status,401)
        bearer = {**hdr, "Authorization":"Bearer app-credential"}
        self.assertEqual((await self.client.get(b+"profile",headers=bearer)).status,200)
        refreshed,_ = await open_app({**self.headers, "Cookie":"__Host-aw_share_8700="+sid})
        self.assertEqual((await self.client.get(refreshed+"profile",headers=hdr)).status,200)
        app_access.set_builtin(self.state,self.wid)
        self.assertEqual((await self.client.get(a+"profile",headers=hdr)).status,410)

    async def test_apps_do_not_share_password_sessions(self):
        other="cd"*12
        routes._save(self.state,{"8700":self.wid,"8701":other})
        workers.state_file(other).write_text('{"id":"'+other+'","template":"modern-web","app_port":5173}')
        res = await self.client.get("/apps/8700/",headers=self.headers)
        sid = res.cookies["__Host-aw_share_8700"].value
        with patch("app_access._derive",return_value=b"x"*32):
            app_access.set_password(self.state,other,"Different app password")
        headers = {**self.headers,"Cookie":"__Host-aw_share_8701="+sid}
        self.assertIn("App password",await (await self.client.get("/apps/8701/",headers=headers)).text())

    async def test_private_routes_require_owner(self):
        app=app_gateway.application({"host":self.host+":8444", "login":"owner"})
        client=await self.enterAsyncContext(TestClient(TestServer(app)))
        hdr={**self.headers,"X-Forwarded-Host":self.host+":8700"}
        self.assertEqual((await client.get("/",headers=hdr)).status,403)
        hdr["Tailscale-User-Login"]="owner"
        self.assertEqual((await client.get("/",headers=hdr)).status,200)
        self.assertEqual((await client.post("/",headers=hdr)).status,403)
        self.assertEqual((await client.post("/",headers={**hdr,"Origin":"null"})).status,403)
        with patch("app_access._derive",return_value=b"x"*32):
            app_access.set_password(self.state,self.wid,"New app password example")
        self.assertEqual((await client.get("/api/profile",headers=hdr)).status,401)
        self.assertIn("App password",await (await client.get("/",headers=hdr)).text())
