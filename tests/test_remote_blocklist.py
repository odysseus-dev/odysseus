import json
from pathlib import Path

import pytest

from src.adult_sites import (
    CUSTOM_BLOCK_MESSAGE,
    is_blocked_url,
    route_patterns,
)
from src.live_browser import LiveBrowser
from src.remote_blocklist import (
    BlocklistError,
    MAX_DOMAINS,
    normalize_blocklist_url,
    parse_blocklist,
)
from src.settings_scrub import is_secret_key

ROOT = Path(__file__).resolve().parents[1]


def test_normalize_blocklist_url():
    assert normalize_blocklist_url("") == ""
    assert normalize_blocklist_url(" https://example.com/list.txt ") == "https://example.com/list.txt"
    with pytest.raises(BlocklistError):
        normalize_blocklist_url("ftp://example.com/list.txt")
    with pytest.raises(BlocklistError):
        normalize_blocklist_url("https://user:pass@example.com/list.txt")
    with pytest.raises(BlocklistError):
        normalize_blocklist_url("https://example.com/" + "a" * 2048)


def test_parse_blocklist_accepts_urls_hosts_and_comments():
    text = """
    # comment
    ! adblock-style comment
    example.com
    HTTPS://WWW.Example.ORG/path?q=1
    0.0.0.0 ads.example.net
    *.wild.example
    localhost
    127.0.0.1
    bad_domain
    """
    assert parse_blocklist(text) == frozenset({
        "example.com",
        "www.example.org",
        "ads.example.net",
        "wild.example",
    })


def test_parse_blocklist_rejects_oversized_lists():
    with pytest.raises(BlocklistError):
        parse_blocklist("\n".join(f"site{i}.example" for i in range(MAX_DOMAINS + 1)))


def test_custom_domains_are_blocked_without_enabling_builtin_list():
    custom = frozenset({"custom.example"})
    assert is_blocked_url("https://custom.example/path", custom)
    patterns = set(route_patterns(custom, include_builtin=False))
    assert patterns == {"**//*custom.example/**"}


@pytest.mark.asyncio
async def test_live_browser_custom_blocklist_syncs_routes(monkeypatch):
    browser = LiveBrowser()
    browser._port = 4321
    calls = []

    async def fake_run(*args, stdin=None, **kwargs):
        calls.extend(tuple(c) for c in json.loads(stdin)) if stdin else calls.append(args)
        return {}

    async def fake_fetch(url, force=False):
        assert url == "https://example.com/list.txt"
        return frozenset({"custom.example"})

    async def no_tabs():
        return {"tabs": []}

    monkeypatch.setattr(browser, "_run", fake_run)
    monkeypatch.setattr(browser, "tabs", no_tabs)
    monkeypatch.setattr("src.live_browser.get_setting", lambda key, default=None: "https://example.com/list.txt")
    monkeypatch.setattr("src.live_browser.fetch_blocklist", fake_fetch)

    await browser.ensure_custom_blocklist(force=True)

    assert browser._custom_block_domains == frozenset({"custom.example"})
    assert browser.is_url_blocked("https://custom.example/")
    assert browser.block_message_for("https://custom.example/") == CUSTOM_BLOCK_MESSAGE
    assert not browser.is_url_blocked("https://pornhub.com/")
    routes = {call[2] for call in calls if call[:2] == ("network", "route")}
    assert "**//*custom.example/**" in routes


def test_admin_blocklist_setting_is_admin_only_and_wired():
    index = (ROOT / "static/index.html").read_text(encoding="utf-8")
    settings = (ROOT / "static/js/settings.js").read_text(encoding="utf-8")
    settings_py = (ROOT / "src/settings.py").read_text(encoding="utf-8")
    auth = (ROOT / "routes/auth_routes.py").read_text(encoding="utf-8")

    assert "browser_blocklist_url" in settings_py
    assert "normalize_blocklist_url" in auth
    assert "ensure_custom_blocklist(force=True)" in auth
    assert 'id="settings-browser-blocklist-card"' in index
    assert 'id="settings-browser-blocklist-url"' in index
    assert 'id="settings-browser-blocklist-save"' in index
    assert 'id="settings-browser-blocklist-reset"' in index
    assert "Admin only. Applies to every user's Browser." in index
    assert "initRemoteBlocklistSetting" in settings
    assert "browser_blocklist_url" in settings
    assert "await _access.restricted()" in settings
    assert "/api/auth/settings" in settings
    assert is_secret_key("browser_blocklist_url")
