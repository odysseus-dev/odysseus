"""Text the reader cuts out of a cleaned mail never brings markup to life."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(
    not shutil.which("node") or not (_REPO / "node_modules" / "playwright").exists(),
    reason="needs node and playwright",
)
_MARK = '<svg onload="window.hit=1"></svg>'
_QUOTED = _MARK.replace('"', "&quot;")

_SCRIPT = r"""
import fs from 'node:fs';
import { chromium } from 'playwright';
const [root, bodies] = [process.cwd(), JSON.parse(process.env.MAIL_BODIES)];
const browser = await chromium.launch();
try {
  const page = await browser.newPage();
  await page.route('http://reader.test/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><div id="mail"></div>' });
    const file = root + path;
    if (!path.endsWith('.js') || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
    return route.fulfill({ contentType: 'text/javascript', body: fs.readFileSync(file) });
  });
  await page.goto('http://reader.test/');
  console.log(JSON.stringify(await page.evaluate(async bodies => {
    const { _safeRenderEmailBody } = await import('/static/js/emailLibrary/bodyRender.js');
    const mail = document.getElementById('mail');
    const out = [];
    for (const body_html of bodies) {
      for (const bubblesOff of [false, true]) {
        localStorage.clear();
        if (bubblesOff) localStorage.setItem('odysseus.email.bubblesDisabled', '1');
        mail.innerHTML = _safeRenderEmailBody({ body_html, body: '', subject: 'Hello', from: 'a@example.com' });
        out.push([mail.textContent.includes('Hello there'), mail.querySelectorAll('[onload]').length]);
      }
    }
    await new Promise(done => setTimeout(done, 200));
    return { out, hit: window.hit || 0 };
  }, bodies)));
} finally { await browser.close(); }
"""


def test_cut_and_joined_mail_stays_text():
    bodies = [
        f"<p>Hello there</p><!-- a -\n--- Original message ---\n-> {_MARK} -->",
        f"<p>Hello there</p><!-- On Monday Bob wrote: {_MARK} -->",
        f"<p>Hello there</p><!--[if mso]>{_MARK}<![endif]-->",
        f'<p title="a &quot;\n--- Original message ---\n&gt;{_QUOTED}">Hello there</p>',
        f'<p title="From: &quot;&gt;{_QUOTED}">Hello there</p>',
    ]
    run = subprocess.run(["node", "--input-type=module"], input=_SCRIPT, text=True, capture_output=True,
                         cwd=_REPO, timeout=60, env={**os.environ, "MAIL_BODIES": json.dumps(bodies)})
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"out": [[True, 0]] * 10, "hit": 0}
