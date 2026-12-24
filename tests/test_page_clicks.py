"""Clicks in the page must reach the code behind them."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INLINE_HANDLER = re.compile(r"<[a-z][^<>]*\son[a-z]+=[\\]?[\"'`]", re.I)


def test_the_page_uses_no_inline_event_handlers():
    """The page's security rules only run scripts with a nonce, so a handler
    written as an attribute (onclick="...") is blocked and does nothing."""
    files = [
        path
        for folder in ("static", "frontend/src")
        for path in (ROOT / folder).rglob("*")
        if path.suffix in {".js", ".html"} and "lib" not in path.parts
    ]
    assert files
    found = [
        f"{path.relative_to(ROOT)}: {match.group(0)[:80]}"
        for path in files
        for match in INLINE_HANDLER.finditer(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def _in_browser(body):
    """Run `body` in an empty page of the app's origin, with an empty API behind it."""
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    script = """
      import { chromium } from 'playwright';
      const browser = await chromium.launch({ headless: true });
      const page = await browser.newPage();
      await page.route('**/api/**', route => route.fulfill({ json: { items: [] } }));
      await page.goto(`${process.env.ODYSSEUS_TEST_STATIC_ORIGIN}/static/js/documentStats.js`);
      await page.setContent('<div id="models"></div>');
      const result = await page.evaluate(async () => {%s});
      console.log(JSON.stringify(result));
      await browser.close();
    """ % body
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_an_empty_model_list_leads_to_the_settings():
    opened = _in_browser("""
        const opened = [];
        window._isAdmin = true;
        window.settingsModule = { open: tab => opened.push(tab) };
        const models = (await import('/static/js/models.js')).default;
        await models.refreshModels(true);
        document.querySelector('.models-empty-state a').click();
        return opened;
    """)
    assert opened == ["services"]


def test_new_canvas_opens_the_image_editor_and_cancel_returns_to_the_start_page():
    seen = _in_browser("""
        const until = async (what) => {
          for (let i = 0; i < 200; i++) {
            const found = what();
            if (found) return found;
            await new Promise(done => setTimeout(done, 25));
          }
          throw new Error('timed out: ' + what);
        };
        const byId = id => document.getElementById(id);
        const settle = () => new Promise(done => setTimeout(done, 300));
        const shown = () => [
          !!document.querySelector('#gallery-editor-container > .ge-editor-body'),
          !!byId('gallery-editor-new'),
        ];
        const gallery = await import('/static/js/gallery.js');
        gallery.openGallery();
        (await until(() => byId('gallery-editor-tab'))).click();

        (await until(() => byId('gallery-editor-new'))).click();
        (await until(() => byId('ge-canvas-prompt-cancel'))).click();
        await settle();
        const cancelled = shown();

        byId('gallery-editor-new').click();
        await until(() => byId('ge-canvas-size-overlay').style.display !== 'none');
        byId('ge-canvas-prompt-ok').click();
        await settle();
        return { cancelled, created: shown() };
    """)
    assert seen == {"cancelled": [False, True], "created": [True, False]}


def test_the_page_offers_the_modules_other_scripts_look_up():
    """static/js reaches these through `window`, so static/app.js has to set them."""
    app = (ROOT / "static/app.js").read_text(encoding="utf-8")
    for name in ("settingsModule", "adminModule", "presetsModule", "uiModule", "sessionModule"):
        assert f"window.{name} = {name};" in app
