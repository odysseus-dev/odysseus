"""Behavioral regression tests for connection-time SSRF pinning and URL validation."""

import http.server
import socket
import threading

import pytest
from fastapi import HTTPException

from routes import cookbook_routes
from services.youtube.youtube_handler import is_youtube_url
from src.caldav_sync import _google_caldav_events_url
from src.url_safety import OutboundAddressBlocked, SafeOutboundBackend, safe_httpx_request


class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect-meta":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
            return
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def local_http_server():
    server = http.server.HTTPServer(("127.0.0.1", 0), _LoopbackHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_safe_httpx_request_allows_local_loopback_when_configured_and_blocks_in_strict_mode(local_http_server):
    resp = safe_httpx_request("GET", f"{local_http_server}/health", block_private=False, timeout=5)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}

    with pytest.raises(OutboundAddressBlocked):
        safe_httpx_request("GET", f"{local_http_server}/health", block_private=True, timeout=5)


def test_safe_httpx_request_does_not_follow_redirect_to_metadata(local_http_server):
    resp = safe_httpx_request("GET", f"{local_http_server}/redirect-meta", block_private=False, timeout=5)
    assert resp.status_code == 302
    assert resp.headers["location"].startswith("http://169.254.169.254/")


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://[FD00:0EC2:0000:0000:0000:0000:0000:0254]/latest/meta-data/",
        "https://[fd00:ec2::254]:443/latest/api/token",
        "http://[::ffff:169.254.169.254]/",
        "http://[64:ff9b::169.254.169.254]/",
        "http://[fe80::1]/",
        "http://0.0.0.0/",
        "file:///etc/passwd",
        "gopher://127.0.0.1:11211/",
        "http://127.0.0.1/\r\nX-Injected: 1",
    ],
)
def test_safe_httpx_request_rejects_metadata_and_non_http_schemes(bad_url):
    with pytest.raises((OutboundAddressBlocked, ValueError)):
        safe_httpx_request("GET", bad_url, block_private=False, timeout=2)


def test_safe_outbound_backend_blocks_dns_rebinding_to_metadata(monkeypatch):
    backend = SafeOutboundBackend(block_private=False)

    def fake_getaddrinfo(host, port, family=0, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(OutboundAddressBlocked):
        backend.connect_tcp("rebind.example", 80, timeout=1.0)


def test_safe_outbound_backend_blocks_dns_rebinding_to_ipv6_imds(monkeypatch):
    import ipaddress
    from src import caldav_sync, chat_helpers

    backend = SafeOutboundBackend(block_private=False)

    def fake_getaddrinfo(host, port, family=0, type=0):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00:ec2::254", port, 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(OutboundAddressBlocked):
        backend.connect_tcp("rebind6.example", 80, timeout=1.0)

    assert chat_helpers._is_ip_safe_local(ipaddress.ip_address("fd00:ec2::254")) is False
    assert chat_helpers._is_ip_safe_local(ipaddress.ip_address("fd12:3456::1")) is True
    assert chat_helpers._is_safe_local_host("[fd00:ec2::254]") is False

    monkeypatch.setenv("ODYSSEUS_ALLOW_PRIVATE_CALDAV", "1")
    with pytest.raises(ValueError, match="not allowed"):
        caldav_sync._validate_caldav_address(ipaddress.ip_address("fd00:ec2::254"))


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", True),
        ("https://youtu.be/dQw4w9WgXcQ", True),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", True),
        ("https://evil.com/?q=youtube.com", False),
        ("https://notyoutube.com/watch?v=1", False),
        ("https://youtube.com.evil.example/watch?v=1", False),
        ("javascript:alert('youtube.com')", False),
    ],
)
def test_is_youtube_url_requires_exact_youtube_host(url, expected):
    assert is_youtube_url(url) is expected


def test_google_caldav_events_url_rejects_lookalike_suffix_host():
    assert _google_caldav_events_url("https://apidata.googleusercontent.com/caldav/v2/me/user") == (
        "https://apidata.googleusercontent.com/caldav/v2/me/events"
    )
    assert _google_caldav_events_url("https://evilgoogleusercontent.com/caldav/v2/me/user") is None


@pytest.mark.asyncio
async def test_cookbook_hf_latest_rejects_injected_pipeline_query():
    router = cookbook_routes.setup_cookbook_routes()
    endpoint = next(r.endpoint for r in router.routes if r.path == "/api/cookbook/hf-latest")
    with pytest.raises(HTTPException) as exc:
        await endpoint(pipeline="text-generation&author=evil", owner="alice")
    assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "addr_str",
    [
        "100.64.0.1",
        "100.127.255.254",
        "::ffff:100.64.0.1",
        "64:ff9b::100.64.0.1",
        "2002:a9fe:a9fe::1",
        "2002:6440:0001::1",
        "2001:0000:4136:e378:8000:63bf:5601:5601",
    ],
)
def test_cgnat_and_ipv6_transition_addresses_blocked_consistently(addr_str):
    import ipaddress
    from src import caldav_sync, outbound_fetch, url_safety, url_security, webhook_manager

    ip = ipaddress.ip_address(addr_str)
    assert url_safety._classify(ip, block_private=True) is not None
    assert outbound_fetch._is_private_address(ip) is True
    assert webhook_manager._ip_is_private(ip) is True
    assert url_security._blocked_ip(ip) is True
    with pytest.raises(ValueError):
        caldav_sync._validate_caldav_address(ip)


@pytest.mark.parametrize(
    "transition_meta",
    [
        "http://[2002:a9fe:a9fe::1]/",
        "http://[2002:6440:0001::1]/",
        "http://[2001:0000:4136:e378:8000:63bf:5601:5601]/",
    ],
)
def test_ipv6_transition_metadata_blocked_even_with_block_private_false(transition_meta):
    with pytest.raises(OutboundAddressBlocked):
        safe_httpx_request("GET", transition_meta, block_private=False, timeout=2)


def test_model_endpoint_lockdown_blocks_loopback_at_connect_time(local_http_server, monkeypatch):
    from routes import model_routes
    from src import llm_core

    monkeypatch.setenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "false")
    res_open = model_routes._ping_endpoint(f"{local_http_server}/v1", timeout=2.0)
    assert res_open["reachable"] is True

    monkeypatch.setenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "true")
    res_locked = model_routes._ping_endpoint(f"{local_http_server}/v1", timeout=2.0)
    assert res_locked["reachable"] is False

    with pytest.raises(OutboundAddressBlocked):
        llm_core.httpx_get_kimi_aware(f"{local_http_server}/v1/models", headers={}, timeout=2.0)

    with pytest.raises(OutboundAddressBlocked):
        model_routes._probe_google_models(f"{local_http_server}/v1beta", timeout=2)


def test_carddav_lockdown_blocks_loopback_at_connect_time(local_http_server, monkeypatch):
    from routes.contacts import contacts_routes

    monkeypatch.setenv("CARDDAV_BLOCK_PRIVATE_IPS", "true")
    assert contacts_routes._fetch_via_report({"url": f"{local_http_server}/ab/"}, None) is None


@pytest.mark.asyncio
async def test_safe_async_transport_blocks_dns_rebinding_and_allows_local_when_permitted(local_http_server, monkeypatch):
    import asyncio
    import httpx
    from src.url_safety import SafeAsyncTransport

    async with httpx.AsyncClient(
        transport=SafeAsyncTransport(block_private=False),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        r = await client.get(f"{local_http_server}/health", timeout=5)
        assert r.status_code == 200
        assert r.json() == {"ok": True}

    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    async with httpx.AsyncClient(
        transport=SafeAsyncTransport(block_private=False),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        with pytest.raises(OutboundAddressBlocked):
            await client.get("http://rebind.example/health", timeout=2)


def test_caldav_build_dav_client_enforces_connect_time_pinning(monkeypatch):
    from src import caldav_sync

    client = caldav_sync._build_dav_client("https://cal.example/dav/", "u", "p")
    assert client.session.max_redirects == 0
    assert client.session.trust_env is False

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", port))]

    monkeypatch.setattr(caldav_sync.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.delenv("ODYSSEUS_ALLOW_PRIVATE_CALDAV", raising=False)
    with pytest.raises(ValueError, match="Private CalDAV IPs"):
        client.session.get("http://rebind-cal.example/dav/", timeout=2)


def test_patched_httpx_method_outside_pytest_still_uses_pinned_transport(local_http_server, monkeypatch):
    import httpx

    calls = []

    def _wrapped_get(*args, **kwargs):
        calls.append(args)
        raise AssertionError("pinned transport was skipped for a wrapped httpx.get")

    monkeypatch.setattr(httpx, "get", _wrapped_get)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    port = local_http_server.rsplit(":", 1)[1]
    with pytest.raises(OutboundAddressBlocked):
        safe_httpx_request("GET", f"http://localhost:{port}/health", block_private=True, timeout=5)
    assert calls == []


def test_patched_httpx_method_under_pytest_cannot_bypass_pinned_transport(
    local_http_server, monkeypatch
):
    import httpx

    calls = []
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/x.py::test_y (call)")
    port = local_http_server.rsplit(":", 1)[1]
    with pytest.raises(OutboundAddressBlocked):
        safe_httpx_request(
            "GET", f"http://localhost:{port}/health", block_private=True, timeout=5
        )
    assert calls == []


def test_safe_httpx_request_allows_explicit_test_client_injection():
    import httpx
    from src.url_safety import SafeSyncTransport

    sentinel = object()
    observed = {}

    class FakeClient:
        def __init__(self, *, transport, follow_redirects, trust_env):
            observed.update(
                transport=transport,
                follow_redirects=follow_redirects,
                trust_env=trust_env,
            )

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            observed.update(method=method, url=url, kwargs=kwargs)
            return sentinel

    class FakeHttpx:
        Client = FakeClient
        Response = httpx.Response
        create_ssl_context = staticmethod(httpx.create_ssl_context)

    result = safe_httpx_request(
        "POST",
        "https://example.test/resource",
        httpx_module=FakeHttpx,
        follow_redirects=True,
        timeout=7,
    )

    assert result is sentinel
    assert isinstance(observed["transport"], SafeSyncTransport)
    assert observed["follow_redirects"] is True
    assert observed["trust_env"] is False
    assert observed["method"] == "POST"
    assert observed["url"] == "https://example.test/resource"
    assert observed["kwargs"] == {"timeout": 7}
