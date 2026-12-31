import asyncio
import http.server
import json
import threading

from src.agent_tools import web_tools_prewave3
from src.agent_tools.web_tools import WebFetchTool
from src.search import content as content_mod
from src.tool_execution import _direct_fallback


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


def test_web_fetch_refuses_private_loopback_address_without_launching_browser(monkeypatch):
    hits = []

    class _SecretHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b"<html><body>INTERNAL-SECRET-PAGE admin panel</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SecretHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    fake = _FakePrivateBrowser()
    monkeypatch.setattr(web_tools_prewave3, "PrivateBrowserTool", lambda: fake)
    try:
        url = f"http://127.0.0.1:{port}/admin"
        result = asyncio.run(
            _direct_fallback("web_fetch", url, session_id="s", owner="bob")
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result is not None
    assert result["exit_code"] == 1
    assert "INTERNAL-SECRET-PAGE" not in json.dumps(result)
    assert "127.0.0.1" in str(result.get("error") or "")
    assert hits == []
    assert fake.calls == []


def test_single_url_uses_checked_http_reader_without_private_browser(monkeypatch):
    fake = _FakePrivateBrowser()
    monkeypatch.setattr(web_tools_prewave3, "PrivateBrowserTool", lambda: fake)
    monkeypatch.setattr(content_mod, "fetch_webpage_content", lambda *a, **k: {
        "content": "Checked HTTP body", "title": "Example Domain", "error": "",
    })

    result = asyncio.run(WebFetchTool().execute(
        json.dumps({"url": "https://example.com"}),
        {"session_id": "session-1"},
    ))

    assert result["exit_code"] == 0
    assert "Checked HTTP body" in result["output"]
    assert fake.calls == []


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


class _ChallengedPrivateBrowser(_FakePrivateBrowser):
    async def execute(self, content, ctx):
        result = await super().execute(content, ctx)
        if json.loads(content)["action"] == "read":
            result["output"] = (
                "Just a moment...\nhttps://example.com/\n\n"
                "Enable JavaScript and cookies to continue"
            )
        return result


def test_bot_check_page_is_not_returned_as_content(monkeypatch):
    fake = _ChallengedPrivateBrowser()
    monkeypatch.setattr(web_tools_prewave3, "PrivateBrowserTool", lambda: fake)
    monkeypatch.setattr(content_mod, "fetch_webpage_content", lambda *a, **k: {
        "content": "", "title": "", "error": "HTTP 403",
    })

    result = asyncio.run(WebFetchTool().execute(
        json.dumps({"url": "https://example.com"}), {"session_id": "session-1"},
    ))

    assert result["exit_code"] == 1
    assert "HTTP 403" in result["error"]
    assert "Just a moment" not in json.dumps(result)


def test_long_article_about_bot_checks_is_still_content():
    from src.agent_tools.web_tools import _is_access_challenge

    assert not _is_access_challenge("How sites verify you are human. " * 400)
    assert not _is_access_challenge("A short page about gardening.")
