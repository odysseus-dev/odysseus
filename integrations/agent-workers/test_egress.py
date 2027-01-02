"""Local proxy tests. Public addresses are fixtures, never contacted."""

import asyncio
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import egress


def answer(address, port=443):
    return socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port)


class PolicyTests(unittest.TestCase):
    def test_ranges(self):
        for addr in ("0.0.0.0", "127.1.2.3", "10.0.0.1", "172.31.1.1", "192.168.1.1",
                     "100.64.0.1", "100.127.255.254", "100.100.100.200", "169.254.169.254",
                     "168.63.129.16", "192.0.0.8", "192.88.99.1", "198.18.0.1", "203.0.113.1",
                     "224.0.0.1", "255.255.255.255", "::", "::1", "fe80::1", "ff02::1",
                     "fd7a:115c:a1e0::1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "2002:7f00:1::",
                     "2001:db8::1", "3fff::1"):
            with self.subTest(addr=addr):
                self.assertFalse(egress.public(addr))
        self.assertTrue(egress.public("1.1.1.1"))
        self.assertTrue(egress.public("2606:4700:4700::1111"))

    def test_invalid_destinations_and_framing(self):
        for line in (b"CONNECT x:80", b"CONNECT x:3128", b"CONNECT x:443/path",
                     b"GET https://x/", b"GET http://x:8000/", b"GET http://x@x/",
                     b"GET http://[fe80::1%25iface]/", b"POST /"):
            with self.subTest(line=line), self.assertRaises((PermissionError, ValueError)):
                egress.parse_request(line + b" HTTP/1.1\r\n\r\n")
        for fields in (b"Transfer-Encoding: chunked", b"Content-Length: 1\r\nContent-Length: 2",
                       b"Content-Length: -1", b"Host : x", b"X-Test: foo\nHost: x"):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                egress.parse_request(b"POST http://a/ HTTP/1.1\r\n" + fields + b"\r\n\r\n")


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.policy = Path(temp.name) / "enabled"
        self.enterContext(patch.object(egress, "POLICY", self.policy))
        self.policy.write_text(str(int(time.time()) + 60))
        self.proxy = await self.listen(egress.handle)

    async def listen(self, handler):
        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        await self.enterAsyncContext(server)
        return server.sockets[0].getsockname()

    async def request(self, raw):
        reader, client = await asyncio.open_connection(*self.proxy)
        self.addCleanup(client.close)
        client.write(raw + b"\r\n\r\n")
        return reader, client

    async def test_closed_without_current_grant(self):
        with patch.object(egress, "connect") as dial:
            self.policy.unlink()
            for value in (None, "", "no", "1", "1_999_999_999", "9999999999.9"):
                if value is not None:
                    self.policy.write_text(value)
                reader, _ = await self.request(b"GET http://a/ HTTP/1.1")
                self.assertIn(b"403", await asyncio.wait_for(reader.read(), 2))
            dial.assert_not_called()

    async def test_mixed_dns_denied(self):
        loop = asyncio.get_running_loop()
        with (patch.object(loop, "getaddrinfo", return_value=[answer("1.1.1.1"), answer("10.0.0.1")]),
              patch.object(loop, "sock_connect") as dial):
            with self.assertRaises(PermissionError):
                await egress.connect("example.test", 443)
            dial.assert_not_called()

    async def test_pinned_address(self):
        loop = asyncio.get_running_loop()
        resolve = AsyncMock(side_effect=[[answer("1.1.1.1")], [answer("127.0.0.1")]])
        with (patch.object(loop, "getaddrinfo", resolve),
              patch.object(loop, "sock_connect") as dial,
              patch.object(asyncio, "open_connection") as streams):
            await egress.connect("example.test", 443)
            resolve.assert_awaited_once()
            sock, address = dial.await_args.args
            sock.close()
            self.assertEqual(address, ("1.1.1.1", 443))
            streams.assert_awaited_once_with(sock=sock)

    async def test_single_http_request(self):
        received = []

        async def origin(r, w):
            received.append(await r.readuntil(b"\r\n\r\n"))
            received.append(await r.readexactly(3))
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            w.close()

        addr = await self.listen(origin)

        async def local(*args):
            return await asyncio.open_connection(*addr)

        with patch.object(egress, "connect", side_effect=local) as dial:
            reader, client = await self.request(
                b"POST http://example.test/a?q=1 HTTP/1.1\r\nHost: ignored\r\n"
                b"Connection: keep-alive, X-Skip\r\nX-Skip: 1\r\nProxy-Authorization: test\r\n"
                b"Content-Length: 3")
            client.write(b"abc")
            self.assertTrue((await asyncio.wait_for(reader.read(), 2)).endswith(b"ok"))
            dial.assert_awaited_once_with("example.test", 80)
        self.assertEqual(received, [b"POST /a?q=1 HTTP/1.1\r\nHost: example.test\r\n"
                                    b"Connection: close\r\nContent-Length: 3\r\n\r\n", b"abc"])

    async def open_tunnel(self):
        async def echo(r, w):
            while data := await r.read(64):
                w.write(data)
            w.close()

        addr = await self.listen(echo)

        async def local(*args):
            return await asyncio.open_connection(*addr)

        with patch.object(egress, "connect", side_effect=local) as dial:
            reader, client = await self.request(b"CONNECT example.test:443 HTTP/1.1")
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            self.assertIn(b"200", header)
            dial.assert_awaited_once_with("example.test", 443)
            client.write(b"ping")
            self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 2), b"ping")
        return reader

    async def test_active_tunnel_revocation(self):
        reader = await self.open_tunnel()
        self.policy.unlink()
        self.assertEqual(await asyncio.wait_for(reader.read(), 1.5), b"")

    async def test_active_tunnel_expiry(self):
        reader = await self.open_tunnel()
        self.policy.write_text(str(int(time.time()) - 1))
        self.assertEqual(await asyncio.wait_for(reader.read(), 1.5), b"")

    async def test_idle_timeout(self):
        reader = await self.open_tunnel()
        with patch.object(egress, "IDLE_SECONDS", 0.1):
            self.assertEqual(await asyncio.wait_for(reader.read(), 1.5), b"")

    async def test_concurrency_limit(self):
        reader = await self.open_tunnel()
        with patch.object(egress, "MAX_CLIENTS", 1):
            second, writer = await asyncio.open_connection(*self.proxy)
            self.addCleanup(writer.close)
            self.assertIn(b"503", await asyncio.wait_for(second.read(), 1.5))
        self.policy.unlink()
        self.assertEqual(await asyncio.wait_for(reader.read(), 1.5), b"")


if __name__ == "__main__":
    unittest.main()
