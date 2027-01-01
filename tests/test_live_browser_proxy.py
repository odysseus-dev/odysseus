"""The browser panel may only reach public addresses, redirects included."""

import asyncio
import socket

import pytest

import src.live_browser as lb
from src.live_browser_proxy import CLOSED_PROXY, LiveBrowserProxy


async def _website(answer: bytes):
    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(answer)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _ask(proxy: LiveBrowserProxy, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
    writer.write(request)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()


OK = b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nsecret"


def _run(scenario):
    async def main():
        site, port = await _website(OK)
        proxy = LiveBrowserProxy(lambda: scenario.allowed(port))
        await proxy.start()
        try:
            return await scenario(proxy, port)
        finally:
            await proxy.close()
            site.close()

    return asyncio.run(main())


def _scenario(allowed=lambda port: None):
    def wrap(function):
        function.allowed = allowed
        return function

    return wrap


@pytest.mark.parametrize("request_text", [
    "GET http://127.0.0.1:{port}/ HTTP/1.1\r\nHost: public.example\r\n\r\n",
    "CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n",
    "CONNECT localhost:{port} HTTP/1.1\r\n\r\n",
    "GET http://169.254.169.254/latest/meta-data HTTP/1.1\r\n\r\n",
    "CONNECT 192.168.1.1:443 HTTP/1.1\r\n\r\n",
    "CONNECT [::1]:{port} HTTP/1.1\r\n\r\n",
])
def test_private_addresses_are_refused(request_text):
    @_scenario()
    async def scenario(proxy, port):
        return await _ask(proxy, request_text.format(port=port).encode())

    answer = _run(scenario)
    assert answer.startswith(b"HTTP/1.1 403 ")
    assert b"secret" not in answer


def test_a_public_name_that_points_to_a_private_address_is_refused(monkeypatch):
    real = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        return real("127.0.0.1" if host == "rebind.example" else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    @_scenario()
    async def scenario(proxy, port):
        return await _ask(proxy, f"CONNECT rebind.example:{port} HTTP/1.1\r\n\r\n".encode())

    assert _run(scenario).startswith(b"HTTP/1.1 403 ")


def test_only_the_configured_search_server_stays_reachable():
    @_scenario(allowed=lambda port: ("127.0.0.1", port))
    async def scenario(proxy, port):
        return (await _ask(proxy, f"GET http://127.0.0.1:{port}/search?q=x HTTP/1.1\r\n\r\n".encode()),
                await _ask(proxy, f"GET http://127.0.0.1:{port + 1}/ HTTP/1.1\r\n\r\n".encode()))

    allowed, other_port = _run(scenario)
    assert allowed == OK
    assert other_port.startswith(b"HTTP/1.1 403 ")


@pytest.mark.parametrize("request_text", ["GET / HTTP/1.1", "GET ftp://example.com/ HTTP/1.1", "CONNECT example.com HTTP/1.1", "x"])
def test_anything_but_a_proxy_request_is_refused(request_text):
    @_scenario()
    async def scenario(proxy, _port):
        return await _ask(proxy, request_text.encode() + b"\r\n\r\n")

    assert _run(scenario).startswith(b"HTTP/1.1 400 ")


def test_the_browser_always_gets_a_proxy(monkeypatch):
    monkeypatch.setenv("AGENT_BROWSER_ARGS", "--lang=en,--proxy-bypass-list=*,--no-proxy-server")
    env = lb.LiveBrowser().command_env()
    assert env["AGENT_BROWSER_PROXY"] == CLOSED_PROXY
    assert env["AGENT_BROWSER_PROXY_BYPASS"] == "<-loopback>"
    args = env["AGENT_BROWSER_ARGS"].split(",")
    assert "--lang=en" in args
    assert not [arg for arg in args if arg.startswith(("--proxy-", "--no-proxy"))]


@pytest.mark.parametrize("address", ["http://127.0.0.1:7000", "localhost:7000", "http://10.0.0.5/", "http://169.254.169.254/"])
def test_a_typed_private_address_is_refused_with_a_reason(monkeypatch, address):
    monkeypatch.setenv("SEARXNG_INSTANCE", "http://127.0.0.1:8080")
    with pytest.raises(lb.LiveBrowserError, match="cannot open this address"):
        lb.check_address(address)
    lb.check_address("http://127.0.0.1:8080/search?q=x")
