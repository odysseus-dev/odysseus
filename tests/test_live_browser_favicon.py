import pytest

from routes.live_browser.live_browser_routes import (
    _favicon_target,
    _fetch_favicon,
    _looks_like_image,
    _origin_key,
)


def test_favicon_origin_normalization():
    assert _origin_key('https://example.com/page?q=1') == ('https', 'example.com', 443)
    assert _origin_key('http://127.0.0.1:8080/search') == ('http', '127.0.0.1', 8080)
    assert _origin_key('file:///etc/passwd') is None
    assert _origin_key('http://user:pass@example.com/') == ('http', 'example.com', 80)


def test_favicon_target_is_always_the_root_icon():
    assert _favicon_target('https://example.com/deep/page') == 'https://example.com/favicon.ico'
    assert _favicon_target('http://127.0.0.1:8080/search') == 'http://127.0.0.1:8080/favicon.ico'
    assert _favicon_target('http://[::1]:8080/') == 'http://[::1]:8080/favicon.ico'


def test_favicon_content_must_look_like_an_image():
    assert _looks_like_image(b'\x89PNG\r\n\x1a\nrest', 'image/png')
    assert _looks_like_image(b'<svg xmlns="http://www.w3.org/2000/svg"/>', 'image/svg+xml')
    assert not _looks_like_image(b'<html>not an icon</html>', 'text/html')
    assert not _looks_like_image(b'not an icon', 'image/png')


class _FakeResponse:
    def __init__(self, status_code, headers=None, content=b""):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content


class _FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, *args, **kwargs):
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_favicon_fetch_rejects_cross_origin_redirect(monkeypatch):
    client = _FakeClient([_FakeResponse(302, {"location": "http://evil.test/favicon.ico"})])
    monkeypatch.setattr(
        "routes.live_browser.live_browser_routes.httpx.AsyncClient",
        lambda **kwargs: client,
    )
    assert await _fetch_favicon("http://a.test/favicon.ico", ("http", "a.test", 80)) is None


@pytest.mark.asyncio
async def test_favicon_fetch_rejects_non_image_and_oversized_bodies(monkeypatch):
    client = _FakeClient([
        _FakeResponse(200, {"content-type": "text/html"}, b"<html></html>"),
        _FakeResponse(200, {"content-type": "image/png"}, b"x" * (129 * 1024)),
    ])
    monkeypatch.setattr(
        "routes.live_browser.live_browser_routes.httpx.AsyncClient",
        lambda **kwargs: client,
    )
    assert await _fetch_favicon("http://a.test/favicon.ico", ("http", "a.test", 80)) is None
    assert await _fetch_favicon("http://a.test/favicon.ico", ("http", "a.test", 80)) is None


@pytest.mark.asyncio
async def test_favicon_fetch_accepts_a_same_origin_image(monkeypatch):
    client = _FakeClient([
        _FakeResponse(200, {"content-type": "image/png"}, b"\x89PNG\r\n\x1a\nbody")
    ])
    monkeypatch.setattr(
        "routes.live_browser.live_browser_routes.httpx.AsyncClient",
        lambda **kwargs: client,
    )
    body, content_type = await _fetch_favicon("http://a.test/favicon.ico", ("http", "a.test", 80))
    assert body.startswith(b"\x89PNG")
    assert content_type == "image/png"
