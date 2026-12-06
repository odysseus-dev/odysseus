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
