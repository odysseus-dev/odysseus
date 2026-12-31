import asyncio

import pytest

from src import browser_tool


@pytest.fixture
def missing(monkeypatch, tmp_path):
    monkeypatch.setenv("ODYSSEUS_BROWSER_AUTO_INSTALL", "1")
    monkeypatch.setenv("AGENT_BROWSER_BIN", "")
    monkeypatch.setattr(browser_tool.shutil, "which", lambda name: None)
    monkeypatch.setattr(browser_tool.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(browser_tool, "running_in_container", lambda: False)
    monkeypatch.setattr(browser_tool, "_install", None)
    monkeypatch.setattr(browser_tool, "FOLDER", tmp_path)
    return tmp_path


def installer(monkeypatch, folder, code):
    script = folder / "install.py"
    script.write_text(code)
    monkeypatch.setattr(browser_tool, "INSTALLER", script)


def test_a_missing_browser_is_fetched_once(missing, monkeypatch):
    installer(monkeypatch, missing, "import sys; open(sys.argv[1] + '/runs', 'a').write('x'); print(sys.argv[1] + '/browser')")

    async def both():
        return await asyncio.gather(browser_tool.ensure(), browser_tool.ensure())

    assert asyncio.run(both()) == [f"{missing}/browser"] * 2
    assert (missing / "runs").read_text() == "x"
    assert browser_tool.find() == f"{missing}/browser"


def test_a_failed_download_says_why_and_can_be_tried_again(missing, monkeypatch):
    installer(monkeypatch, missing, "import sys; sys.exit('no internet')")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="no internet"):
            asyncio.run(browser_tool.ensure())


def test_the_reason_reaches_the_browser_window(missing, monkeypatch):
    from src.live_browser import LiveBrowser
    installer(monkeypatch, missing, "import sys; sys.exit('no internet')")

    async def open_page():
        browser = LiveBrowser()
        browser._task = asyncio.create_task(browser._open_task("https://example.com"))
        await browser._task
        return await browser.status()

    state = asyncio.run(open_page())
    assert state["running"] is False and "no internet" in state["error"]
