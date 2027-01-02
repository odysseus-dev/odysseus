"""Owner gate checks with an isolated state directory and a loopback-only test client."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp import DummyCookieJar, web
from aiohttp.test_utils import TestClient, TestServer

import gate


ORIGIN = "https://private.example.test"


class PasswordFile(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))

    def test_created_once_and_unique(self):
        path = gate.generate_password(self.state)
        self.assertEqual(path, self.state / "public-password")
        first = path.read_bytes()
        self.assertEqual(gate.generate_password(self.state).read_bytes(), first)
        self.assertNotEqual(gate.generate_password(self.state / "other").read_bytes(), first)
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            gate.OwnerGate("http://private.example.test", self.state)

    def test_reject_unexpected_files_without_overwrite(self):
        path = self.state / "public-password"
        path.write_text("unrelated")
        with self.assertRaises(ValueError):
            gate.generate_password(self.state)
        self.assertEqual(path.read_text(), "unrelated")
        path.unlink()
        path.mkdir()
        with self.assertRaises((ValueError, OSError)):
            gate.generate_password(self.state)
        self.assertTrue(path.is_dir())

    @unittest.skipUnless(os.name == "posix", "requires POSIX file permissions")
    def test_reject_broad_permissions_hardlinks_and_symlinks(self):
        path = gate.generate_password(self.state)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            gate.generate_password(self.state)
        path.chmod(0o600)
        other = self.state / "other"
        other.hardlink_to(path)
        with self.assertRaises(ValueError):
            gate.generate_password(self.state)
        path.unlink()
        path.symlink_to(other)
        with self.assertRaises(ValueError):
            gate.generate_password(self.state)
        self.assertTrue(path.is_symlink())


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        state = Path(self.enterContext(TemporaryDirectory()))
        self.password = gate.generate_password(state).read_text().strip()
        self.gate = gate.OwnerGate(ORIGIN, state)
        self.clock = self.enterContext(patch("gate.monotonic", return_value=100))
        app = web.Application()
        app.router.add_route("*", gate.LOGIN, self.gate.login)
        app.router.add_route("*", gate.LOGOUT, self.gate.logout)

        async def protected(request):
            return web.Response(status=200 if self.gate.session(request) else 401)

        app.router.add_get("/", protected)
        self.client = await self.enterAsyncContext(TestClient(TestServer(app), cookie_jar=DummyCookieJar()))

    async def post(self, password=None, target="/", headers=None):
        return await self.client.post(gate.LOGIN, allow_redirects=False,
                                      headers={"Origin": ORIGIN, **(headers or {})},
                                      data={"password": self.password if password is None else password,
                                            "next": target})

    async def test_form_and_only_allowlisted_destinations(self):
        for value in ["/", "/apps/", "/apps/8700/", "/apps/8899/", "/apps/glide-tasks/"]:
            page = await self.client.get(gate.LOGIN, params={"next": value})
            text = await page.text()
            self.assertEqual(page.status, 200)
            self.assertIn(f'name="next" value="{value}"', text)
            self.assertIn('type="password"', text)
            self.assertNotIn(self.password, text)
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
            response = await self.post(target=value)
            self.assertEqual((response.status, response.headers["Location"]), (303, value))
        for value in ("//elsewhere.test", "https://elsewhere.test/", "/apps/8900/",
                      "/apps/8699/", "/apps/8700/../", '/"><script>', "/apps/8700/\n"):
            page = await self.client.get(gate.LOGIN, params={"next": value})
            self.assertIn('name="next" value="/"', await page.text())
            self.assertEqual((await self.post(target=value)).headers["Location"], "/")

    async def test_secure_cookie_absolute_ttl_and_rotation(self):
        response = await self.post()
        cookie = response.cookies["__Host-aw_entry"]
        self.assertTrue(cookie["secure"] and cookie["httponly"])
        self.assertEqual(cookie["path"], "/")
        self.assertEqual(cookie["samesite"].lower(), "lax")
        self.assertFalse(cookie["domain"])
        self.assertNotIn(self.password, str(response.headers))
        previous = {"Cookie": f"{gate.COOKIE}={cookie.value}"}
        self.assertEqual((await self.client.get("/", headers=previous)).status, 200)
        fresh = (await self.post(headers=previous)).cookies[gate.COOKIE].value
        self.assertNotEqual(cookie.value, fresh)
        self.assertFalse(self.gate.active(cookie.value))
        self.assertFalse(self.gate.active("unrecognized"))
        current = {"Cookie": f"{gate.COOKIE}={fresh}"}
        self.clock.return_value += gate.TTL - 1
        self.assertEqual((await self.client.get("/", headers=current)).status, 200)
        self.clock.return_value += 1
        self.assertEqual((await self.client.get("/", headers=current)).status, 401)
        self.assertFalse(self.gate.active(fresh))

    async def test_same_origin_required_and_logout_revokes(self):
        token = (await self.post()).cookies[gate.COOKIE].value
        cookie = {"Cookie": f"{gate.COOKIE}={token}"}
        for path in (gate.LOGIN, gate.LOGOUT):
            for origin in ({}, {"Origin": "null"}, {"Origin": ORIGIN + ":8444"}):
                response = await self.client.post(path, headers={**cookie, **origin},
                                                  data={"password": self.password}, allow_redirects=False)
                self.assertEqual(response.status, 403)
            bad_method = await self.client.put(path, headers={"Origin": ORIGIN})
            self.assertEqual(bad_method.status, 405)
        self.assertEqual((await self.client.get(gate.LOGOUT)).status, 405)
        self.assertTrue(self.gate.active(token))
        result = await self.client.post(gate.LOGOUT, headers={**cookie, "Origin": ORIGIN}, allow_redirects=False)
        self.assertEqual(result.headers["Location"], gate.LOGIN)
        expired = result.cookies[gate.COOKIE]
        self.assertTrue(expired["secure"] and expired["httponly"])
        self.assertEqual(int(expired["max-age"]), 0)
        self.assertFalse(self.gate.active(token))

    async def test_invalid_forms_and_size_bound(self):
        result = await self.client.post(gate.LOGIN, headers={"Origin": ORIGIN}, json={})
        self.assertEqual(result.status, 415)
        self.assertEqual((await self.post(password="x" * 2048)).status, 413)
        result = await self.client.post(gate.LOGIN, headers={"Origin": ORIGIN},
                                        data=[("password", ""), ("password", self.password)])
        self.assertEqual(result.status, 401)
        self.assertNotIn(self.password, await result.text())
        self.assertFalse(result.cookies)

    async def test_only_last_forwarded_address_counts_and_throttle_expires(self):
        for i in range(gate.PER_CLIENT):
            headers = {"X-Forwarded-For": f"192.0.2.{i}, 2001:db8::1"}
            self.assertEqual((await self.post("wrong", headers=headers)).status, 401)
        limited = await self.post(headers={"X-Forwarded-For": "2001:db8:0:0::1"})
        self.assertEqual(limited.status, 429)
        self.assertEqual(limited.headers["Retry-After"], str(gate.WINDOW))
        self.assertFalse(limited.cookies)
        self.assertEqual((await self.post(headers={"X-Forwarded-For": "192.0.2.1"})).status, 303)
        self.clock.return_value += gate.WINDOW
        self.assertEqual((await self.post(headers=headers)).status, 303)

    async def test_global_limit_and_bounded_sessions(self):
        with patch.object(gate, "MAX_SESSIONS", 2):
            tokens = [(await self.post()).cookies[gate.COOKIE].value for _ in range(3)]
        self.assertEqual([self.gate.active(value) for value in tokens], [False, True, True])
        for i in range(gate.GLOBAL):
            result = await self.post("wrong", headers={"X-Forwarded-For": f"192.0.2.{i}"})
            self.assertEqual(result.status, 401)
        self.assertEqual((await self.post()).status, 429)
        self.clock.return_value += gate.WINDOW
        self.assertEqual((await self.post()).status, 303)
