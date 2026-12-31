import asyncio
import socket
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from routes import link_preview_routes as preview
from src.api_token_capabilities import ALL_API_TOKEN_SCOPES, authorize_api_token_route
from src.url_safety import SafeAsyncTransport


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


def test_preview_endpoint_requires_user_and_denies_api_tokens_by_default(monkeypatch):
    decision = authorize_api_token_route("GET", "/api/link-preview", ALL_API_TOKEN_SCOPES)
    assert decision.allowed is False

    client = _make_client(monkeypatch, authenticated=False)
    resp = client.get("/api/link-preview", params={"url": "https://example.com"})
    assert resp.status_code == 401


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
