"""DOM-XSS regressions for email plain-text linkification helpers."""

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_HELPER = _REPO / "static" / "js" / "emailLibrary" / "utils.js"
_BODY_RENDER = _REPO / "static" / "js" / "emailLibrary" / "bodyRender.js"
_HAS_NODE = shutil.which("node") is not None


def _run(js: str) -> str:
    proc = subprocess.run(
        ["node", "--input-type=module"],
        input=js,
        capture_output=True,
        text=True,
        cwd=str(_REPO),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_plain_text_linkify_escapes_href_attribute_without_double_escaping():
    js = textwrap.dedent(
        f"""
        globalThis.document = {{
          createElement() {{
            return {{
              set textContent(v) {{
                this._t = String(v ?? '')
                  .replace(/&/g, '&amp;')
                  .replace(/</g, '&lt;')
                  .replace(/>/g, '&gt;')
                  .replace(/"/g, '&quot;')
                  .replace(/'/g, '&#39;');
              }},
              get innerHTML() {{ return this._t || ''; }}
            }};
          }}
        }};
        const {{ _escLinkify }} = await import('{_HELPER.as_posix()}');
        const out = _escLinkify('See https://example.test/path?a=1&b=2 and www.example.test/a`b');
        console.log(JSON.stringify(out));
        """
    )

    html = json.loads(_run(js))

    assert 'href="https://example.test/path?a=1&amp;b=2"' in html
    assert "amp;amp" not in html
    assert 'href="https://www.example.test/a&#96;b"' in html


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_email_url_scheme_checks_strip_embedded_controls():
    js = textwrap.dedent(
        f"""
        import fs from 'node:fs';
        import {{ compactUrlSchemeValue }} from '{(_REPO / "static/js/shared/domain/urlSchemes.js").as_uri()}';

        let source = fs.readFileSync('{_HELPER.as_posix()}', 'utf8');
        source = source
          .replace("'../shared/domain/urlSchemes.js'", "'{(_REPO / "static/js/shared/domain/urlSchemes.js").as_uri()}'")
          .replace("'../document/domain/documentKinds.js'", "'{(_REPO / "static/js/document/domain/documentKinds.js").as_uri()}'")
          .replace('function _isDangerousUrl', 'export function _isDangerousUrl')
          .replace('function _isDangerousSrcset', 'export function _isDangerousSrcset');

        const mod = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
        const checks = {{
          compact: compactUrlSchemeValue('java\\n script:\\talert(1)'),
          jsUrl: mod._isDangerousUrl('java\\n script:\\talert(1)'),
          vbUrl: mod._isDangerousUrl('vb\\rscript:msgbox(1)'),
          dataUrl: mod._isDangerousUrl(' data:text/html,<script>alert(1)</script>'),
          httpUrl: mod._isDangerousUrl('https://example.test/?q=javascript:alert(1)'),
          srcset: mod._isDangerousSrcset('https://safe.test/a.png 1x, java\\nscript:alert(1) 2x'),
        }};
        console.log(JSON.stringify(checks));
        """
    )

    checks = json.loads(_run(js))

    assert checks["compact"] == "javascript:alert(1)"
    assert checks["jsUrl"] is True
    assert checks["vbUrl"] is True
    assert checks["dataUrl"] is True
    assert checks["httpUrl"] is False
    assert checks["srcset"] is True


def test_email_html_sanitizer_runs_to_fixpoint():
    source = _HELPER.read_text(encoding="utf-8")

    assert "function _sanitizeHtmlOnce(html)" in source
    assert "for (let i = 0; i < 4; i++)" in source
    assert "const next = _sanitizeHtmlOnce(out);" in source
    assert "if (next === out) break;" in source


def test_html_email_body_linkifies_bare_urls_after_sanitizing():
    source = _BODY_RENDER.read_text(encoding="utf-8")

    assert "function _linkifyBareUrlsInHtml(html)" in source
    assert "globalThis.NodeFilter" in source
    assert "const walker = doc.createTreeWalker(root, SHOW_TEXT);" in source
    assert "parent.closest('a, script, style, textarea')" in source
    assert "anchor.target = '_blank'" in source
    assert "anchor.rel = 'noopener noreferrer'" in source
    assert "return _linkifyBareUrlsInHtml(_sanitizeHtml(html || ''));" in source
    assert "rendered = _sanitizeEmailBodyHtml(data.body_html);" in source
    assert "return _sanitizeEmailBodyHtml(html || '').replace(" in source
    assert "_prepareEmailInlineImages(_sanitizeEmailBodyHtml(data.body_html))" in source


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_email_text_and_style_sanitization_in_a_real_dom():
    cases = [
        ("See https://example.test/contact?email=jane@example.test&next=1 and bob@example.test.",
         ["https://example.test/contact?email=jane@example.test&next=1", "mailto:bob@example.test"]),
        ("https://alice@example.test/path", ["https://alice@example.test/path"]),
        ("www.example.test/?email=jane@example.test", ["https://www.example.test/?email=jane@example.test"]),
        ("<https://example.test/path> and \"jane@example.test\"",
         ["https://example.test/path", "mailto:jane@example.test"]),
        ("(https://example.test/path), jane@example.test!",
         ["https://example.test/path", "mailto:jane@example.test"]),
        ("https://example.test/?literal=&quot;&next=1", ["https://example.test/?literal=&quot;&next=1"]),
        ('<img src=x onerror="alert(1)"> jane@example.test', ["mailto:jane@example.test"]),
        ("No links\njust <plain> & text", []),
    ]
    script = r'''
      import { chromium } from 'playwright';
      const browser = await chromium.launch({ headless: true });
      try {
        const page = await browser.newPage();
        const origin = process.env.ODYSSEUS_TEST_STATIC_ORIGIN;
        await page.goto(`${origin}/static/js/documentStats.js`);
        const results = await page.evaluate(async (cases) => {
          const { _escLinkify, _sanitizeHtml } = await import('/static/js/emailLibrary/utils.js');
          const styled = document.createElement('template');
          styled.innerHTML = _sanitizeHtml('<p style="color: red; font-weight: bold">message</p>');
          const style = styled.content.querySelector('p').getAttribute('style');
          if (style !== 'font-weight: bold') throw new Error('Unexpected sanitized email style: ' + style);
          return cases.map(([raw]) => {
            const div = document.createElement('div');
            div.innerHTML = _escLinkify(raw);
            return {
              text: div.textContent,
              hrefs: [...div.querySelectorAll('a')].map(a => a.getAttribute('href')),
              otherElements: [...div.querySelectorAll('*')].map(e => e.tagName).filter(t => t !== 'A'),
              unsafeBlankLink: [...div.querySelectorAll('a[target="_blank"]')]
                .some(a => !a.relList.contains('noopener') || !a.relList.contains('noreferrer')),
            };
          });
        }, JSON.parse(process.env.ODYSSEUS_LINKIFY_CASES));
        console.log(JSON.stringify(results));
      } finally {
        await browser.close();
      }
    '''
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=_REPO,
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "ODYSSEUS_LINKIFY_CASES": json.dumps(cases)},
    )
    assert result.returncode == 0, result.stderr
    results = json.loads(result.stdout)
    for (raw, hrefs), actual in zip(cases, results, strict=True):
        assert actual == {"text": raw, "hrefs": hrefs, "otherElements": [], "unsafeBlankLink": False}, raw
