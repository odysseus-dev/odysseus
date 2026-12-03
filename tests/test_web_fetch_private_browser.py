import asyncio
import json

from src.agent_tools import web_tools_prewave3
from src.agent_tools.web_tools import WebFetchTool
from src.search import content as content_mod


class _FakePrivateBrowser:
    def __init__(self):
        self.calls = []

    async def execute(self, content, ctx):
        args = json.loads(content)
        self.calls.append(args)
        if args["action"] == "read":
            return {
                "output": "Example Domain\nhttps://example.com/\n\nRendered body text",
                "exit_code": 0,
            }
        if args["action"] == "screenshot":
            return {
                "output": "saved",
                "exit_code": 0,
                "images": [{"data": "cG5n", "mimeType": "image/png"}],
            }
        return {"exit_code": 1, "error": "unexpected action"}


class _FailingPrivateBrowser:
    async def execute(self, content, ctx):
        return {"exit_code": 1, "error": "browser unavailable"}


def test_single_url_uses_private_browser_text_and_screenshot(monkeypatch):
    fake = _FakePrivateBrowser()
    monkeypatch.setattr(web_tools_prewave3, "PrivateBrowserTool", lambda: fake)

    result = asyncio.run(WebFetchTool().execute(
        json.dumps({"url": "https://example.com"}),
        {"session_id": "session-1"},
    ))

    assert result["exit_code"] == 0
    assert "Rendered body text" in result["output"]
    assert "screenshot is attached" in result["output"]
    assert result["images"] == [{"data": "cG5n", "mimeType": "image/png"}]
    assert [call["action"] for call in fake.calls] == ["read", "screenshot"]
    assert fake.calls[0]["url"] == "https://example.com"


def test_without_session_uses_http_reader(monkeypatch):
    fake = _FakePrivateBrowser()
    monkeypatch.setattr(web_tools_prewave3, "PrivateBrowserTool", lambda: fake)
    monkeypatch.setattr(content_mod, "fetch_webpage_content", lambda *a, **k: {
        "content": "HTTP body", "title": "HTTP title", "error": "",
    })

    result = asyncio.run(WebFetchTool().execute(
        json.dumps({"url": "https://example.com"}), {}
    ))

    assert result["exit_code"] == 0
    assert "HTTP body" in result["output"]
    assert fake.calls == []


def test_browser_failure_falls_back_to_http_reader(monkeypatch):
    monkeypatch.setattr(
        web_tools_prewave3,
        "PrivateBrowserTool",
        lambda: _FailingPrivateBrowser(),
    )
    monkeypatch.setattr(content_mod, "fetch_webpage_content", lambda *a, **k: {
        "content": "Fallback body", "title": "Fallback title", "error": "",
    })

    result = asyncio.run(WebFetchTool().execute(
        json.dumps({"url": "https://example.com"}),
        {"session_id": "session-1"},
    ))

    assert result["exit_code"] == 0
    assert "Fallback body" in result["output"]


def test_web_fetch_screenshot_renders_as_private_browser_ui():
    from pathlib import Path

    renderer = Path("static/js/chatRenderer.js").read_text(encoding="utf-8")
    chat = Path("static/js/chat.js").read_text(encoding="utf-8")

    assert "function _isWebFetchTool(tool)" in renderer
    assert "if (_isWebFetchTool(tool) && data?.screenshot) icon = TOOL_ICONS.private_browser;" in renderer
    assert "label: data?.screenshot ? 'Browser' : ''," in renderer
    assert "const browserVisual = _isPrivateBrowserTool(ev.tool) || (_isWebFetchTool(ev.tool) && !!screenshotSrc);" in renderer
    assert "if (_isWebFetchTool(tool) && data?.screenshot) icon = TOOL_ICONS.private_browser;" in renderer

    assert "function _isWebFetchTool(tool)" in chat
    assert "if (!_isPrivateBrowserTool(json.tool) && !(_isWebFetchTool(json.tool) && json.screenshot)) return;" in chat
    assert "label: data?.screenshot ? 'Browser' : ''," in chat
    assert "const browserTool = _isPrivateBrowserTool(json.tool) || (_isWebFetchTool(json.tool) && !!json.screenshot);" in chat
    assert "const browserVisual = _isPrivateBrowserTool(json.tool) || (_isWebFetchTool(json.tool) && !!screenshotSrc);" in chat
    assert "const browserTool = _isPrivateBrowserTool(ev.tool) || (_isWebFetchTool(ev.tool) && !!screenshotSrc);" in renderer
    assert "return `open: ${parsed.url.slice(0, 90)}`;" in renderer
    assert "return `open: ${parsed.url.slice(0, 90)}`;" in chat


def test_sidebar_labels_the_browser_plainly_and_sorts_it_first():
    from pathlib import Path

    index = Path("static/index.html").read_text(encoding="utf-8")
    live = Path("static/js/liveBrowser.js").read_text(encoding="utf-8")

    tools_at = index.index('id="tools-section"')
    browser_at = index.index('id="tool-live-browser-btn"')
    calendar_at = index.index('id="tool-calendar-btn"')
    assert tools_at < browser_at < calendar_at
    assert '<span class="grow">Browser</span>' in index
    assert "Private Browser" not in index
    assert "setLoading('Starting private browser…');" in live
