"""Address check for everything the browser panel loads.

Chrome resolves names and follows redirects by itself, so a check of the typed
address alone would miss redirects, page resources and names that change their
address. The panel's browser therefore gets this proxy on loopback as its only
way out. It connects through ``SafeAsyncOutboundBackend``, which looks a name up
once, refuses private and internal addresses, and connects to the address it
checked.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from urllib.parse import urlsplit

from src.url_safety import OutboundAddressBlocked, SafeAsyncOutboundBackend

logger = logging.getLogger(__name__)

_MAX_HEAD = 64 * 1024
_HEAD_TIMEOUT = 30
_CONNECT_TIMEOUT = 15
_CHUNK = 64 * 1024
# Discard port: nothing answers there, so a browser started without the proxy
# running loads nothing instead of loading everything.
CLOSED_PROXY = "http://127.0.0.1:9"


def origin_of(url: str) -> tuple[str, int] | None:
    """Host and port of an http(s) address."""
    try:
        parts = urlsplit(str(url or "").strip())
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return None
        return parts.hostname.lower(), parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        return None


class LiveBrowserProxy:
    """HTTP proxy on 127.0.0.1 that only reaches public addresses.

    ``allowed_origin`` returns the one private host and port that stays
    reachable: the search server the administrator configured.
    """

    def __init__(self, allowed_origin) -> None:
        self._allowed_origin = allowed_origin
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task] = set()

    @property
    def url(self) -> str:
        if self._server is None or not self._server.sockets:
            return CLOSED_PROXY
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=_MAX_HEAD)

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._clients):
            task.cancel()
        if self._clients:
            await asyncio.wait(list(self._clients), timeout=3)

    async def _connect(self, host: str, port: int):
        allowed = await asyncio.to_thread(self._allowed_origin)
        backend = SafeAsyncOutboundBackend(block_private=(host.lower(), port) != allowed)
        return await backend.connect_tcp(host, port, timeout=_CONNECT_TIMEOUT)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            await self._serve(reader, writer)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Live browser proxy connection ended: %s", exc)
        finally:
            self._clients.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    async def _serve(self, reader, writer) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _HEAD_TIMEOUT)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            return
        request_line, _, header_block = head[:-4].partition(b"\r\n")
        try:
            method, target, version = request_line.decode("ascii").split(" ")
            tunnel = method == "CONNECT"
            parts = urlsplit(f"//{target}" if tunnel else target)
            host, port = parts.hostname, parts.port
            if not host or (tunnel and not port) or (not tunnel and parts.scheme.lower() != "http"):
                raise ValueError("not a proxy request")
        except ValueError:
            await self._refuse(writer, 400, "Bad proxy request")
            return
        try:
            upstream = await self._connect(host, port or 80)
        except OutboundAddressBlocked as exc:
            logger.warning("Live browser blocked %s: %s", host, exc)
            await self._refuse(writer, 403, "Odysseus blocked this address because it is on a private or internal network.")
            return
        except Exception as exc:
            logger.debug("Live browser could not reach %s: %s", host, exc)
            await self._refuse(writer, 502, "The website could not be reached.")
            return
        try:
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                # One request per connection, so that a later request for another
                # host cannot travel over a connection opened for this one.
                kept = [line for line in header_block.split(b"\r\n") if line and line.split(b":", 1)[0].strip().lower()
                        not in {b"connection", b"proxy-connection", b"proxy-authorization", b"keep-alive"}]
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                await upstream.write(b"\r\n".join(
                    [f"{method} {path} {version}".encode("ascii"), *kept, b"Connection: close", b"", b""]))
            await self._relay(reader, writer, upstream)
        finally:
            with contextlib.suppress(Exception):
                await upstream.aclose()

    @staticmethod
    async def _refuse(writer, status: int, message: str) -> None:
        reason = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway"}[status]
        body = message.encode("utf-8")
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii") + body)
        await writer.drain()

    @staticmethod
    async def _relay(reader, writer, upstream) -> None:
        async def upload():
            while data := await reader.read(_CHUNK):
                await upstream.write(data)

        async def download():
            while data := await upstream.read(_CHUNK):
                writer.write(data)
                await writer.drain()

        sending, receiving = asyncio.create_task(upload()), asyncio.create_task(download())
        try:
            await asyncio.wait({sending, receiving}, return_when=asyncio.FIRST_COMPLETED)
            if sending.done() and sending.exception() is not None:
                # The website stopped reading; its answer can still be on the way.
                await asyncio.wait({receiving}, timeout=10)
        finally:
            for task in (sending, receiving):
                task.cancel()
            await asyncio.gather(sending, receiving, return_exceptions=True)
