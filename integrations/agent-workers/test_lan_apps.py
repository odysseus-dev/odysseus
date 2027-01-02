"""Exercise LAN setup, authorization, and listener lifecycle without any LAN access."""

import asyncio
from base64 import b64decode, b64encode
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import ssl
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from connect import run
import lan_apps as lan


CIDR = "192.168.0.25/24"
IP = "192.168.0.25"
HOST = IP + ":8699"


class Setup(unittest.TestCase):
    def test_restrict_to_private_host_addresses(self):
        for item in (CIDR, "10.4.3.2/8", "172.31.12.1/20"):
            self.assertEqual(str(lan._interface(item)), item)
        for item in (IP, "192.168.0.0/24", "10.0.0.255/24", "192.168.1.1/8",
                     "172.32.1.1/20", "100.92.1.1/24", "127.0.0.1/8", "::1/128",
                     "169.254.0.1/16", "0.0.0.0/0", "8.8.8.8/24"):
            with self.subTest(item=item), self.assertRaises(ValueError):
                lan._interface(item)

    @unittest.skipUnless(os.name == "posix" and os.geteuid() == 0 and shutil.which("openssl"),
                         "requires local root-owned files and OpenSSL")
    def test_private_certificate_password_rotation_and_disable(self):
        state = Path(self.enterContext(TemporaryDirectory()))
        folder = state / "lan-apps"
        stdout = self.enterContext(redirect_stdout(StringIO()))

        def command(*args):
            if args[0] == "ip":
                return json.dumps([{"addr_info": [{"local": IP, "prefixlen": 24}]}])
            self.assertEqual(args[:2], ("openssl", "req"))
            return run(*args)

        commands = self.enterContext(patch("lan_apps.run", side_effect=command))
        for mismatched in ("192.168.0.133/24", IP + "/16"):
            with self.assertRaisesRegex(ValueError, "assigned"):
                lan.prepare(state, mismatched)
        self.assertIsNone(lan._settings(folder))
        lan.prepare(state, CIDR)
        raw = lan._settings(folder)
        for path in (folder, *folder.iterdir()):
            self.assertFalse(path.stat().st_mode & 0o077)
        secret = json.loads(raw)["password"]
        self.assertNotIn(secret, stdout.getvalue())
        self.assertNotIn(secret, str(commands.mock_calls))
        self.assertIn("credentials.conf", stdout.getvalue())
        self.assertIn("SHA-256", stdout.getvalue())
        address, auth, context = lan._configure(folder, raw)
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(str(address), CIDR)
        self.assertEqual(b64decode(auth.removeprefix(b"Basic ")).decode(), "owner:" + secret)
        names = run("openssl", "x509", "-in", str(folder / "server.crt"), "-ext", "subjectAltName", "-noout")
        self.assertIn("IP Address:" + IP, names)
        lan.prepare(state, CIDR)
        self.assertNotEqual(secret, json.loads(lan._settings(folder))["password"])
        (folder / "credentials.conf").chmod(0o644)
        with self.assertRaises(ValueError):
            lan._settings(folder)
        lan.prepare(state, "off")
        self.assertIsNone(lan._settings(folder))
        self.assertFalse(list(folder.iterdir()))


class Listener(unittest.IsolatedAsyncioTestCase):
    async def test_bind_exact_host_real_peer_and_credential_gate(self):
        dispatch = AsyncMock(return_value=web.Response(text="OK"))
        auth = "Basic " + b64encode(b"owner:test-password").decode()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with patch("lan_apps.web.TCPSite") as site:
            site.return_value.start = AsyncMock()
            runner = await lan._listen(lan._interface(CIDR), auth.encode(), tls, "8699", dispatch)
        self.addAsyncCleanup(runner.cleanup)
        site.assert_called_once_with(runner, IP, 8699, ssl_context=tls)
        handle = next(iter(runner.app.router.routes())).handler

        async def request(peer="192.168.0.4", host=HOST, credential=auth, extra=()):
            transport = Mock()
            transport.get_extra_info.side_effect = lambda key, *a: (peer, 443) if key == "peername" else None
            headers = [("Host", host), ("X-Forwarded-For", "192.168.0.4"),
                       ("Tailscale-User-Login", "owner"), *extra]
            if credential:
                headers.append(("Authorization", credential))
            return await handle(make_mocked_request("GET", "/", headers=headers, transport=transport))

        for options in ({"peer": "192.168.1.4"}, {"peer": "::1"}, {"host": IP + ":8700"}, {"host": "localhost:8699"},
                        {"extra": [("Host", HOST)]}):
            with self.assertRaises(web.HTTPForbidden):
                await request(**options)
        for options in ({"credential": None}, {"credential": "Basic invalid"},
                        {"extra": [("Authorization", auth)]}):
            with self.assertRaises(web.HTTPUnauthorized) as error:
                await request(**options)
            self.assertTrue(error.exception.headers["WWW-Authenticate"].startswith("Basic "))
        dispatch.assert_not_awaited()
        self.assertEqual((await request()).text, "OK")
        forwarded, hostname, port = dispatch.await_args.args
        self.assertEqual((hostname, port), (IP, "8699"))
        self.assertNotIn("Authorization", forwarded.headers)
        self.assertNotIn("Tailscale-User-Login", forwarded.headers)
        self.assertNotIn("X-Forwarded-For", forwarded.headers)

    async def test_publish_retire_reconfigure_disable_and_cancel(self):
        state = Path(self.enterContext(TemporaryDirectory()))
        settings = self.enterContext(patch("lan_apps._settings", return_value=b"first"))
        self.enterContext(patch("lan_apps._configure", return_value=(None, None, None)))
        self.enterContext(patch("lan_apps.POLL", .005))
        active = {}

        async def listen(address, auth, tls, port, dispatch):
            self.assertNotIn(port, active)
            runner = Mock(cleanup=AsyncMock(side_effect=lambda: active.pop(port)))
            active[port] = runner
            return runner

        async def until(predicate):
            async with asyncio.timeout(3):
                while not predicate():
                    await asyncio.sleep(.005)

        self.enterContext(patch("lan_apps._listen", side_effect=listen))
        task = asyncio.create_task(lan.watch(state, AsyncMock()))
        try:
            await until(lambda: set(active) == {"8699"})
            old = active["8699"]
            registry = state / "standalone.conf"
            registry.write_text(json.dumps({"8701": "a" * 24, "8700": None}))
            await until(lambda: set(active) == {"8699", "8701"})
            registry.write_text('{"8701": null}')
            await until(lambda: set(active) == {"8699"})
            self.assertIs(old, active["8699"])
            settings.return_value = b"rotated"
            await until(lambda: "8699" in active and active["8699"] is not old)
            settings.return_value = None
            await until(lambda: not active)
            settings.return_value = b"enabled"
            await until(lambda: "8699" in active)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(active)
