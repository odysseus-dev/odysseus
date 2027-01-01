import asyncio
import base64
import os
import socket
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from routes import link_preview_routes as preview
from src.api_token_capabilities import ALL_API_TOKEN_SCOPES, authorize_api_token_route
from src.url_safety import SafeAsyncTransport

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
)
_GIF_1X1 = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")


@pytest.fixture(autouse=True)
def _clear_preview_cache():
    preview._cache.clear()
    yield
    preview._cache.clear()


def _make_client(monkeypatch, *, authenticated: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(preview.setup_link_preview_routes())
    if authenticated:
        monkeypatch.setattr(preview, "require_user", lambda request: "alice")
    else:
        def _deny(request):
            raise HTTPException(status_code=401, detail="Authentication required")

        monkeypatch.setattr(preview, "require_user", _deny)
    return TestClient(app)


def test_normalize_url_strips_fragment_and_rejects_unsafe_links():
    assert preview._normalize_url(
        "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/#lightbox"
    ) == "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/"

    for bad in (
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user:pw@example.com/",
        "https://example.com/bad\r\nHeader: x",
        "",
    ):
        with pytest.raises(preview.PreviewError):
            preview._normalize_url(bad)


def test_extract_preview_reads_open_graph_metadata(monkeypatch):
    monkeypatch.setattr(preview, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    html = """
    <html><head>
      <title>Fallback title</title>
      <meta property="og:title" content="A fair assessment">
      <meta property="og:description" content="A post about AI art.">
      <meta property="og:image" content="/preview.png">
      <meta property="og:site_name" content="Reddit">
    </head></html>
    """
    data = preview._extract_preview(
        html,
        "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/",
    )
    assert data["title"] == "A fair assessment"
    assert data["description"] == "A post about AI art."
    assert data["image"] == "https://www.reddit.com/preview.png"
    assert data["site_name"] == "Reddit"


def test_generic_blocked_title_falls_back_to_the_url_slug(monkeypatch):
    monkeypatch.setattr(preview, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    data = preview._extract_preview(
        "<html><head><title>Reddit</title></head></html>",
        "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/",
    )
    assert data["title"] == "A fair assessment"
    assert data["image"] is None


def test_extract_preview_falls_back_to_title_and_drops_unsafe_image(monkeypatch):
    monkeypatch.setattr(preview, "check_outbound_url", lambda url, **kwargs: (False, "private"))
    data = preview._extract_preview(
        '<html><head><title>Example page</title>'
        '<meta property="og:image" content="http://127.0.0.1/secret.png"></head></html>',
        "https://example.com/article",
    )
    assert data["title"] == "Example page"
    assert data["image"] is None


def test_extract_preview_drops_credentialed_image_url(monkeypatch):
    monkeypatch.setattr(preview, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    data = preview._extract_preview(
        '<html><head><title>Example page</title>'
        '<meta property="og:image" content="https://user:pw@cdn.example.com/a.png"></head></html>',
        "https://example.com/article",
    )
    assert data["image"] is None


@pytest.mark.asyncio
async def test_fetch_preview_uses_safe_async_transport_strict_mode(monkeypatch):
    observed = {}

    class _FakeStream:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield b"<html><head><title>Pinned Page</title></head></html>"

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            observed.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url):
            observed["request"] = (method, url)
            return _FakeStream()

    monkeypatch.setattr(preview.httpx, "AsyncClient", _FakeAsyncClient)
    data = await preview._fetch_preview("https://93.184.216.34/article")

    assert data["title"] == "Pinned Page"
    assert isinstance(observed["transport"], SafeAsyncTransport)
    assert observed["transport"]._pool._network_backend.block_private is True
    assert observed["follow_redirects"] is False
    assert observed["trust_env"] is False
    assert observed["request"] == ("GET", "https://93.184.216.34/article")


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:8080/admin",
        "http://[::1]/",
        "http://localhost/",
        "http://sub.localhost/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://10.0.0.1/",
        "http://172.16.0.5/",
        "http://192.168.1.1/",
        "http://100.64.0.1/",
        "http://[::ffff:127.0.0.1]/",
        "http://[64:ff9b::127.0.0.1]/",
        "http://[64:ff9b::169.254.169.254]/",
        "http://0.0.0.0/",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ],
)
def test_preview_endpoint_refuses_private_local_and_metadata_addresses(monkeypatch, blocked_url):
    client = _make_client(monkeypatch)
    resp = client.get("/api/link-preview", params={"url": blocked_url})
    assert resp.status_code == 400
    assert preview._cache == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/admin",
        "http://10.0.0.5/internal",
        "http://192.168.1.10/router",
        "http://100.64.0.1/cgnat",
        "//127.0.0.1/proto-relative",
        "file:///etc/passwd",
        "https://user:pw@93.184.216.34/creds",
    ],
)
async def test_fetch_preview_refuses_redirects_to_disallowed_targets(monkeypatch, redirect_target):
    requested = []

    class _FakeStream:
        def __init__(self, status_code, headers):
            self.status_code = status_code
            self.headers = headers

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield b""

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            assert kwargs.get("follow_redirects") is False
            assert kwargs.get("trust_env") is False
            assert isinstance(kwargs.get("transport"), SafeAsyncTransport)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url):
            requested.append(url)
            if url == "https://93.184.216.34/start":
                return _FakeStream(302, {"location": redirect_target})
            raise AssertionError(f"Should never connect to disallowed redirect target: {url}")

    monkeypatch.setattr(preview.httpx, "AsyncClient", _FakeAsyncClient)
    with pytest.raises(preview.PreviewAddressBlocked):
        await preview._fetch_preview("https://93.184.216.34/start")
    assert requested == ["https://93.184.216.34/start"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rebound_ips",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["93.184.216.34", "10.0.0.5"],
    ],
)
async def test_dns_rebinding_between_check_and_fetch_is_blocked_before_connect(
    monkeypatch, rebound_ips
):
    """A hostname that looks public during a check then resolves private at fetch time
    must be blocked at connect time inside SafeAsyncTransport with zero TCP connects."""
    import httpcore

    dns_answers = iter([["93.184.216.34"], rebound_ips])
    connect_calls = []

    def _sync_resolver(_host):
        return next(dns_answers)

    ok, _ = preview.check_outbound_url(
        "http://rebind.example/page", block_private=True, resolver=_sync_resolver
    )
    assert ok is True

    loop = asyncio.get_running_loop()

    async def _rebound_getaddrinfo(host, port, **kwargs):
        ips = next(dns_answers)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in ips
        ]

    async def _spy_connect_tcp(self, host, port, **kwargs):
        connect_calls.append((host, port))
        raise AssertionError(f"TCP connect attempted to disallowed target: {host}:{port}")

    monkeypatch.setattr(loop, "getaddrinfo", _rebound_getaddrinfo)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", _spy_connect_tcp)

    with pytest.raises(preview.PreviewAddressBlocked):
        await preview._fetch_preview("http://rebind.example/page")
    assert connect_calls == []


@pytest.mark.asyncio
async def test_dns_rebinding_single_lookup_pins_vetted_public_ip(monkeypatch):
    """When DNS changes from a public IP to a private IP between lookup 1 and lookup 2,
    SafeAsyncTransport resolves once and connects only to the vetted public IP."""
    import httpcore

    lookups = []
    connect_targets = []
    answers = iter(["93.184.216.34", "127.0.0.1"])

    loop = asyncio.get_running_loop()

    async def _flipping_getaddrinfo(host, port, **kwargs):
        lookups.append(host)
        ip = next(answers)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    class _StopAfterPin(OSError):
        pass

    async def _spy_connect_tcp(self, host, port, **kwargs):
        connect_targets.append((host, port))
        raise _StopAfterPin("stop after verifying pinned IP")

    monkeypatch.setattr(loop, "getaddrinfo", _flipping_getaddrinfo)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", _spy_connect_tcp)

    with pytest.raises(_StopAfterPin):
        await preview._fetch_preview("http://flip.example/article")

    assert lookups == ["flip.example"]
    assert connect_targets == [("93.184.216.34", 80)]


@pytest.mark.asyncio
async def test_redirect_to_hostname_resolving_private_is_blocked_at_connect_time(monkeypatch):
    """A public page redirecting to a hostname that resolves to a private IP must
    be blocked by SafeAsyncTransport before opening a socket to the private target."""
    import httpcore

    connect_targets = []
    real_transport_cls = SafeAsyncTransport

    class _RedirectThenRealTransport(httpx.AsyncBaseTransport):
        def __init__(self, *, block_private=True, **kwargs):
            self._inner = real_transport_cls(block_private=block_private, **kwargs)

        async def handle_async_request(self, request):
            if str(request.url) == "http://93.184.216.34/start":
                return httpx.Response(302, headers={"location": "http://rebind-hop.example/final"})
            return await self._inner.handle_async_request(request)

        async def aclose(self):
            await self._inner.aclose()

    loop = asyncio.get_running_loop()

    async def _private_hop_getaddrinfo(host, port, **kwargs):
        assert host == "rebind-hop.example"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    async def _spy_connect_tcp(self, host, port, **kwargs):
        connect_targets.append((host, port))
        raise AssertionError(f"Should not connect to {host}:{port}")

    monkeypatch.setattr(preview, "SafeAsyncTransport", _RedirectThenRealTransport)
    monkeypatch.setattr(loop, "getaddrinfo", _private_hop_getaddrinfo)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", _spy_connect_tcp)

    with pytest.raises(preview.PreviewAddressBlocked):
        await preview._fetch_preview("http://93.184.216.34/start")
    assert connect_targets == []


def test_preview_endpoint_returns_400_on_dns_rebinding_and_does_not_cache(monkeypatch):
    async def _blocked(_url):
        raise preview.PreviewAddressBlocked("Link cannot be previewed: loopback address blocked")

    monkeypatch.setattr(preview, "_fetch_preview", _blocked)
    client = _make_client(monkeypatch)
    resp = client.get("/api/link-preview", params={"url": "https://rebind.example/page"})
    assert resp.status_code == 400
    assert preview._cache == {}


@pytest.mark.asyncio
async def test_fetch_preview_follows_public_redirect_and_enforces_limits(monkeypatch):
    class _FakeStream:
        def __init__(self, status_code, headers, chunks=()):
            self.status_code = status_code
            self.headers = headers
            self._chunks = chunks

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            for chunk in self._chunks:
                yield chunk

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url):
            if url == "https://93.184.216.34/old":
                return _FakeStream(301, {"location": "https://1.1.1.1/new"})
            if url == "https://1.1.1.1/new":
                big_chunk = b"x" * (preview._MAX_HTML_BYTES + 4096)
                return _FakeStream(
                    200,
                    {"content-type": "text/html; charset=utf-8"},
                    chunks=[
                        b'<html><head><meta property="og:title" content="Moved Page"></head><body>',
                        big_chunk,
                        b"</body></html>",
                    ],
                )
            if url == "https://1.1.1.1/pdf":
                return _FakeStream(200, {"content-type": "application/pdf"}, chunks=[b"%PDF-1.4"])
            if url.startswith("https://1.1.1.1/loop"):
                return _FakeStream(302, {"location": "https://1.1.1.1/loop"})
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(preview.httpx, "AsyncClient", _FakeAsyncClient)
    data = await preview._fetch_preview("https://93.184.216.34/old")
    assert data["url"] == "https://1.1.1.1/new"
    assert data["title"] == "Moved Page"

    with pytest.raises(preview.PreviewError, match="web page"):
        await preview._fetch_preview("https://1.1.1.1/pdf")

    with pytest.raises(preview.PreviewError, match="Too many redirects"):
        await preview._fetch_preview("https://1.1.1.1/loop")


@pytest.mark.asyncio
async def test_fetch_preview_and_image_enforce_overall_timeout_on_slow_page(monkeypatch):
    """A trickle server sending small chunks faster than the per-read timeout must
    still be cut off by the overall fetch deadline and close its upstream stream."""
    events = []

    class _SlowStream:
        def __init__(self, content_type: str, chunk: bytes):
            self.status_code = 200
            self.headers = {"content-type": content_type}
            self._chunk = chunk

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            events.append("stream_closed")
            return False

        async def aiter_bytes(self):
            for _ in range(50):
                yield self._chunk
                await asyncio.sleep(0.06)

    class _SlowAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            events.append("client_closed")
            return False

        def stream(self, method, url):
            if url.endswith(".png"):
                return _SlowStream("image/png", b"\x89PNG\r\n\x1a\n")
            return _SlowStream("text/html; charset=utf-8", b"<html> ")

    monkeypatch.setattr(preview, "_FETCH_TOTAL_TIMEOUT", 0.2)
    monkeypatch.setattr(preview.httpx, "AsyncClient", _SlowAsyncClient)

    started = time.monotonic()
    with pytest.raises(preview.PreviewError, match="timed out"):
        await preview._fetch_preview("https://93.184.216.34/slow")
    assert time.monotonic() - started < 1.0
    assert events == ["stream_closed", "client_closed"]

    events.clear()
    started = time.monotonic()
    with pytest.raises(preview.PreviewError, match="timed out"):
        await preview._fetch_preview_image("https://93.184.216.34/slow.png")
    assert time.monotonic() - started < 1.0
    assert events == ["stream_closed", "client_closed"]

    client = _make_client(monkeypatch)
    resp = client.get("/api/link-preview", params={"url": "https://93.184.216.34/slow"})
    assert resp.status_code == 200
    assert resp.json()["unavailable"] is True

    img_resp = client.get(
        "/api/link-preview/image", params={"url": "https://93.184.216.34/slow.png"}
    )
    assert img_resp.status_code == 400


def test_preview_endpoint_requires_user_and_denies_api_tokens_by_default(monkeypatch):
    decision = authorize_api_token_route("GET", "/api/link-preview", ALL_API_TOKEN_SCOPES)
    assert decision.allowed is False
    img_decision = authorize_api_token_route(
        "GET", "/api/link-preview/image", ALL_API_TOKEN_SCOPES
    )
    assert img_decision.allowed is False

    client = _make_client(monkeypatch, authenticated=False)
    resp = client.get("/api/link-preview", params={"url": "https://example.com"})
    assert resp.status_code == 401
    img_resp = client.get(
        "/api/link-preview/image", params={"url": "https://example.com/cover.png"}
    )
    assert img_resp.status_code == 401


def test_preview_endpoint_rewrites_image_to_same_origin_proxy(monkeypatch):
    async def _ok(_url):
        return {
            "url": "https://example.com/post",
            "title": "Post",
            "description": "Summary",
            "image": "https://cdn.example.com/cover.png",
            "site_name": "Example",
        }

    monkeypatch.setattr(preview, "_fetch_preview", _ok)
    client = _make_client(monkeypatch)
    resp = client.get("/api/link-preview", params={"url": "https://example.com/post"})
    assert resp.status_code == 200
    body = resp.json()
    expected_proxy = (
        "/api/link-preview/image?url="
        + quote("https://cdn.example.com/cover.png", safe="")
    )
    assert body["image"] == expected_proxy
    # Cached response must not double-wrap the proxy URL.
    cached = client.get("/api/link-preview", params={"url": "https://example.com/post"})
    assert cached.status_code == 200
    assert cached.json()["image"] == expected_proxy


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1/a.png",
        "http://[::1]/a.png",
        "http://localhost/a.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/a.png",
        "http://192.168.1.1/a.png",
        "http://100.64.0.1/a.png",
        "http://[64:ff9b::127.0.0.1]/a.png",
        "file:///etc/passwd",
    ],
)
def test_preview_image_endpoint_refuses_private_local_and_metadata_addresses(
    monkeypatch, blocked_url
):
    client = _make_client(monkeypatch)
    resp = client.get("/api/link-preview/image", params={"url": blocked_url})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_fetch_preview_image_uses_pinned_transport_and_validates_redirects(monkeypatch):
    observed = {}
    requested = []

    class _FakeStream:
        def __init__(self, status_code, headers, chunks=()):
            self.status_code = status_code
            self.headers = headers
            self._chunks = chunks

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            for chunk in self._chunks:
                yield chunk

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            observed.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url):
            requested.append(url)
            if url == "https://93.184.216.34/redirect-private":
                return _FakeStream(302, {"location": "http://127.0.0.1/secret.png"})
            if url == "https://93.184.216.34/redirect-public":
                return _FakeStream(302, {"location": "https://1.1.1.1/cover.png"})
            if url == "https://1.1.1.1/cover.png":
                return _FakeStream(200, {"content-type": "image/png"}, chunks=[_PNG_1X1])
            if url == "https://1.1.1.1/vector.svg":
                return _FakeStream(
                    200, {"content-type": "image/svg+xml"}, chunks=[b"<svg></svg>"]
                )
            if url == "https://1.1.1.1/fake.png":
                return _FakeStream(
                    200, {"content-type": "image/png"}, chunks=[b"<html>not png</html>"]
                )
            if url == "https://1.1.1.1/huge.png":
                return _FakeStream(
                    200,
                    {"content-type": "image/png"},
                    chunks=[_PNG_1X1, b"0" * (preview._MAX_IMAGE_BYTES + 1)],
                )
            raise AssertionError(f"Unexpected image URL: {url}")

    monkeypatch.setattr(preview.httpx, "AsyncClient", _FakeAsyncClient)

    with pytest.raises(preview.PreviewAddressBlocked):
        await preview._fetch_preview_image("https://93.184.216.34/redirect-private")
    assert requested == ["https://93.184.216.34/redirect-private"]
    assert isinstance(observed["transport"], SafeAsyncTransport)
    assert observed["transport"]._pool._network_backend.block_private is True
    assert observed["follow_redirects"] is False
    assert observed["trust_env"] is False

    body, mime = await preview._fetch_preview_image("https://93.184.216.34/redirect-public")
    assert body == _PNG_1X1
    assert mime == "image/png"

    with pytest.raises(preview.PreviewError, match="unsupported content type"):
        await preview._fetch_preview_image("https://1.1.1.1/vector.svg")

    with pytest.raises(preview.PreviewError, match="raster image"):
        await preview._fetch_preview_image("https://1.1.1.1/fake.png")

    with pytest.raises(preview.PreviewError, match="maximum size"):
        await preview._fetch_preview_image("https://1.1.1.1/huge.png")


@pytest.mark.asyncio
async def test_fetch_preview_image_blocks_dns_rebinding_before_connect(monkeypatch):
    import httpcore

    connect_calls = []
    loop = asyncio.get_running_loop()

    async def _private_getaddrinfo(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    async def _spy_connect_tcp(self, host, port, **kwargs):
        connect_calls.append((host, port))
        raise AssertionError(f"TCP connect attempted to {host}:{port}")

    monkeypatch.setattr(loop, "getaddrinfo", _private_getaddrinfo)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", _spy_connect_tcp)

    with pytest.raises(preview.PreviewAddressBlocked):
        await preview._fetch_preview_image("http://rebind-img.example/cover.png")
    assert connect_calls == []


def test_preview_image_endpoint_sets_hardening_headers(monkeypatch):
    async def _ok(_url):
        return _PNG_1X1, "image/png"

    monkeypatch.setattr(preview, "_fetch_preview_image", _ok)
    client = _make_client(monkeypatch)
    resp = client.get(
        "/api/link-preview/image", params={"url": "https://cdn.example.com/cover.png"}
    )
    assert resp.status_code == 200
    assert resp.content == _PNG_1X1
    assert resp.headers["content-type"].startswith("image/png")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-security-policy"] == (
        "default-src 'none'; sandbox; frame-ancestors 'none'"
    )


def test_preview_image_endpoint_preserves_sandbox_through_security_headers_middleware(
    monkeypatch,
):
    from core.middleware import SecurityHeadersMiddleware

    async def _ok(_url):
        return _GIF_1X1, "image/gif"

    monkeypatch.setattr(preview, "require_user", lambda request: "alice")
    monkeypatch.setattr(preview, "_fetch_preview_image", _ok)

    for root_path in ("", "/odysseus"):
        app = FastAPI()
        app.add_middleware(SecurityHeadersMiddleware)
        app.include_router(preview.setup_link_preview_routes())

        @app.get("/plain")
        async def plain():
            return {"ok": True}

        with TestClient(app, root_path=root_path) as client:
            img_resp = client.get(
                "/api/link-preview/image",
                params={"url": "https://images.test/cover.gif"},
            )
            assert img_resp.status_code == 200
            assert img_resp.content == _GIF_1X1
            assert img_resp.headers["content-type"] == "image/gif"
            assert img_resp.headers["x-content-type-options"] == "nosniff"
            assert img_resp.headers["x-frame-options"] == "DENY"
            assert img_resp.headers["content-security-policy"] == (
                "default-src 'none'; sandbox; frame-ancestors 'none'"
            )

            plain_resp = client.get("/plain")
            assert plain_resp.status_code == 200
            assert plain_resp.headers["x-frame-options"] == "DENY"
            assert plain_resp.headers["content-security-policy"].startswith(
                "default-src 'self';"
            )
            assert "sandbox" not in plain_resp.headers["content-security-policy"]


def test_link_preview_browser_regressions():
    """Browser regression coverage for all four review findings across desktop and mobile:
    1. No automatic preview fetches while reading a chat (including setImagesAsLinks(true)).
    2. Preview thumbnails load strictly via same-origin /api/link-preview/image; zero direct
       third-party image or favicon requests.
    3. Fragment links (#notes-more-...) and same-origin app navigation work on click/dblclick.
    4. Open link preserves the original URL (including fragments) and matches displayed host.
    """
    pw_mod = pytest.importorskip("playwright.sync_api")
    root = Path(__file__).resolve().parents[1]
    origin = "https://chat.test"
    launch_kwargs = {"headless": True, "args": ["--disable-dev-shm-usage", "--no-sandbox"]}
    if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"):
        launch_kwargs["executable_path"] = os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"]

    with pw_mod.sync_playwright() as pw:
        browser = pw.chromium.launch(**launch_kwargs)
        try:
            for width, height in ((1440, 900), (390, 844)):
                page = browser.new_page(
                    viewport={"width": width, "height": height},
                    service_workers="block",
                )
                preview_requests = []
                proxy_image_requests = []
                foreign_requests = []
                errors = []

                def handle(route):
                    req = route.request
                    parsed = urlsplit(req.url)
                    if parsed.hostname != "chat.test":
                        foreign_requests.append(req.url)
                        return route.abort()
                    if parsed.path == "/":
                        return route.fulfill(
                            content_type="text/html",
                            headers={
                                "Content-Security-Policy": (
                                    "img-src 'self' data: blob:; connect-src 'self'"
                                )
                            },
                            body=(
                                '<div id="chat-history"><div class="msg">'
                                '<div class="body"></div></div></div>'
                            ),
                        )
                    if (
                        parsed.path.startswith("/static/")
                        and ".." not in parsed.path
                        and parsed.path.endswith((".js", ".mjs", ".css"))
                    ):
                        return route.fulfill(
                            path=str(root / parsed.path.lstrip("/")),
                            content_type=(
                                "text/css"
                                if parsed.path.endswith(".css")
                                else "application/javascript"
                            ),
                        )
                    if parsed.path == "/api/link-preview":
                        target = parse_qs(parsed.query)["url"][0]
                        preview_requests.append(target)
                        if "news.test" in target:
                            return route.fulfill(
                                json={
                                    "url": "https://destination.test/story",
                                    "image": "https://images.test/cover.gif",
                                    "title": "Story",
                                    "site_name": "destination.test",
                                }
                            )
                        return route.fulfill(
                            json={
                                "url": target.split("#", 1)[0],
                                "image": None,
                                "title": "Docs Page",
                                "site_name": "docs.test",
                            }
                        )
                    if parsed.path == "/api/link-preview/image":
                        proxy_image_requests.append(parse_qs(parsed.query)["url"][0])
                        return route.fulfill(content_type="image/gif", body=_GIF_1X1)
                    return route.fulfill(status=404, body="not found")

                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on(
                    "console",
                    lambda msg: errors.append(msg.text) if msg.type == "error" else None,
                )
                page.on(
                    "response",
                    lambda r: errors.append(f"{r.status} {r.url}") if r.status >= 400 else None,
                )
                page.route("**/*", handle)
                page.goto(origin, wait_until="domcontentloaded")
                page.set_default_timeout(5000)
                page.add_style_tag(url="/static/css/03-agent-chat.css")
                page.evaluate(
                    "async () => { window.md = await import('/static/js/markdown.js');"
                    " await import('/static/js/linkPreview.js'); }"
                )
                page.evaluate(
                    """(src) => {
                        md.setImagesAsLinks(true);
                        const body = document.querySelector('.body');
                        body.innerHTML = md.mdToHtml(src)
                            + '<p><a id="same-origin-nav" href="https://chat.test/panel">App Panel</a></p>';
                        window._sameOriginClicks = 0;
                        const nav = document.getElementById('same-origin-nav');
                        nav.addEventListener('click', (e) => {
                            e.preventDefault();
                            window._sameOriginClicks += 1;
                        });
                    }""",
                    "![Photo](https://photo.test/sample.png)\n\n"
                    "[Article](https://news.test/story#section) "
                    "[Anchor](https://docs.test/page#chapter) "
                    "[Credentials](https://demo:sample@docs.test/private#secret)\n\n"
                    "[More](#notes-more-abc123)\n\n"
                    "<!-- ody-more-notes:abc123\nMore notes here\n-->",
                )

                # 1. Idle wait must trigger zero preview or third-party requests.
                page.wait_for_timeout(2600)
                assert preview_requests == []
                assert proxy_image_requests == []
                assert foreign_requests == []

                # 3. Internal #notes-more expander and same-origin links remain functional.
                page.locator('a[href="#notes-more-abc123"]').click()
                page.wait_for_timeout(350)
                assert page.locator(".more-list-expanded.is-open").count() == 1
                assert page.locator(".link-preview-pop:visible").count() == 0
                assert preview_requests == []

                page.locator("#same-origin-nav").click()
                page.locator("#same-origin-nav").dblclick()
                page.wait_for_timeout(350)
                assert page.evaluate("window._sameOriginClicks") >= 1
                assert page.locator(".link-preview-pop:visible").count() == 0
                assert preview_requests == []

                # 2 & 4. Explicit click on redirected external link loads media via same-origin proxy,
                # omits fragment from metadata request, preserves original href + fragment,
                # and displays matching host.
                page.get_by_text("Article", exact=True).click()
                page.locator(".link-preview-pop").wait_for(state="visible", timeout=3000)
                page.wait_for_function(
                    "() => document.querySelector('.link-preview-title')?.textContent === 'Story'",
                    timeout=3000,
                )
                assert preview_requests == ["https://news.test/story"]
                assert proxy_image_requests == ["https://images.test/cover.gif"]
                assert foreign_requests == []
                assert (
                    page.locator(".link-preview-open").get_attribute("href")
                    == "https://news.test/story#section"
                )
                assert (
                    page.locator(".link-preview-media").get_attribute("href")
                    == "https://news.test/story#section"
                )
                assert page.locator(".link-preview-site").inner_text() == "news.test"
                assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
                page.keyboard.press("Escape")
                assert page.locator(".link-preview-pop").is_hidden()

                # 4. Fragment omitted from metadata request, preserved on navigation controls,
                # and zero direct favicon requests when image is None.
                page.get_by_text("Anchor", exact=True).click()
                page.locator(".link-preview-pop").wait_for(state="visible", timeout=3000)
                page.wait_for_function(
                    "() => document.querySelector('.link-preview-title')?.textContent === 'Docs Page'",
                    timeout=3000,
                )
                assert preview_requests == [
                    "https://news.test/story",
                    "https://docs.test/page",
                ]
                assert (
                    page.locator(".link-preview-open").get_attribute("href")
                    == "https://docs.test/page#chapter"
                )
                assert (
                    page.locator(".link-preview-media").get_attribute("href")
                    == "https://docs.test/page#chapter"
                )
                assert page.locator(".link-preview-site").inner_text() == "docs.test"
                assert foreign_requests == []
                page.keyboard.press("Escape")
                assert page.locator(".link-preview-pop").is_hidden()

                # 5. Credentialed URL skips metadata fetch completely while keeping navigation intact.
                page.get_by_text("Credentials", exact=True).click()
                page.locator(".link-preview-pop").wait_for(state="visible", timeout=3000)
                page.wait_for_timeout(350)
                assert preview_requests == [
                    "https://news.test/story",
                    "https://docs.test/page",
                ]
                assert (
                    page.locator(".link-preview-open").get_attribute("href")
                    == "https://demo:sample@docs.test/private#secret"
                )
                assert (
                    page.locator(".link-preview-media").get_attribute("href")
                    == "https://demo:sample@docs.test/private#secret"
                )
                assert page.locator(".link-preview-site").inner_text() == "docs.test"
                assert "demo" not in page.locator(".link-preview-pop").inner_text()
                assert "sample" not in page.locator(".link-preview-pop").inner_text()
                assert foreign_requests == []
                page.keyboard.press("Escape")
                assert page.locator(".link-preview-pop").is_hidden()
                assert errors == []
                page.close()
        finally:
            browser.close()


def test_chat_links_open_preview_before_navigation():
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/linkPreview.js").read_text(encoding="utf-8")
    app = (root / "static/app.js").read_text(encoding="utf-8")
    sw = (root / "static/sw.js").read_text(encoding="utf-8")

    assert "event.target.closest('.msg .body a[href]')" in js
    assert "fetch('/api/link-preview?url='" in js
    assert "Open link" in js
    assert '<a class="link-preview-media" target="_blank"' in js
    assert "link-preview-media-open" in js
    assert "event.preventDefault()" in js
    assert "addEventListener('dblclick'" in js
    assert "anchor.target = '_blank'" in js
    assert "window.open" not in js
    assert "import './js/linkPreview.js';" in app
    assert "'/static/js/linkPreview.js'" in sw


def test_link_preview_open_action_is_rendered_above_media():
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/linkPreview.js").read_text(encoding="utf-8")
    css = (root / "static/css/03-agent-chat.css").read_text(encoding="utf-8")
    assert js.index("link-preview-open") < js.index("link-preview-media")
    open_rule = css.split(".link-preview-open {", 1)[1].split("}", 1)[0]
    assert "border-bottom:" in open_rule
    assert "border-top:" not in open_rule
