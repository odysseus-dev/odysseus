from src.live_browser import _clean_url, _default_url, _search_base


def test_free_text_becomes_search_query(monkeypatch):
    monkeypatch.setenv("SEARXNG_INSTANCE", "http://searx.test:8080")
    assert _clean_url("is sweden big?") == "http://searx.test:8080/search?q=is+sweden+big%3F"
    assert _clean_url("weather tomorrow") == "http://searx.test:8080/search?q=weather+tomorrow"
    assert _clean_url("weather") == "http://searx.test:8080/search?q=weather"


def test_hosts_and_urls_are_not_searched(monkeypatch):
    monkeypatch.setenv("SEARXNG_INSTANCE", "http://searx.test:8080")
    assert _clean_url("example.com") == "https://example.com"
    assert _clean_url("example.com/path") == "https://example.com/path"
    assert _clean_url("http://example.com/x") == "http://example.com/x"
    assert _clean_url("localhost:8080") == "http://localhost:8080"
    assert _clean_url("127.0.0.1:9000") == "http://127.0.0.1:9000"


def test_about_blank_is_a_control_url_not_a_host():
    assert _clean_url("about:blank") == "about:blank"
    assert _clean_url("ABOUT:BLANK") == "about:blank"


def test_default_url_uses_search_base(monkeypatch):
    monkeypatch.setenv("SEARXNG_INSTANCE", "http://searx.test:8080/")
    assert _default_url() == "http://searx.test:8080"


def test_closing_last_tab_loads_start_page_and_refreshes_frame():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src/live_browser.py").read_text()
    assert 'if "last tab" not in str(exc).lower():' in src
    assert 'await self._run("open", self._start_url(), timeout=_OPEN_TIMEOUT)' in src
    assert "await self._capture_frame()" in src


def test_default_search_base_uses_ipv4_loopback(monkeypatch):
    monkeypatch.delenv("SEARXNG_INSTANCE", raising=False)
    monkeypatch.setattr("src.live_browser.local_server.answers", lambda url: True)
    assert _search_base() == "http://127.0.0.1:8080"
    assert _default_url() == "http://127.0.0.1:8080"


def test_odysseus_closes_the_browser_it_opened_when_it_stops(monkeypatch):
    import asyncio
    from src.live_browser import LiveBrowser

    browser, calls = LiveBrowser(), []

    async def run(*args, **_kwargs):
        calls.append(args)
        return {}
    monkeypatch.setattr(browser, "_run", run)
    monkeypatch.setattr(browser, "_clear_on_close", False)
    asyncio.run(browser.shutdown())
    assert calls == []
    browser._port = 1234
    asyncio.run(browser.shutdown())
    assert calls == [("close",)]
