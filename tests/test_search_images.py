"""Tests for SearXNG image search, URL safety guards, and search helper endpoints."""

import asyncio
import ipaddress
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import chat_helpers
from routes.search import search_routes
from services.search import images as search_images
from services.search import url_guard
from src import local_server, outbound_fetch


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def available_server(monkeypatch):
    monkeypatch.setattr(local_server, "answers", lambda url: True)


def test_image_search_skips_unavailable_local_server(monkeypatch):
    monkeypatch.setattr(search_images, "_get_search_instance", lambda: "http://localhost:8080")
    monkeypatch.setattr(local_server, "answers", lambda url: False)
    monkeypatch.setattr(search_images, "safe_httpx_request", lambda *a, **kw: pytest.fail("sent request"))
    assert search_images.image_search("mountains") == []


def test_image_search_normalizes_rows_and_uses_safe_httpx_request(monkeypatch):
    calls = []

    def fake_safe_request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return _FakeResponse({
            "results": [
                {
                    "title": "Mountain Lake",
                    "img_src": "//cdn.example.com/lake.jpg",
                    "thumbnail_src": "https://thumbs.example.com/lake.jpg",
                    "url": "https://www.example.com/photos/lake",
                    "resolution": "1920x1080",
                    "img_format": "jpeg",
                },
                {
                    "title": "Duplicate image",
                    "img_src": "https://cdn.example.com/lake.jpg",
                    "thumbnail_src": "https://thumbs.example.com/lake-dup.jpg",
                    "url": "https://example.com/dup",
                },
                {
                    "title": "",
                    "img_src": "https://images.example.org/bird.png",
                    "url": "https://example.org/bird",
                    "resolution": "800\u00d7600",
                },
            ]
        })

    monkeypatch.setattr(search_images, "_get_search_instance", lambda: "http://localhost:8080/")
    monkeypatch.setattr(search_images, "_safesearch_for", lambda provider: "1")
    monkeypatch.setattr(search_images, "safe_httpx_request", fake_safe_request)
    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))

    rows = search_images.image_search("mountain lake", count=10, time_filter="week", timeout=9)

    assert len(calls) == 1
    method, url, kwargs = calls[0]
    assert method == "GET"
    assert url == "http://localhost:8080/search"
    assert kwargs["follow_redirects"] is False
    assert kwargs["params"]["categories"] == "images"
    assert kwargs["params"]["time_range"] == "week"
    assert kwargs["timeout"] == 9

    assert len(rows) == 2
    assert rows[0] == {
        "title": "Mountain Lake",
        "image": "https://cdn.example.com/lake.jpg",
        "thumbnail": "https://thumbs.example.com/lake.jpg",
        "page_url": "https://www.example.com/photos/lake",
        "width": 1920,
        "height": 1080,
        "source": "example.com",
        "format": "jpeg",
        "provider": "searxng",
    }
    assert rows[1]["title"] == "Untitled image"
    assert rows[1]["width"] == 800
    assert rows[1]["height"] == 600
    assert rows[1]["thumbnail"] == "https://images.example.org/bird.png"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/secret.png",
        "http://127.1/secret.png",
        "http://2130706433/secret.png",
        "http://0x7f000001/secret.png",
        "http://0177.0.0.1/secret.png",
        "//127.1/secret.png",
        "http://localhost:8000/private.jpg",
        "http://localhost.localdomain/secret.png",
        "http://ip6-localhost/secret.png",
        "http://ip6-loopback/secret.png",
        "http://sub.localhost/img.png",
        "http://searxng:8080/logo.png",
        "http://internal-host/img.png",
        "http://10.0.0.5/internal.png",
        "http://172.16.0.9/lan.jpg",
        "http://192.168.1.1/router.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/cgnat.png",
        "http://[::1]/loopback.png",
        "http://[::ffff:127.0.0.1]/mapped.png",
        "http://[fd00:ec2::254]/imds.png",
        "http://0.0.0.0/zero.png",
        "http://printer.local/image.png",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://api.internal/logo.png",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "data:image/png;base64,AAAA",
    ],
)
def test_image_search_refuses_private_local_and_unsafe_image_urls(monkeypatch, bad_url):
    monkeypatch.setattr(search_images, "_get_search_instance", lambda: "http://localhost:8080")
    monkeypatch.setattr(
        url_guard,
        "check_outbound_url",
        lambda url, **kwargs: (True, "ok") if urlsplit(url).hostname == "cdn.example.com" else (False, "blocked"),
    )
    assert search_images._clean_url(bad_url) == ""
    assert search_routes._clean_public_url(bad_url) == ""

    monkeypatch.setattr(
        search_images,
        "safe_httpx_request",
        lambda *args, **kwargs: _FakeResponse({
            "results": [
                {
                    "title": "Blocked result",
                    "img_src": bad_url,
                    "thumbnail_src": bad_url,
                    "url": bad_url,
                },
                {
                    "title": "Public result",
                    "img_src": "https://cdn.example.com/public.jpg",
                    "thumbnail_src": bad_url,
                    "url": bad_url,
                },
            ]
        }),
    )

    rows = search_images.image_search("test")

    assert len(rows) == 1
    assert rows[0]["title"] == "Public result"
    assert rows[0]["image"] == "https://cdn.example.com/public.jpg"
    assert rows[0]["thumbnail"] == "https://cdn.example.com/public.jpg"
    assert rows[0]["page_url"] == ""


def test_image_search_refuses_hostname_resolving_to_private_ip(monkeypatch):
    monkeypatch.setattr(search_images, "_get_search_instance", lambda: "http://localhost:8080")
    monkeypatch.setattr(
        "src.url_safety._default_resolver",
        lambda host: ["127.0.0.1"] if host == "rebind.example.com" else ["93.184.216.34"],
    )
    assert search_images._clean_url("https://rebind.example.com/secret.png") == ""
    assert search_images._clean_url("https://cdn.example.com/ok.png") == "https://cdn.example.com/ok.png"


def test_image_search_fails_open_on_metadata_instance_or_network_error(monkeypatch):
    # Cloud metadata endpoint configured as SearXNG instance must be blocked by safe_httpx_request.
    monkeypatch.setattr(search_images, "_get_search_instance", lambda: "http://169.254.169.254")
    assert search_images.image_search("cats") == []

    # Missing instance or empty query fails open cleanly.
    monkeypatch.setattr(search_images, "_get_search_instance", lambda: "")
    assert search_images.image_search("cats") == []
    assert search_images.image_search("   ") == []

    # Upstream failure fails open cleanly.
    monkeypatch.setattr(search_images, "_get_search_instance", lambda: "http://localhost:8080")

    def boom(*args, **kwargs):
        raise RuntimeError("SearXNG offline")

    monkeypatch.setattr(search_images, "safe_httpx_request", boom)
    assert search_images.image_search("cats") == []


def test_search_images_route_returns_rows_and_fails_open(monkeypatch):
    app = FastAPI()
    app.include_router(search_routes.setup_search_routes(SimpleNamespace()))
    client = TestClient(app)

    assert client.get("/api/search/images?q=").json() == {"images": [], "query": ""}

    monkeypatch.setattr(
        search_routes,
        "image_search",
        lambda q, count, tf: [{
            "title": "Sample",
            "image": "https://example.com/full.jpg",
            "thumbnail": "https://example.com/thumb.jpg",
            "page_url": "https://example.com/page",
        }],
    )
    ok = client.get("/api/search/images?q=sample&count=9")
    assert ok.status_code == 200
    assert ok.json()["images"][0]["thumbnail"] == "https://example.com/thumb.jpg"

    def fail(*args, **kwargs):
        raise RuntimeError("internal detail should not leak")

    monkeypatch.setattr(search_routes, "image_search", fail)
    err = client.get("/api/search/images?q=sample")
    assert err.status_code == 200
    assert err.json()["images"] == []
    assert "error" in err.json()
    assert "internal detail" not in err.json()["error"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/admin",
        "http://127.1/admin",
        "http://2130706433/admin",
        "http://0x7f000001/admin",
        "http://0177.0.0.1/admin",
        "http://localhost:8000/api/settings",
        "http://localhost.localdomain/admin",
        "http://ip6-localhost/admin",
        "http://ip6-loopback/admin",
        "http://searxng:8080/search",
        "http://internal-host/data",
        "http://10.0.0.1/secret",
        "http://172.16.0.1/secret",
        "http://192.168.1.1/router",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/admin",
        "http://[::ffff:127.0.0.1]/admin",
        "http://service.local/data",
        "http://metadata.google.internal/computeMetadata/v1/",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ],
)
def test_search_page_route_refuses_private_and_local_addresses(monkeypatch, bad_url):
    fetched = []
    monkeypatch.setattr(
        search_routes,
        "fetch_webpage_content",
        lambda url, timeout=8: fetched.append(url) or {"content": "leaked"},
    )

    app = FastAPI()
    app.include_router(search_routes.setup_search_routes(SimpleNamespace()))
    resp = TestClient(app).post("/api/search/page", json={"url": bad_url})

    assert resp.status_code == 200
    body = resp.json()
    assert body["content"] == ""
    assert body["error"]
    assert fetched == []


def test_search_page_route_refuses_hostname_resolving_to_private_ip(monkeypatch):
    monkeypatch.setattr(
        "src.url_safety._default_resolver",
        lambda host: ["127.0.0.1"],
    )
    monkeypatch.setattr(
        outbound_fetch,
        "_resolve_hostname_ips",
        lambda host: [ipaddress.ip_address("127.0.0.1")],
    )

    app = FastAPI()
    app.include_router(search_routes.setup_search_routes(SimpleNamespace()))
    resp = TestClient(app).post("/api/search/page", json={"url": "https://rebind.example.com/article"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["content"] == ""
    assert body["error"]


def test_search_page_route_extracts_and_truncates_public_content(monkeypatch):
    captured = {}

    def fake_fetch(url, timeout=8):
        captured["url"] = url
        captured["timeout"] = timeout
        return {"title": "Public Page", "content": "A" * 4500}

    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    monkeypatch.setattr(search_routes, "fetch_webpage_content", fake_fetch)

    app = FastAPI()
    app.include_router(search_routes.setup_search_routes(SimpleNamespace()))
    resp = TestClient(app).post("/api/search/page", json={"url": "https://example.com/article"})

    assert resp.status_code == 200
    body = resp.json()
    assert captured == {"url": "https://example.com/article", "timeout": 8}
    assert body["title"] == "Public Page"
    assert len(body["content"]) == 4000
    assert body["truncated"] is True


def test_search_query_route_supports_auto_provider_fallback(monkeypatch):
    captured = {}

    def fake_search(query, count=10):
        captured["query"] = query
        captured["count"] = count
        return [{"title": "DuckDuckGo Result", "url": "https://example.org/a", "snippet": "ok"}]

    monkeypatch.setattr(search_routes, "searxng_search_results", fake_search)
    app = FastAPI()
    app.include_router(search_routes.setup_search_routes(SimpleNamespace()))
    client = TestClient(app)

    resp = client.post("/api/search/query", json={"query": "python", "provider": "auto", "count": 20})
    assert resp.status_code == 200
    assert resp.json()["results"][0]["url"] == "https://example.org/a"
    assert captured == {"query": "python", "count": 20}

    bad = client.post("/api/search/query", json={"query": "python", "provider": "bogus"})
    assert bad.status_code == 200
    assert bad.json()["error"] == "Unknown provider"


def test_build_image_results_rejects_relative_and_protocol_relative_urls():
    import subprocess
    script = """
    const fs = require('fs');
    const src = fs.readFileSync('static/js/chatRenderer.js', 'utf8');
    const match = src.match(/function _safeAbsoluteHttpUrl\\([\\s\\S]*?\\n\\}/);
    if (!match) throw new Error('missing _safeAbsoluteHttpUrl');
    const buildMatch = src.match(/export function buildImageResults\\([\\s\\S]*?\\n\\}/);
    if (!buildMatch) throw new Error('missing buildImageResults');
    const uiModule = { esc: (s) => String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])) };
    const fn = new Function('uiModule', match[0] + '\\n' + buildMatch[0].replace(/^export /, '') + '\\nreturn { _safeAbsoluteHttpUrl, buildImageResults };');
    const { _safeAbsoluteHttpUrl, buildImageResults } = fn(uiModule);
    const bad = ['/api/settings', '/api/auth/logout', '//127.0.0.1/x.png', 'javascript:alert(1)', 'data:image/png;base64,AAAA'];
    for (const u of bad) {
      if (_safeAbsoluteHttpUrl(u) !== '') throw new Error('accepted bad url: ' + u);
    }
    const html = buildImageResults([
      { title: 'Rel', thumbnail: '/api/settings', image: '/api/auth/logout', page_url: '/api/settings', source: 'local' },
      { title: 'ProtoRel', thumbnail: '//127.0.0.1/x.png', image: '//127.0.0.1/x.png', page_url: '//127.0.0.1/', source: 'local' },
      { title: 'Good', thumbnail: 'https://cdn.example.com/t.jpg', image: 'https://cdn.example.com/f.jpg', page_url: 'https://example.com/p', source: 'example.com' },
    ]);
    if (html.includes('/api/settings') || html.includes('127.0.0.1')) throw new Error('leaked unsafe url: ' + html);
    if (!html.includes('https://cdn.example.com/t.jpg') || !html.includes('data-image-count="1"')) throw new Error('missing valid image: ' + html);
    console.log('OK');
    """
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr + res.stdout


def test_generate_image_results_respects_flags_and_fails_open(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_IMAGES", "0")
    assert asyncio.run(chat_helpers.generate_image_results("cats")) == []

    monkeypatch.setenv("ODYSSEUS_SPEC_IMAGES", "1")
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: {
        "search_images": True,
        "search_provider": "duckduckgo",
    }.get(key, default))
    assert asyncio.run(chat_helpers.generate_image_results("cats")) == []

    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: {
        "search_images": True,
        "search_provider": "searxng",
    }.get(key, default))
    monkeypatch.setattr(
        "services.search.images.image_search",
        lambda q, count, tf, timeout: [{"title": q, "image": "https://example.com/a.jpg"}],
    )
    rows = asyncio.run(chat_helpers.generate_image_results("cats", count=3))
    assert rows == [{"title": "cats", "image": "https://example.com/a.jpg"}]

    def fail(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr("services.search.images.image_search", fail)
    assert asyncio.run(chat_helpers.generate_image_results("cats")) == []


def test_save_assistant_response_persists_images_metadata():
    saved = []

    class FakeSession:
        model = "test-model"

        def add_message(self, msg):
            saved.append(msg)
            return "msg-1"

    class FakeSessionManager:
        def save_sessions(self):
            pass

    imgs = [{"title": "Cat", "image": "https://example.com/cat.jpg", "thumbnail": "https://example.com/t.jpg"}]
    chat_helpers.save_assistant_response(
        FakeSession(),
        FakeSessionManager(),
        "sess-1",
        "Here are the results.",
        {},
        images=imgs,
    )

    assert len(saved) == 1
    assert saved[0].metadata["images"] == imgs
