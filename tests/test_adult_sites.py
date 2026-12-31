import json
import re
from pathlib import Path

import pytest

from src.adult_sites import (
    ADULT_BLOCK_MESSAGE,
    is_adult_host,
    is_adult_url,
    route_patterns,
)
from src.live_browser import LiveBrowser

ROOT = Path(__file__).resolve().parents[1]


def test_adult_host_matching_handles_subdomains_and_tlds():
    assert is_adult_url("https://www.pornhub.com/watch/1")
    assert is_adult_host("foo.xxx")
    assert is_adult_host("porn")
    assert is_adult_url("https://www.bet365.com")
    assert is_adult_url("https://draftkings.com")
    assert is_adult_host("example.bet")
    assert not is_adult_url("https://example.com/porn")
    assert not is_adult_url("https://example.com/gambling")
    assert not is_adult_host("notpornhub.com")


def test_route_patterns_cover_domains_and_tlds():
    patterns = set(route_patterns())
    assert "**//*pornhub.com/**" in patterns
    assert "**//*.xxx/**" in patterns
    assert len(patterns) >= 100
    assert "Adult and gambling sites are blocked" in ADULT_BLOCK_MESSAGE


@pytest.mark.asyncio
async def test_apply_adult_block_installs_and_removes_network_routes(monkeypatch):
    browser = LiveBrowser()
    browser._port = 4321
    browser._ad_block_enabled = False
    calls = []

    async def fake_run(*args, stdin=None, **kwargs):
        calls.extend(tuple(c) for c in json.loads(stdin)) if stdin else calls.append(args)
        return {}

    monkeypatch.setattr(browser, "_run", fake_run)

    await browser.apply_adult_block(True)
    installed = {call[2] for call in calls if call[:2] == ("network", "route")}
    assert installed == set(route_patterns())
    route_calls = [call for call in calls if call[:2] == ("network", "route")]
    assert route_calls and all(call[-1] == "--abort" for call in route_calls)

    calls.clear()
    await browser.apply_adult_block(False)
    removed = {call[2] for call in calls if call[:2] == ("network", "unroute")}
    assert removed == set(route_patterns())


def test_adult_block_setting_is_wired_into_settings_and_live_browser():
    index = (ROOT / "static/index.html").read_text(encoding="utf-8")
    settings = (ROOT / "static/js/settings.js").read_text(encoding="utf-8")
    live = (ROOT / "static/js/liveBrowser.js").read_text(encoding="utf-8")

    assert 'id="settings-block-adult"' in index
    assert "Block Adult &amp; Gambling Sites" in index
    assert "Browser</h2>" in index
    assert "Browser</h2>" in index[: index.index('id="settings-block-adult"')]
    assert "{ key: 'private-browser'" not in settings
    assert "browser_block_adult" in settings
    assert "settings-block-adult" in settings
    assert "setBlockedNotice(data?.blocked" in live
    assert "lb-blocked" in live

    assert 'id="browser-section"' not in index
    assert 'id="sidebar-block-adult"' not in index
    assert "sidebar-block-adult" not in settings
    assert "sidebar-block-adult" not in live

    email_nav = index.index('data-settings-tab="email"')
    browser_nav = index.index('data-settings-tab="browser"')
    reminders_nav = index.index('data-settings-tab="reminders"')
    assert email_nav < browser_nav < reminders_nav

    panel_start = index.index('data-settings-panel="browser"')
    panel_end = index.index('data-settings-panel="reminders"')
    panel = re.sub(r"\s+</h2>", "</h2>", index[panel_start:panel_end])
    assert 'id="settings-block-adult"' in panel
    assert "Browser</h2>" in panel
    home_at = panel.index("Home page</h2>")
    browsing_at = panel.index("Browsing data</h2>")
    private_at = panel.index("Browser</h2>")
    custom_at = panel.index("Custom blocklist (admin)</h2>")
    assert home_at < browsing_at < private_at < custom_at
    private_card = panel[panel.rindex('class="admin-card"', 0, private_at):private_at]
    assert 'display:none' in private_card
    assert "if (!admin) return;" in settings
    assert "card.style.display = 'none'" in settings
    assert "/api/auth/status" in settings

    tools_start = index.index('id="tools-section"')
    assert tools_start < index.index('id="tool-live-browser-btn"')
    assert index.count('id="tool-live-browser-btn"') == 1




def test_block_routes_are_installed_before_any_navigation():
    from pathlib import Path

    source = Path("src/live_browser.py").read_text(encoding="utf-8")
    start = source.index("async def _open_task")
    open_task = source[start:source.index("    def set_home_url", start)]
    assert open_task.index("_sync_adult_block_locked") < open_task.index('self._run("open", target')

    start = source.index("    async def navigate")
    navigate = source[start:source.index("    async def press", start)]
    assert navigate.index("_sync_adult_block_locked") < navigate.index('self._run("open"')
