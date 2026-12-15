import asyncio
from pathlib import Path

import pytest

import src.live_browser as live_browser_module
from src.live_browser import LiveBrowser, LiveBrowserError, _default_url, normalize_home_url


def test_home_url_normalization():
    assert normalize_home_url("") == ""
    assert normalize_home_url("  ") == ""
    assert normalize_home_url("example.com") == "https://example.com"
    assert normalize_home_url("https://example.com/start") == "https://example.com/start"
    with pytest.raises(LiveBrowserError):
        normalize_home_url("weather tomorrow")
    with pytest.raises(LiveBrowserError):
        normalize_home_url("about:blank")
    with pytest.raises(LiveBrowserError):
        normalize_home_url("x" * 4097)


def test_start_url_uses_saved_home_page():
    browser = LiveBrowser()
    assert browser._start_url().endswith("/") or browser._start_url().startswith("http")
    browser.set_home_url("example.com")
    assert browser._start_url() == "https://example.com"
    browser.set_home_url("")
    assert browser._start_url() == _default_url()


def test_stop_clears_profile_only_when_requested(monkeypatch):
    calls = []
    monkeypatch.setattr(live_browser_module, "_reset_profile_dir", lambda: calls.append("reset"))

    async def run_ok(*args, **kwargs):
        return None

    async def close_stream():
        return None

    async def scenario():
        browser = LiveBrowser()
        browser._run = run_ok
        browser._close_stream = close_stream
        await browser.stop()
        assert calls == []
        browser.set_clear_on_close(True)
        result = await browser.stop()
        assert calls == ["reset"]
        assert result["cleared"] is True
        result = await browser.stop(clear_data=False)
        assert calls == ["reset"]
        assert result["cleared"] is False
        await browser.clear_data()
        assert calls == ["reset", "reset"]

    asyncio.run(scenario())


def test_browser_settings_ui_and_api_wiring():
    root = Path(__file__).resolve().parents[1]
    html = (root / "static/index.html").read_text()
    settings = (root / "static/js/settings.js").read_text()
    assert 'id="settings-browser-home"' in html
    assert 'id="settings-browser-clear-close"' in html
    assert 'id="settings-browser-clear-now"' in html
    assert 'data-settings-panel="browser"' in html
    assert '/api/prefs/browser_home_url' in settings
    assert '/api/prefs/browser_clear_on_close' in settings
    assert '/api/live-browser/clear-data' in settings
    assert 'initBrowserSettings();' in settings
