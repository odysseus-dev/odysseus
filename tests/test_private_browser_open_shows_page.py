"""Opening a page returns its links and buttons, so the next step can use them."""
import json

import pytest

from src.agent_tools import web_tools_prewave3 as browser_tools


@pytest.mark.parametrize("action, arguments", [
    ("open", {"url": "https://example.com"}), ("press", {"key": "Enter"}), ("click", {"ref": "e1"})])
async def test_the_page_comes_back_with_the_action(monkeypatch, tmp_path, action, arguments):
    cli = tmp_path / "agent-browser"
    cli.write_text("#!/bin/sh\necho Done\n")
    cli.chmod(0o700)
    monkeypatch.setenv("AGENT_BROWSER_BIN", str(cli))
    monkeypatch.setenv("AGENT_BROWSER_SOCKET_DIR", str(tmp_path / "run"))
    monkeypatch.setattr("src.url_safety.check_outbound_url", lambda *_a, **_k: (True, ""))
    tool = browser_tools.PrivateBrowserTool()

    async def page(*_args, **_kwargs):
        return '- link "Learn more" [ref=e1]', ""

    async def no_picture(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tool, "_capture_post_click_state", page)
    monkeypatch.setattr(tool, "_capture_screenshot", no_picture)
    result = await tool.execute(json.dumps({"action": action, **arguments}), {"session_id": "s", "owner": "alice"})
    assert "[ref=e1]" in result["output"], result
