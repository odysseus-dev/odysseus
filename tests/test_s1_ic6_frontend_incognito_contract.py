"""End-to-end Chromium and backend verification for S1-IC6 (SEC-1 + SEC-5B incognito contract)."""

from __future__ import annotations

import http.server
import json
from pathlib import Path
import socketserver
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_sessions_js_incognito_and_safe_hash_static_invariants():
    src = (ROOT / "static" / "js" / "sessions.js").read_text(encoding="utf-8")
    assert "function _isIncognitoEntry(s)" in src
    assert "fd.append('incognito', 'true')" in src
    assert "!_isIncognitoEntry(s)" in src
    assert "const target = sessions.find(s => s.id === hashId && !s.archived && !_isIncognitoEntry(s));" in src
    assert "if (target) selectSession(target.id);" in src
    assert "if (hashSession)" in src
    assert "targetId = hashSession.id;" in src


def test_chromium_incognito_lifecycle_sidebar_and_hash_boundaries():
    """Actual headless Chromium verification of static/js/sessions.js incognito + SEC-1 hash boundaries."""
    playwright_sync = pytest.importorskip("playwright.sync_api")

    sessions_db = [
        {
            "id": "sess-normal-1",
            "name": "Nobody",  # Ordinary session named Nobody MUST remain visible!
            "archived": False,
            "is_incognito": False,
            "folder": "",
            "model": "gpt-test",
            "endpoint_url": "http://127.0.0.1:8080/v1/chat/completions",
            "updated_at": "2026-12-07T10:00:00Z",
        },
        {
            "id": "sess-incognito-existing",
            "name": "Regular Looking Name",  # Explicit is_incognito=true MUST be excluded!
            "archived": False,
            "is_incognito": True,
            "folder": "",
            "model": "gpt-test",
            "endpoint_url": "http://127.0.0.1:8080/v1/chat/completions",
            "updated_at": "2026-12-07T10:05:00Z",
        },
    ]
    recorded_requests: list[dict] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(ROOT), **kwargs)

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/harness":
                html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>S1-IC6 Harness</title></head>
<body>
  <input type="checkbox" id="incognito-toggle" />
  <span id="incognito-indicator"></span>
  <button id="incognito-btn"></button>
  <section id="sessions-section"><div id="session-list"></div></section>
  <textarea id="message-input"></textarea>
  <div id="messages"></div>
  <div id="current-session-title"></div>
  <script type="module">
    import * as sessionsMod from '/static/js/sessions.js';
    window.__sessionsMod = sessionsMod;
    window.__selectedIds = [];
    window.addEventListener('odysseus:session-changed', (e) => {
      window.__selectedIds.push(e.detail?.sessionId ?? null);
    });
  </script>
</body>
</html>"""
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.startswith("/api/sessions"):
                recorded_requests.append({"method": "GET", "path": self.path})
                body = json.dumps(sessions_db).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.startswith("/api/history/") or self.path.startswith("/api/session/"):
                recorded_requests.append({"method": "GET", "path": self.path})
                body = json.dumps({"messages": [], "has_more": False}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            return super().do_GET()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            recorded_requests.append({"method": "POST", "path": self.path, "body": raw})
            if self.path == "/api/session":
                is_inc = 'name="incognito"' in raw and "true" in raw
                new_id = "sess-inc-created" if is_inc else "sess-norm-created"
                sessions_db.append({
                    "id": new_id,
                    "name": "Nobody" if is_inc else "Created Chat",
                    "archived": False,
                    "is_incognito": is_inc,
                    "folder": "",
                    "model": "gpt-test",
                    "endpoint_url": "http://127.0.0.1:8080/v1/chat/completions",
                    "updated_at": "2026-12-07T10:10:00Z",
                })
                body = json.dumps({"id": new_id, "is_incognito": is_inc}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_DELETE(self):
            recorded_requests.append({"method": "DELETE", "path": self.path})
            sid = self.path.rsplit("/", 1)[-1].split("?", 1)[0]
            sessions_db[:] = [s for s in sessions_db if s["id"] != sid]
            body = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    server = ReusableTCPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                # 1. Initial load targeting incognito hash MUST NOT select the incognito session
                page.goto(f"http://127.0.0.1:{port}/harness#sess-incognito-existing", wait_until="networkidle")
                page.wait_for_function("() => !!window.__sessionsMod")
                result = page.evaluate("""async () => {
                    localStorage.setItem('lastSessionId', 'sess-incognito-existing');
                    await window.__sessionsMod.loadSessions();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    const sidebarText = document.getElementById('session-list')?.textContent || '';
                    const sidebarHtml = document.getElementById('session-list')?.innerHTML || '';
                    return {
                        current: window.__sessionsMod.getCurrentSessionId(),
                        lastSaved: localStorage.getItem('lastSessionId'),
                        sidebarText,
                        hasNormalNobody: sidebarHtml.includes('sess-normal-1'),
                        hasExplicitIncognito: sidebarHtml.includes('sess-incognito-existing'),
                    };
                }""")
                assert result["hasNormalNobody"] is True, "normal session named Nobody must stay visible"
                assert result["hasExplicitIncognito"] is False, "explicit is_incognito session must never appear in sidebar"
                assert result["current"] != "sess-incognito-existing", "incognito hash must not be selected on load"

                # 2. Hashchange to incognito ID or XSS payload MUST NOT select incognito or execute script
                hash_res = page.evaluate("""async () => {
                    window.__xssTriggered = false;
                    window.location.hash = '#sess-incognito-existing';
                    window.dispatchEvent(new HashChangeEvent('hashchange'));
                    await new Promise(r => setTimeout(r, 50));
                    const afterIncHash = window.__sessionsMod.getCurrentSessionId();

                    window.location.hash = '#<img src=x onerror="window.__xssTriggered=true">';
                    window.dispatchEvent(new HashChangeEvent('hashchange'));
                    await new Promise(r => setTimeout(r, 50));

                    window.location.hash = '#sess-normal-1';
                    window.dispatchEvent(new HashChangeEvent('hashchange'));
                    await new Promise(r => setTimeout(r, 50));
                    const afterNormHash = window.__sessionsMod.getCurrentSessionId();
                    return { afterIncHash, afterNormHash, xss: window.__xssTriggered };
                }""")
                assert hash_res["afterIncHash"] != "sess-incognito-existing"
                assert hash_res["afterNormHash"] == "sess-normal-1"
                assert hash_res["xss"] is False

                # 3. Create an incognito session -> sends incognito=true, preserves active_incognito_id
                #    across background loadSessions(), never leaks to hash or lastSessionId,
                #    and cleans up after closing/switching away.
                inc_res = page.evaluate("""async () => {
                    const chk = document.getElementById('incognito-toggle');
                    chk.checked = true;
                    window.__sessionsMod.createDirectChat(
                        'http://127.0.0.1:8080/v1/chat/completions',
                        'gpt-test',
                        null,
                    );
                    const ok = await window.__sessionsMod.materializePendingSession();
                    const activeId = window.__sessionsMod.getCurrentSessionId();
                    const isInc = window.__sessionsMod.isCurrentSessionIncognito();
                    const hashAfterCreate = window.location.hash;
                    const savedAfterCreate = localStorage.getItem('lastSessionId');

                    // Background refresh while incognito is active MUST keep it alive via active_incognito_id
                    await window.__sessionsMod.loadSessions();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    const stillActive = window.__sessionsMod.getCurrentSessionId();
                    const sidebarHasCreatedInc = (document.getElementById('session-list')?.innerHTML || '').includes('sess-inc-created');

                    // Switch back to normal session -> next loadSessions() cleans up closed incognito session
                    await window.__sessionsMod.selectSession('sess-normal-1');
                    await window.__sessionsMod.loadSessions();
                    return {
                        ok,
                        activeId,
                        isInc,
                        hashAfterCreate,
                        savedAfterCreate,
                        stillActive,
                        sidebarHasCreatedInc,
                    };
                }""")
                assert inc_res["ok"] is True
                assert inc_res["activeId"] == "sess-inc-created"
                assert inc_res["isInc"] is True
                assert inc_res["hashAfterCreate"] != "#sess-inc-created"
                assert inc_res["savedAfterCreate"] != "sess-inc-created"
                assert inc_res["stillActive"] == "sess-inc-created"
                assert inc_res["sidebarHasCreatedInc"] is False
                assert page_errors == []
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()

    # Verify wire-level requests matched SEC-5B + SEC-1 contract
    post_reqs = [r for r in recorded_requests if r["method"] == "POST" and r["path"] == "/api/session"]
    assert len(post_reqs) == 1
    assert 'name="incognito"' in post_reqs[0]["body"]
    assert any(
        r["method"] == "GET" and "active_incognito_id=sess-inc-created" in r["path"]
        for r in recorded_requests
    ), f"Expected active_incognito_id query param in requests: {recorded_requests}"
    assert any(
        r["method"] == "DELETE" and "sess-inc-created" in r["path"]
        for r in recorded_requests
    ), f"Expected DELETE cleanup for closed incognito session: {recorded_requests}"
