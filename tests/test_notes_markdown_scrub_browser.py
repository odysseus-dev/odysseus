"""Notes Markdown sanitization and mounted card / note window interactions in Chromium."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import threading

import pytest

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://notes.test"
PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="


@pytest.fixture
def page():
    if sync_playwright is None:
        pytest.fail("playwright is required for notes browser tests. Install requirements-dev.txt")
    with sync_playwright() as playwright:
        launch_kwargs = {"headless": True, "args": ["--disable-dev-shm-usage", "--no-sandbox"]}
        if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"):
            launch_kwargs["executable_path"] = os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"]
        browser = playwright.chromium.launch(**launch_kwargs)
        page = browser.new_page()
        foreign = []

        def serve(route):
            url = route.request.url
            if not url.startswith(ORIGIN + "/"):
                foreign.append(url)
                route.abort()
                return
            relative = url[len(ORIGIN) + 1:].split("?", 1)[0]
            if not relative:
                route.fulfill(body="<html><body></body></html>", content_type="text/html")
            elif relative.startswith("api/"):
                route.fulfill(status=404, body="{}", content_type="application/json")
            elif (ROOT / relative).is_file():
                route.fulfill(path=str(ROOT / relative))
            else:
                route.fulfill(status=404, body="Not found")

        page.route("**/*", serve)
        page.goto(ORIGIN + "/")
        page.foreign_requests = foreign
        yield page
        browser.close()


RENDER = """async (source) => {
  const {mdToHtml} = await import('/static/js/markdown.js?v=20261205eventsmorecalendar1');
  return mdToHtml(source, {tasks: 'interactive', images: 'notes'});
}"""


def test_notes_scrub_strips_cross_origin_fetches_and_loads_nothing(page):
    source = "\n".join([
        "<details><summary>s</summary>",
        '<img srcset="https://evil.example/a.png 1x" src="/api/upload/ok1">',
        '<video poster="https://evil.example/p.png"></video>',
        '<div style="background-image: url(//evil.example/b.png)">bg</div>',
        '<table background="https://evil.example/t.png"><tr><td>x</td></tr></table>',
        '<img src="https://evil.example/c.png">',
        "</details>",
        "",
        "after",
    ])
    html = page.evaluate(RENDER, source)
    assert "evil.example" not in html, html
    assert 'src="/api/upload/ok1"' in html, html
    for attr in ("srcset=", "poster=", "background=", "url("):
        assert attr not in html, (attr, html)
    assert "<details>" in html and "after" in html, html
    page.wait_for_timeout(300)
    assert page.foreign_requests == []


def test_notes_scrub_keeps_structure_when_nothing_fetches(page):
    """The scrub only removes attributes, inside the allowed-HTML sanitizer:
    a note with nothing to strip renders exactly as with the scrub off."""
    source = "\n".join([
        "# Title", "", "- [ ] task **bold**", "- [x] done", "",
        "| a | b |", "|---|---|", "| 1 | 2 |", "",
        "<details><summary>more</summary>", "inner [link](https://example.org)", "</details>", "",
        "```js", "const x = '<b>' + 1;", "```", "", "> quote with `code` & < >",
    ])
    scrubbed, plain = page.evaluate("""async (source) => {
      const {mdToHtml} = await import('/static/js/markdown.js?v=20261205eventsmorecalendar1');
      return [mdToHtml(source, {tasks: 'interactive', images: 'notes'}), mdToHtml(source, {tasks: 'interactive'})];
    }""", source)
    assert scrubbed == plain


def _mount_notes(page):
    shell = (ROOT / "static/index.html").read_text(encoding="utf-8")
    styles = "\n".join(re.findall(r'<link[^>]+rel="stylesheet"[^>]*>', shell))
    page.set_content(
        f"<head>{styles}</head>"
        '<div id="chat-container"></div><div id="toast"></div>'
        '<button id="tool-notes-btn"></button><button id="rail-notes"></button>'
    )
    page.evaluate("""async () => {
      localStorage.setItem('odysseus-notes-first-open-hint-v1', '1');
      const notes = await import('/static/js/notes.js');
      notes.openPanel();
    }""")


def test_notes_cards_mount_images_locally_and_editor_sends_full_document(page):
    page.set_default_timeout(8000)
    upload = "/api/upload/pixel.png"
    raster = f"data:image/png;base64,{PIXEL}"
    foreign = "https://images.example.test/photo.png"
    source = (
        f"![upload]({upload})\n\n![raster]({raster})\n\n![external]({foreign})\n\n"
        '<details><summary>Details</summary>'
        '<div style="background-image: image-set(\'//images.example.test/bg.png\' 1x)">body</div>'
        '<img srcset="//images.example.test/large.png 2x"><video poster="//images.example.test/poster.png"></video>'
        "</details>"
    )
    notes = [
        {"id": "plain", "title": "Photo note", "content": source, "note_type": "note", "body_revision": "r1"},
        {"id": "draw", "title": "Drawing", "content": f"![]({foreign})", "note_type": "draw", "image_url": foreign},
        {"id": "canvas", "title": "Local drawing", "content": f"![]({upload})", "note_type": "draw", "image_url": upload},
    ]
    writes = []

    def note_api(route):
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json)
            route.fulfill(json={**notes[0], **writes[-1], "body_revision": "r2"})
        else:
            route.fulfill(json={"notes": notes})

    page.route(f"{ORIGIN}/api/notes**", note_api)
    page.route(f"{ORIGIN}{upload}", lambda route: route.fulfill(body=base64.b64decode(PIXEL), content_type="image/png"))
    _mount_notes(page)
    card = page.locator('.note-card[data-note-id="plain"]')
    # A card leads with the note's first image as its thumbnail; the others
    # render in the note window (checked below).
    card.locator('img.note-card-image[alt="upload"]').wait_for()
    page.wait_for_function("""() => document.querySelector(
      '.note-card[data-note-id="plain"] img.note-card-image[alt="upload"]')?.naturalWidth === 1""")
    card.locator("details summary").click()
    assert card.get_by_role("link", name="external").get_attribute("href") == foreign
    assert page.locator('.note-card[data-note-id="draw"] img').count() == 0
    assert page.foreign_requests == []

    # The note window saves the whole document, against the revision it saw.
    page.evaluate("() => window.notesModule.openNoteWindow('plain')")
    _window_body(page).wait_for()
    page.wait_for_function("""() => ['upload', 'raster'].every(alt =>
      document.querySelector(`#note-window-modal .note-window-body img[alt="${alt}"]`)?.naturalWidth === 1)""")
    assert page.foreign_requests == []
    page.locator('#note-window-modal .note-window-toolbar [data-md="source"]').click()
    page.locator('#note-window-modal .note-window-source').fill("Replacement without images")
    page.wait_for_function("() => document.querySelector('.note-card[data-note-id=\"plain\"]') && !document.querySelector('.note-card[data-note-id=\"plain\"] img')")
    assert len(writes) == 1
    assert writes[0]["body_revision"] == "r1"
    assert writes[0]["replace_content"] is True
    assert writes[0]["content"] == "Replacement without images"
    _close_window(page)
    # A drawing opens in the window with its image; nothing loads from elsewhere.
    page.evaluate("() => window.notesModule.openNoteWindow('canvas')")
    page.locator('#note-window-modal .note-window-body img.md-note-image').wait_for(state="attached")
    assert page.foreign_requests == []


def _window_body(page):
    return page.locator('#note-window-modal .note-window-body')


def _replace_body(page, text):
    """Select the whole body and type `text` over it, as a user would."""
    body = _window_body(page)
    body.wait_for()
    body.click()
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type(text)


def _close_window(page):
    page.evaluate("() => document.querySelector('#note-window-modal .modal-close').click()")
    page.locator('#note-window-modal').wait_for(state="detached")


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "mobile"])
def test_edit_typed_during_save_restores_with_new_revision(page, mobile):
    if mobile:
        page.set_viewport_size({"width": 390, "height": 844})
        page.evaluate("window.ontouchstart = null")
    note = {"id": "draft", "title": "Draft test", "note_type": "note",
            "content": "Original text", "body_revision": "r1"}
    pending = []

    def note_api(route):
        if route.request.method != "PUT":
            route.fulfill(json={"notes": [note]})
        elif note["body_revision"] == "r1":
            pending.append(route)
        else:
            note.update(content=route.request.post_data_json["content"], body_revision="r3")
            route.fulfill(json=note)

    page.route(f"{ORIGIN}/api/notes**", note_api)
    _mount_notes(page)
    page.evaluate("() => window.notesModule.openNoteWindow('draft')")
    # The autosave of the first text is held at the server while more is typed.
    with page.expect_request(lambda request: request.method == "PUT"):
        _replace_body(page, "Submitted text")
    page.keyboard.press("End")
    page.keyboard.type(", then a later edit")
    assert len(pending) == 1
    payload = pending[0].request.post_data_json
    assert payload["content"] == "Submitted text" and payload["body_revision"] == "r1"
    assert payload["replace_content"] is True
    # Backups are batched (DRAFT_BACKUP_INTERVAL_MS): the later text must reach
    # the draft while the first save is still held.
    page.wait_for_function(
        "() => JSON.parse(localStorage.getItem('odysseus-note-draft-draft') || 'null')?.content"
        " === 'Submitted text, then a later edit'", timeout=2000)
    assert len(pending) == 1
    # The first save lands at r2: the later text goes next, against r2.
    with page.expect_request(lambda request: request.method == "PUT") as saved:
        note.update(content=payload["content"], body_revision="r2")
        pending.pop().fulfill(json=note)
    assert saved.value.post_data_json["content"] == "Submitted text, then a later edit"
    assert saved.value.post_data_json["body_revision"] == "r2"
    page.wait_for_function("() => !localStorage.getItem('odysseus-note-draft-draft')")
    _close_window(page)


def test_stale_drafts_are_copyable_without_being_applied(page):
    note = {"id": "draft", "title": "Draft test", "note_type": "note",
            "content": "Server text", "body_revision": "r2"}
    writes = []

    def note_api(route):
        if route.request.method == "PUT":
            writes.append(route.request.post_data_json)
            note.update(content=writes[-1]["content"], body_revision="r3")
            route.fulfill(json=note)
        else:
            route.fulfill(json={"notes": [note]})

    page.route(f"{ORIGIN}/api/notes**", note_api)
    page.evaluate("""() => localStorage.setItem('odysseus-note-draft-draft',
      JSON.stringify({content: 'Stale edit', body_revision: 'r1'}))""")
    _mount_notes(page)
    # This test page is not a secure context: give it a clipboard to read back.
    page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {
      configurable: true, value: { writeText: async text => { window.copiedDraft = text; } } })""")
    page.evaluate("() => window.notesModule.openNoteWindow('draft')")
    body = _window_body(page)
    body.wait_for()
    assert body.inner_text() == "Server text", "a stale draft is never laid over the newer note"
    banner = page.locator('#note-window-modal .note-window-banner')
    banner.get_by_role("button", name="Copy draft").click()
    page.wait_for_function("() => window.copiedDraft !== undefined")
    assert "Stale edit" in page.evaluate("() => window.copiedDraft")
    assert banner.get_by_role("button", name="Restore").count() == 0
    assert writes == []

    # Typing on the current revision saves against it, and the stale draft is
    # still there to copy from the next time the note opens.
    _replace_body(page, "Chosen edit on current revision")
    page.wait_for_function("() => !localStorage.getItem('odysseus-note-draft-draft')")
    assert writes[0]["body_revision"] == "r2"
    assert writes[-1]["content"] == "Chosen edit on current revision"
    _close_window(page)
    page.evaluate("() => window.notesModule.openNoteWindow('draft')")
    assert body.inner_text() == "Chosen edit on current revision"
    page.evaluate("() => { window.copiedDraft = undefined; }")
    banner.get_by_role("button", name="Copy draft").click()
    page.wait_for_function("() => window.copiedDraft !== undefined")
    assert "Stale edit" in page.evaluate("() => window.copiedDraft")


def test_task_link_navigates_and_checkbox_still_toggles(page):
    text = "Read the [guide](#guide)"
    note = {"id": "task", "title": "Task with a link", "note_type": "checklist",
            "body_revision": "r0", "content": f"- [ ] {text}",
            "items": [{"index": 0, "text": text, "done": False}]}
    toggles = []

    def note_api(route):
        if route.request.method == "POST":
            toggles.append(route.request.post_data_json)
            done = len(toggles) % 2 == 1
            note.update(
                content=f"- [{'x' if done else ' '}] {text}",
                items=[{"index": 0, "text": text, "done": done}],
                body_revision=f"r{len(toggles)}",
            )
            route.fulfill(json={"note": note})
        else:
            route.fulfill(json={"notes": [note]})

    page.route(f"{ORIGIN}/api/notes**", note_api)
    _mount_notes(page)
    card = page.locator('.note-card[data-note-id="task"]')
    card.get_by_role("link", name="guide").click()
    page.wait_for_url(f"{ORIGIN}/#guide", timeout=2000)
    assert toggles == []

    checkbox = card.get_by_role("checkbox")
    with page.expect_response("**/items/0/toggle"):
        checkbox.click()
    checkbox.and_(card.locator('[aria-checked="true"]')).wait_for()
    with page.expect_response("**/items/0/toggle"):
        checkbox.press("Space")
    checkbox.and_(card.locator('[aria-checked="false"]')).wait_for()
    # Each tick carries the revision it was made on; the task's text and the
    # wanted state ride along (the toggle route's `text` and `done`).
    assert [t["body_revision"] for t in toggles] == ["r0", "r1"]
    assert [t.get("done") for t in toggles] in ([True, False], [None, None])


def test_sanitizer_enforces_referrerpolicy_and_rel_in_real_dompurify(page):
    """Real Chromium + vendored DOMPurify 3.5.1 checks for P2-1 and P3 rel/SVG hardening."""
    res = page.evaluate("""async () => {
      const md = await import('/static/js/markdown.js?v=20261205eventsmorecalendar1');
      const allowedHost = document.createElement('div');
      const renderedHost = document.createElement('div');
      document.body.append(allowedHost, renderedHost);

      const probeHtml = [
        '<img id="bad-img" src="/api/upload/pixel.png" REFERRERPOLICY=" unsafe-url ">',
        '<img id="ok-img" src="/api/upload/pixel.png" referrerpolicy=" No-Referrer ">',
        '<a id="bad-a" href="https://example.org" referrerpolicy="origin" target="_blank" rel="opener external">ext</a>',
        '<svg><image href="https://evil.example/svg.png" width="10" height="10"/><use href="#x"/><foreignObject><div>hi</div></foreignObject></svg>',
      ].join('');

      md.replaceWithSanitizedHtml(allowedHost, probeHtml);
      md.replaceWithRenderedMarkdown(renderedHost, probeHtml);

      const inspect = (root) => ({
        badImgRef: root.querySelector('#bad-img')?.getAttribute('referrerpolicy'),
        okImgRef: root.querySelector('#ok-img')?.getAttribute('referrerpolicy'),
        badARef: root.querySelector('#bad-a')?.getAttribute('referrerpolicy'),
        badARel: root.querySelector('#bad-a')?.getAttribute('rel'),
        svgBlockedTags: root.querySelectorAll('image, use, feimage, foreignobject').length,
      });
      const out = { allowed: inspect(allowedHost), rendered: inspect(renderedHost) };
      allowedHost.remove();
      renderedHost.remove();
      return out;
    }""")
    for branch in ("allowed", "rendered"):
        assert res[branch]["badImgRef"] is None, res
        assert res[branch]["okImgRef"] == "no-referrer", res
        assert res[branch]["badARef"] is None, res
        rel_tokens = set((res[branch]["badARel"] or "").split())
        assert "opener" not in rel_tokens, res
        assert {"noopener", "noreferrer", "external"}.issubset(rel_tokens), res
        assert res[branch]["svgBlockedTags"] == 0, res
    assert page.foreign_requests == []


def test_processed_markdown_preserves_trusted_svg_previews_and_blocks_forged_iframes(page):
    """Real Chromium checks for P2-2: fenced and raw SVG visuals (including inside
    thinking blocks and across repeated edits) survive via unforgeable slot hydration
    while KaTeX, code controls, and task markers stay intact and arbitrary iframes or
    forged slots remain inert."""
    page.add_script_tag(url=f"{ORIGIN}/static/lib/katex/katex.min.js")
    res = page.evaluate("""async () => {
      window.__xss = 0;
      const md = await import('/static/js/markdown.js?v=20261205eventsmorecalendar1');
      const host = document.createElement('div');
      document.body.appendChild(host);

      const initialSource = [
        '<think>',
        'Sketching architecture:',
        '',
        '```svg',
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 40"><title>ThinkSketch</title><rect width="80" height="40" fill="gray"/></svg>',
        '```',
        '</think>',
        '',
        'Initial answer with fenced and raw SVG plus math $\\\\sqrt{x^2 + 1}$:',
        '',
        '```svg',
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 60"><title>Arch</title><script>parent.__xss++</script><rect width="120" height="60" fill="teal"/></svg>',
        '```',
        '',
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 90 90"><title>RawDiagram</title><circle cx="45" cy="45" r="30" fill="navy"/></svg>',
        '',
        '<iframe class="chat-svg-preview" sandbox="allow-scripts allow-same-origin" srcdoc="<script>parent.__xss++</script>"></iframe>',
        '<details><summary>forged</summary><span data-svg-visual-slot="forged-0">forged-text</span><div data-svg-visual-slot="forged-1"></div></details>',
      ].join('\\n');

      md.replaceWithProcessedMarkdown(host, md.squashOutsideCode(initialSource));
      const readState = () => {
        const frames = Array.from(host.querySelectorAll('iframe'));
        const forgedSpan = host.querySelector('span[data-svg-visual-slot="forged-0"]');
        return {
          iframeCount: frames.length,
          titles: frames.map(f => f.getAttribute('title')),
          allSandboxed: frames.every(f => f.getAttribute('sandbox') === ''),
          allNoReferrer: frames.every(f => f.getAttribute('referrerpolicy') === 'no-referrer'),
          allHaveCsp: frames.every(f => Boolean(f.getAttribute('srcdoc')?.includes("default-src 'none'"))),
          thinkingSections: host.querySelectorAll('.thinking-section').length,
          katexSpans: host.querySelectorAll('.katex').length,
          forgedStayedBenignSpan: Boolean(forgedSpan && forgedSpan.textContent === 'forged-text'),
          xss: window.__xss,
        };
      };
      const first = readState();

      // Repeated edit with updated diagram title and code block + [DONE]
      const editedSource = [
        'Edited answer with display math:',
        '',
        '$$\\\\frac{a}{b} + \\\\sum_{i=1}^{n} x_i$$',
        '',
        '```svg',
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><title>Updated</title><circle cx="50" cy="50" r="40" fill="coral"/></svg>',
        '```',
        '',
        '```python',
        'print("ok")',
        '```',
        '',
        '[DONE]',
      ].join('\\n');
      md.replaceWithProcessedMarkdown(host, md.squashOutsideCode(editedSource));
      const second = {
        ...readState(),
        codeButtonSvgs: host.querySelectorAll('pre button svg').length,
        taskDoneSvg: host.querySelectorAll('.task-completed-icon svg').length,
      };

      // Direct replaceWithRenderedMarkdown must still forbid all iframe/srcdoc markup.
      md.replaceWithRenderedMarkdown(
        host,
        '<figure class="chat-svg-visual"><iframe class="chat-svg-preview" sandbox="" srcdoc="<p>x</p>"></iframe></figure>',
      );
      const directIframes = host.querySelectorAll('iframe').length;
      host.remove();
      return { first, second, directIframes };
    }""")
    assert res["first"]["iframeCount"] == 3, res
    assert res["first"]["titles"] == ["ThinkSketch", "Arch", "RawDiagram"], res
    assert res["first"]["allSandboxed"] is True, res
    assert res["first"]["allNoReferrer"] is True, res
    assert res["first"]["allHaveCsp"] is True, res
    assert res["first"]["thinkingSections"] == 1, res
    assert res["first"]["katexSpans"] >= 1, res
    assert res["first"]["forgedStayedBenignSpan"] is True, res
    assert res["first"]["xss"] == 0, res
    assert res["second"]["iframeCount"] == 1, res
    assert res["second"]["titles"] == ["Updated"], res
    assert res["second"]["allSandboxed"] is True, res
    assert res["second"]["allNoReferrer"] is True, res
    assert res["second"]["katexSpans"] >= 1, res
    assert res["second"]["codeButtonSvgs"] >= 3, res
    assert res["second"]["taskDoneSvg"] == 1, res
    assert res["directIframes"] == 0, res
    assert page.foreign_requests == []


def _start_local_http_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}"


def _static_mime_type(path: Path) -> str:
    return {
        ".html": "text/html; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".woff2": "font/woff2",
        ".ico": "image/x-icon",
    }.get(path.suffix.lower(), "application/octet-stream")


def test_referrerpolicy_unsafe_url_blocks_referer_header_on_network_request():
    """Browser-level P2-1 regression: unsafe referrerpolicy on untrusted HTML must not
    override the page's Referrer-Policy: no-referrer header on actual Chromium fetches."""
    if sync_playwright is None:
        pytest.fail("playwright is required for browser tests. Install requirements-dev.txt")

    pixel_bytes = base64.b64decode(PIXEL)
    trap_hits = []

    class TrapHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            trap_hits.append({
                "path": self.path,
                "referer": self.headers.get("Referer", ""),
            })
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(pixel_bytes)

        def log_message(self, *_args):
            return

    class AppHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            req_path = self.path.split("?", 1)[0]
            if req_path == "/":
                body = b"<!doctype html><html><head><meta charset='utf-8'></head><body></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
                return
            rel = req_path.lstrip("/")
            full = (ROOT / rel).resolve()
            static_root = (ROOT / "static").resolve()
            if not str(full).startswith(str(static_root) + os.sep) or not full.is_file():
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", _static_mime_type(full))
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(full.read_bytes())

        def log_message(self, *_args):
            return

    trap_server, trap_thread, trap_origin = _start_local_http_server(TrapHandler)
    app_server, app_thread, app_origin = _start_local_http_server(AppHandler)
    try:
        with sync_playwright() as playwright:
            launch_kwargs = {"headless": True, "args": ["--disable-dev-shm-usage", "--no-sandbox"]}
            if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"):
                launch_kwargs["executable_path"] = os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"]
            browser = playwright.chromium.launch(**launch_kwargs)
            try:
                browser_page = browser.new_page()
                browser_page.goto(f"{app_origin}/?secret=token-98765#frag", wait_until="domcontentloaded")
                attrs = browser_page.evaluate("""async (trapOrigin) => {
                  const md = await import('/static/js/markdown.js?v=20261205eventsmorecalendar1');
                  const allowedHost = document.createElement('div');
                  const renderedHost = document.createElement('div');
                  document.body.append(allowedHost, renderedHost);

                  const loadDone = (root, id) => new Promise((resolve) => {
                    const img = root.querySelector(id);
                    if (!img || img.complete) { resolve(); return; }
                    img.addEventListener('load', () => resolve(), { once: true });
                    img.addEventListener('error', () => resolve(), { once: true });
                    setTimeout(resolve, 2000);
                  });

                  md.replaceWithSanitizedHtml(
                    allowedHost,
                    `<img id="a-img" src="${trapOrigin}/allowed.png" referrerpolicy="unsafe-url">`,
                  );
                  md.replaceWithRenderedMarkdown(
                    renderedHost,
                    `<img id="r-img" src="${trapOrigin}/rendered.png" REFERRERPOLICY="unsafe-url">`
                    + `<svg><image href="${trapOrigin}/svg-leak.png" width="10" height="10"/></svg>`,
                  );
                  await Promise.all([loadDone(allowedHost, '#a-img'), loadDone(renderedHost, '#r-img')]);
                  await new Promise(r => setTimeout(r, 150));
                  return {
                    allowedRef: allowedHost.querySelector('#a-img')?.getAttribute('referrerpolicy'),
                    renderedRef: renderedHost.querySelector('#r-img')?.getAttribute('referrerpolicy'),
                  };
                }""", trap_origin)
            finally:
                browser.close()
    finally:
        app_server.shutdown()
        trap_server.shutdown()
        app_server.server_close()
        trap_server.server_close()
        app_thread.join(timeout=5)
        trap_thread.join(timeout=5)

    assert attrs == {"allowedRef": None, "renderedRef": None}, attrs
    hit_paths = [h["path"] for h in trap_hits]
    assert "/allowed.png" in hit_paths and "/rendered.png" in hit_paths, trap_hits
    assert "/svg-leak.png" not in hit_paths, trap_hits
    assert all(h["referer"] == "" for h in trap_hits), trap_hits


def test_service_worker_offline_mjs_import_succeeds_under_vary_origin():
    """Browser-level P1-1 regression: service worker must serve precached DOMPurify (.mjs)
    and markdown.js offline even when responses carry Vary: Origin from CORSMiddleware."""
    if sync_playwright is None:
        pytest.fail("playwright is required for browser tests. Install requirements-dev.txt")

    class VaryStaticHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            req_path = self.path.split("?", 1)[0]
            headers = [("Vary", "Origin")]
            origin = self.headers.get("Origin")
            if origin:
                headers.append(("Access-Control-Allow-Origin", origin))
                headers.append(("Access-Control-Allow-Credentials", "true"))

            if req_path == "/static/sw-offline-test.html":
                body = b"<!doctype html><html><head><meta charset='utf-8'></head><body>SW Test</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
                return

            rel = req_path.lstrip("/")
            full = (ROOT / rel).resolve()
            static_root = (ROOT / "static").resolve()
            if not str(full).startswith(str(static_root) + os.sep) or not full.is_file():
                self.send_response(404)
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", _static_mime_type(full))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(full.read_bytes())

        def log_message(self, *_args):
            return

    sw_server, sw_thread, sw_origin = _start_local_http_server(VaryStaticHandler)
    try:
        with sync_playwright() as playwright:
            launch_kwargs = {"headless": True, "args": ["--disable-dev-shm-usage", "--no-sandbox"]}
            if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"):
                launch_kwargs["executable_path"] = os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"]
            browser = playwright.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context()
                sw_page = context.new_page()
                sw_page.goto(f"{sw_origin}/static/sw-offline-test.html", wait_until="load")
                install = sw_page.evaluate("""async () => {
                  await navigator.serviceWorker.register('/static/sw.js?v=regression1');
                  await navigator.serviceWorker.ready;
                  if (!navigator.serviceWorker.controller) {
                    await new Promise((res) => {
                      navigator.serviceWorker.addEventListener('controllerchange', res, { once: true });
                      setTimeout(res, 5000);
                    });
                  }
                  const cacheKeys = await caches.keys();
                  const cache = await caches.open(cacheKeys[0]);
                  const purifyResp = await cache.match('/static/lib/dompurify/purify.es.mjs');
                  return {
                    controlled: Boolean(navigator.serviceWorker.controller),
                    cacheKeys,
                    purifyCached: Boolean(purifyResp),
                    purifyVary: purifyResp ? purifyResp.headers.get('vary') : null,
                  };
                }""")
                context.set_offline(True)
                offline = sw_page.evaluate("""async () => {
                  const pur = await import('/static/lib/dompurify/purify.es.mjs');
                  const md = await import('/static/js/markdown.js?v=20261205eventsmorecalendar1');
                  return {
                    purifyVersion: pur.default?.version || null,
                    hasSanitize: typeof md.sanitizeAllowedHtml === 'function',
                    hasProcessed: typeof md.replaceWithProcessedMarkdown === 'function',
                  };
                }""")
                context.close()
            finally:
                browser.close()
    finally:
        sw_server.shutdown()
        sw_server.server_close()
        sw_thread.join(timeout=5)

    assert install["controlled"] is True, install
    assert install["purifyCached"] is True, install
    assert install["purifyVary"] == "Origin", install
    assert offline["purifyVersion"] == "3.5.1", offline
    assert offline["hasSanitize"] is True, offline
    assert offline["hasProcessed"] is True, offline
