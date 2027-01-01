"""Per-workspace outbound HTTP proxy. Only the host writes the expiry file."""

import asyncio
import ipaddress
import re
import socket
import time
from contextlib import suppress
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

POLICY = Path("/policy/enabled")
MAX_CLIENTS = 64
IDLE_SECONDS = 60
POLL_SECONDS = 0.25
active = 0

# Also exclude transition networks and cloud platform endpoints considered
# global by some Python versions. IPv6 is limited to current global unicast.
V6_UNICAST = ipaddress.ip_network("2000::/3")
EXCLUDED = tuple(map(ipaddress.ip_network, (
    "168.63.129.16/32", "192.0.0.0/24", "192.88.99.0/24",
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20",
)))


def enabled():
    try:
        if not POLICY.is_file() or POLICY.is_symlink():
            return False
        value = POLICY.read_bytes().strip()
        return 0 < len(value) <= 20 and value.isdigit() and int(value) > time.time()
    except OSError:
        return False


def public(address):
    ip = ipaddress.ip_address(address)
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and (ip.version == 4 or ip in V6_UNICAST)
            and not any(ip in network for network in EXCLUDED))


async def connect(host, port):
    loop = asyncio.get_running_loop()
    answers = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                     proto=socket.IPPROTO_TCP)
    # Check the entire answer, then connect directly to the numeric sockaddr.
    # Never let the transport perform a second lookup of the requested name.
    if not answers or not all(public(addr[0]) for *_, addr in answers):
        raise PermissionError
    for family, kind, proto, _, addr in answers:
        if not enabled():
            raise PermissionError
        sock = socket.socket(family, kind, proto)
        sock.setblocking(False)
        try:
            await asyncio.wait_for(loop.sock_connect(sock, addr), timeout=4)
            return await asyncio.open_connection(sock=sock)
        except OSError:
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise ConnectionError


def parse_request(raw):
    lines = raw[:-4].split(b"\r\n")
    method, target, version = lines[0].decode("ascii").split(" ")
    if version not in ("HTTP/1.0", "HTTP/1.1") or not re.fullmatch(r"[!-~]+", target):
        raise ValueError
    tunnel = method == "CONNECT"
    url = urlsplit("//" + target if tunnel else target)
    if (not url.hostname or "@" in url.netloc or "#" in target or "%" in url.netloc
            or "\\" in target or url.netloc.endswith(":")
            or not re.fullmatch(r"[a-z0-9.:-]{1,253}", url.hostname)):
        raise ValueError
    if tunnel:
        if url.netloc != target or url.port != 443:
            raise PermissionError
        return url.hostname, 443, None, 0
    if url.scheme != "http" or url.port not in (None, 80) or not re.fullmatch("[A-Z]+", method):
        raise PermissionError

    # Forward one HTTP request, rewriting the authority and dropping proxy
    # credentials, connection-specific headers and ambiguous body framing.
    headers = []
    skip = {b"host", b"connection", b"proxy-connection", b"proxy-authorization",
            b"keep-alive", b"te", b"trailer", b"upgrade", b"content-length"}
    length = None
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        name, value = name.lower(), value.strip(b" \t")
        if (not sep or not re.fullmatch(rb"[a-z0-9-]+", name)
                or re.search(rb"[\x00-\x08\x0a-\x1f\x7f]", value)):
            raise ValueError
        if name == b"transfer-encoding":
            raise ValueError
        if name == b"connection":
            skip.update(token.strip().lower() for token in value.split(b","))
        if name == b"content-length":
            if length is not None or not value.isdigit() or len(value) > 16:
                raise ValueError
            length = int(value)
        headers.append((name, value))
    path = (url.path or "/") + ("?" + url.query if url.query else "")
    out = [f"{method} {path} HTTP/1.1".encode(), f"Host: {url.netloc}".encode(),
           b"Connection: close"]
    out.extend(k + b": " + v for k, v in headers if k not in skip)
    if length is not None:
        out.append(f"Content-Length: {length}".encode())
    return url.hostname, 80, b"\r\n".join(out) + b"\r\n\r\n", length or 0


async def handle(reader, client):
    global active
    if active >= MAX_CLIENTS:
        client.write(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n")
        client.close()
        return
    active += 1
    status = None
    upstream = watchdog = upload = None
    last = time.monotonic()
    owner = asyncio.current_task()

    async def watch():
        while True:
            await asyncio.sleep(POLL_SECONDS)
            if not enabled() or time.monotonic() - last > IDLE_SECONDS:
                # Discard buffered data too, including during a stalled write.
                client.transport.abort()
                if upstream:
                    upstream.transport.abort()
                owner.cancel()
                return

    async def pump(src, dst, count=None):
        nonlocal last
        try:
            while count is None or count > 0:
                data = await src.read(min(65536, count) if count is not None else 65536)
                if not data:
                    if dst is upstream:
                        dst.write_eof()
                    return
                if count is not None:
                    count -= len(data)
                last = time.monotonic()
                dst.write(data)
                await dst.drain()
        except OSError:
            dst.close()

    try:
        async with asyncio.timeout(10):
            raw = await reader.readuntil(b"\r\n\r\n")
        if not enabled():
            raise PermissionError
        host, port, request, length = parse_request(raw)
        watchdog = asyncio.create_task(watch())
        async with asyncio.timeout(12):
            response, upstream = await connect(host, port)
        if not enabled():
            raise PermissionError
        if request is None:
            client.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            length = None
        else:
            upstream.write(request)
        upload = asyncio.create_task(pump(reader, upstream, length))
        await pump(response, client)
    except PermissionError:
        status = HTTPStatus.FORBIDDEN
    except (ValueError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
        status = HTTPStatus.BAD_REQUEST
    except OSError:
        status = HTTPStatus.BAD_GATEWAY
    finally:
        active -= 1
        for task in (watchdog, upload):
            if task:
                task.cancel()
        if upstream:
            upstream.close()
        if status and not client.is_closing():
            client.write(f"HTTP/1.1 {status.value} {status.phrase}\r\nConnection: close\r\n\r\n".encode())
        client.close()
        for task in (watchdog, upload):
            if task:
                with suppress(asyncio.CancelledError):
                    await task


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 3128, limit=32768,
                                        backlog=MAX_CLIENTS)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
