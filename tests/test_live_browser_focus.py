import asyncio
from pathlib import Path

from src.live_browser import LiveBrowser


def test_focus_state_reports_remote_editable_field():
    browser = LiveBrowser()
    browser._port = 1234
    calls = []

    async def fake_run(*args, **kwargs):
        calls.append(args)
        return {"data": {"result": {"editable": True, "tag": "INPUT"}}}

    browser._run = fake_run
    state = asyncio.run(browser.focus_state())
    assert state == {"editable": True, "tag": "INPUT"}
    assert calls and calls[0][0] == "eval"
    assert "document.activeElement" in calls[0][2]


def test_focus_state_is_not_editable_when_browser_is_stopped():
    browser = LiveBrowser()
    browser._port = None
    assert asyncio.run(browser.focus_state()) == {"editable": False, "tag": ""}


def test_focus_route_is_authenticated():
    routes = Path("routes/live_browser/live_browser_routes.py").read_text()
    start = routes.index('@router.get("/focus")')
    block = routes[start:start + 260]
    assert "_authorized(request)" in block
    assert "live_browser.focus_state()" in block
