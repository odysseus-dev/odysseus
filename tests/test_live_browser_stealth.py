import asyncio
from pathlib import Path

import pytest

from src.live_browser import LiveBrowser


def test_command_env_sets_stealth_ua_and_init_script(monkeypatch):
    monkeypatch.delenv("AGENT_BROWSER_USER_AGENT", raising=False)
    monkeypatch.delenv("AGENT_BROWSER_INIT_SCRIPTS", raising=False)
    monkeypatch.delenv("AGENT_BROWSER_ARGS", raising=False)

    env = LiveBrowser().command_env()

    assert "HeadlessChrome" not in env["AGENT_BROWSER_USER_AGENT"]
    assert "Chrome/155" in env["AGENT_BROWSER_USER_AGENT"]
    assert "AutomationControlled" in env["AGENT_BROWSER_ARGS"]
    scripts = env["AGENT_BROWSER_INIT_SCRIPTS"].split(",")
    assert any(path.endswith("live_browser_stealth.js") for path in scripts)
    assert Path(scripts[0]).is_file()


def test_command_env_preserves_operator_values(monkeypatch):
    monkeypatch.setenv("AGENT_BROWSER_USER_AGENT", "CustomAgent/1.0")
    monkeypatch.setenv("AGENT_BROWSER_INIT_SCRIPTS", "/tmp/one.js")
    monkeypatch.setenv("AGENT_BROWSER_ARGS", "--custom-flag")

    env = LiveBrowser().command_env()

    assert env["AGENT_BROWSER_USER_AGENT"] == "CustomAgent/1.0"
    assert env["AGENT_BROWSER_INIT_SCRIPTS"].endswith("/tmp/one.js")
    assert "--custom-flag" in env["AGENT_BROWSER_ARGS"]
    assert "AutomationControlled" in env["AGENT_BROWSER_ARGS"]


@pytest.mark.asyncio
async def test_latest_frame_reconnects_after_the_stream_socket_dies(monkeypatch):
    browser = LiveBrowser()
    browser._port = 12345
    browser._frame = b""
    browser._frame_seq = 4
    browser._last_stream_check = 0.0

    class DeadSocket:
        closed = True

    browser._ws = DeadSocket()
    calls = {"ensure": 0, "capture": 0}

    async def fake_ensure():
        calls["ensure"] += 1
        browser._ws = None
        return True

    async def fake_capture():
        calls["capture"] += 1
        browser._frame = b"fresh"
        browser._frame_seq += 1

    monkeypatch.setattr(browser, "ensure_stream", fake_ensure)
    monkeypatch.setattr(browser, "_capture_frame", fake_capture)

    frame, seq = await browser.latest_frame(after_seq=4, timeout=0.2)

    assert frame == b"fresh"
    assert seq == 5
    assert calls == {"ensure": 1, "capture": 1}
