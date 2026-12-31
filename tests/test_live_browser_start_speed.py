import asyncio
import json

from src import live_browser


def _browser(monkeypatch, tmp_path, *, batch_fails=False):
    monkeypatch.setattr(live_browser, "PROFILE_DIR", tmp_path)
    monkeypatch.setattr(live_browser, "ad_route_patterns", lambda: ("**//*a.test/**", "**//*b.test/**"))
    browser = live_browser.LiveBrowser()
    calls = []

    async def run(*args, timeout=None, stdin=None):
        calls.append((args, stdin))
        if args[0] == "batch" and batch_fails:
            raise live_browser.LiveBrowserError("Unknown command: batch")
        return {"data": {"port": None}}

    async def no_blocklist(force=False):
        return None

    async def installed():
        return "agent-browser"

    monkeypatch.setattr(live_browser.browser_tool, "ensure", installed)
    monkeypatch.setattr(browser, "_run", run)
    monkeypatch.setattr(browser, "ensure_custom_blocklist", no_blocklist)
    return browser, calls


def test_browser_starts_first_then_blocks_in_one_command_before_the_page(monkeypatch, tmp_path):
    browser, calls = _browser(monkeypatch, tmp_path)
    asyncio.run(browser._open_task("https://example.com"))
    names = [args for args, _ in calls]
    assert names[:3] == [("open", "about:blank"), ("batch", "--bail"), ("open", "https://example.com")]
    assert [c[2] for c in json.loads(calls[1][1])] == ["**//*a.test/**", "**//*b.test/**"]
    assert not any(args[:2] == ("network", "route") for args in names)
    assert len(browser._adult_block_installed) == 2


def test_blocking_falls_back_to_single_commands(monkeypatch, tmp_path):
    browser, calls = _browser(monkeypatch, tmp_path, batch_fails=True)
    asyncio.run(browser._sync_adult_block_locked())
    assert sum(args[:2] == ("network", "route") for args, _ in calls) == 2
    assert len(browser._adult_block_installed) == 2
