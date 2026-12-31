import json
import asyncio
from pathlib import Path

from src.adblock import AD_DOMAINS, route_patterns
from src.live_browser import LiveBrowser


def test_adblock_covers_common_ad_and_tracker_hosts():
    assert 'doubleclick.net' in AD_DOMAINS
    assert 'googlesyndication.com' in AD_DOMAINS
    assert 'taboola.com' in AD_DOMAINS
    assert 'criteo.com' in AD_DOMAINS
    patterns = set(route_patterns())
    assert '**//*doubleclick.net/**' in patterns
    assert not any('facebook.com' in p for p in patterns)


def test_live_browser_installs_and_removes_ad_routes():
    browser = LiveBrowser()
    calls = []

    async def fake_run(*args, stdin=None, **kwargs):
        calls.extend(tuple(c) for c in json.loads(stdin)) if stdin else calls.append(args)
        return {}

    browser._run = fake_run
    browser._port = 1234
    browser._ad_block_enabled = True
    browser._adult_block_enabled = False
    browser._custom_block_domains = frozenset()

    asyncio.run(browser._sync_adult_block_locked())
    installed = {c[2] for c in calls if len(c) >= 3 and c[0] == 'network' and c[1] == 'route'}
    assert '**//*doubleclick.net/**' in installed
    assert '**//*googlesyndication.com/**' in installed

    calls.clear()
    browser._ad_block_enabled = False
    asyncio.run(browser._sync_adult_block_locked())
    removed = {c[2] for c in calls if len(c) >= 3 and c[0] == 'network' and c[1] == 'unroute'}
    assert '**//*doubleclick.net/**' in removed


def test_adblock_is_wired_into_browser_settings_and_prefs():
    html = Path('static/index.html').read_text()
    assert 'id="settings-block-ads" checked' in html
    assert 'Block ads and trackers' in html

    settings = Path('static/js/settings.js').read_text()
    assert "fetch('/api/prefs/browser_block_ads'" in settings
    assert 'browser_block_ads !== false' in settings

    prefs = Path('routes/prefs_routes.py').read_text()
    assert '"browser_block_ads"' in prefs
    assert 'apply_ad_block' in prefs

    routes = Path('routes/live_browser/live_browser_routes.py').read_text()
    assert 'apply_ad_block' in routes
