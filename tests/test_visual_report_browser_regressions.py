"""Browser regressions for visual reports, story presentation, and research panel UI.

Exercises the real Chromium DOM with the shipped panel module, markdown module,
app stylesheet, and generated visual report HTML:
1. History -> Read formats Markdown safely with external images rewritten to links
   and zero outbound requests for HTML or Markdown images (plus escaped fallback).
2. Story presentation mode preserves leading introduction content before the
   first H2 exactly once, without adding an empty slide when none exists.
3. Searchable model and endpoint pickers rebuild their option list after clearing
   a no-match filter on close and reopen.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from src.visual_report import generate_visual_report


def _run_node_playwright(script: str, *args: str) -> dict:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    result = subprocess.run(
        ["node", "-e", script, *args],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode == 77:
        pytest.skip("playwright not installed")
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_story_mode_preserves_leading_introduction_exactly_once(tmp_path, width, height):
    intro_report = (
        "# Battery Storage Outlook\n\n"
        "Key takeaway paragraph before any section heading.\n\n"
        "## First Section\n\n"
        "Details for section one.\n\n"
        "## Second Section\n\n"
        "Details for section two.\n"
    )
    no_intro_report = (
        "# Direct Section Report\n\n"
        "## First Section\n\n"
        "Only sectioned content here.\n\n"
        "## Second Section\n\n"
        "More sectioned content.\n"
    )
    intro_file = tmp_path / "intro.html"
    no_intro_file = tmp_path / "no-intro.html"
    intro_file.write_text(
        generate_visual_report("Battery Storage Outlook", intro_report, sources=[], stats={}, session_id="rp-intro"),
        encoding="utf-8",
    )
    no_intro_file.write_text(
        generate_visual_report("Direct Section Report", no_intro_report, sources=[], stats={}, session_id="rp-nointro"),
        encoding="utf-8",
    )

    script = r"""
const fs = require('node:fs'), assert = require('node:assert/strict');
let chromium;
try { ({ chromium } = require('playwright')); }
catch (error) { if (error.code === 'MODULE_NOT_FOUND') process.exit(77); throw error; }
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const origin = process.env.ODYSSEUS_TEST_STATIC_ORIGIN;
    const width = Number(process.argv[3]);
    const height = Number(process.argv[4]);
    const page = await browser.newPage({ viewport: { width, height } });
    const errors = [], consoleErrors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()); });

    await page.route(origin + '/story-intro*', r => r.fulfill({
      contentType: 'text/html',
      body: fs.readFileSync(process.argv[1], 'utf8'),
    }));
    await page.route(origin + '/story-nointro*', r => r.fulfill({
      contentType: 'text/html',
      body: fs.readFileSync(process.argv[2], 'utf8'),
    }));

    // 1. Report with H1 + takeaway paragraph + two H2 sections opened via ?present=1
    await page.goto(origin + '/story-intro?present=1', { waitUntil: 'networkidle' });
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    await page.waitForFunction(() => !document.documentElement.classList.contains('story-pending'));

    const articleText = await page.locator('main.content').innerText();
    assert(articleText.includes('Key takeaway paragraph before any section heading.'));

    const slides = await page.locator('#story-stage .story-slide').evaluateAll(nodes =>
      nodes.map(n => n.innerText)
    );
    // Cover + Overview + Part 1 + Part 2 = 4 slides
    assert.equal(slides.length, 4, JSON.stringify(slides));
    const introHits = slides.filter(t => t.includes('Key takeaway paragraph before any section heading.'));
    assert.equal(introHits.length, 1, JSON.stringify(slides));
    assert(slides[1].includes('Key takeaway paragraph before any section heading.'));
    assert(slides[2].includes('Details for section one.'));
    assert(slides[3].includes('Details for section two.'));

    assert.equal(await page.locator('#story-counter').innerText(), '1 / 4');
    await page.keyboard.press('ArrowRight');
    assert.equal(await page.locator('#story-counter').innerText(), '2 / 4');
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.getElementById('story-mode').classList.contains('is-open'));

    // 2. Report with no leading intro should not add an empty Overview slide
    await page.goto(origin + '/story-nointro?present=1', { waitUntil: 'networkidle' });
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    const noIntroSlides = await page.locator('#story-stage .story-slide').count();
    assert.equal(noIntroSlides, 3);

    assert.deepEqual(errors, []);
    assert.deepEqual(consoleErrors, []);
    console.log(JSON.stringify({ width, introSlides: slides.length, noIntroSlides }));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    out = _run_node_playwright(script, str(intro_file), str(no_intro_file), str(width), str(height))
    assert out["introSlides"] == 4
    assert out["noIntroSlides"] == 3


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_research_panel_inline_read_and_picker_search_reset_in_browser(width, height):
    script = r"""
const assert = require('node:assert/strict');
let chromium;
try { ({ chromium } = require('playwright')); }
catch (error) { if (error.code === 'MODULE_NOT_FOUND') process.exit(77); throw error; }
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const origin = process.env.ODYSSEUS_TEST_STATIC_ORIGIN;
    const width = Number(process.argv[1]);
    const height = Number(process.argv[2]);
    const page = await browser.newPage({ viewport: { width, height } });
    const errors = [], consoleErrors = [], externalRequests = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()); });

    await page.route('**/*', async route => {
      const url = route.request().url();
      if (!url.startsWith(origin + '/')) {
        externalRequests.push(url);
        return route.abort();
      }
      const pathname = new URL(url).pathname;
      if (pathname === '/panel-test') {
        return route.fulfill({
          contentType: 'text/html',
          body: `<!doctype html><html><head>
            <meta charset="utf-8">
            <link rel="stylesheet" href="/static/css/00-tokens.css">
            <link rel="stylesheet" href="/static/css/17-research.css">
          </head><body><div id="chat-container"></div></body></html>`,
        });
      }
      if (pathname === '/api/model-endpoints') {
        return route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify([
            { id: 'ep-alpha', name: 'Alpha Endpoint', is_enabled: true, model_type: 'llm', models: ['alpha-1', 'alpha-2'] },
            { id: 'ep-beta', name: 'Beta Endpoint', is_enabled: true, model_type: 'llm', models: ['beta-1'] },
          ]),
        });
      }
      if (pathname === '/api/settings') {
        return route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({ research_search_provider: '' }),
        });
      }
      if (pathname === '/api/research/active') {
        return route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({ tasks: [] }),
        });
      }
      if (pathname === '/api/research/library') {
        return route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({
            research: [{
              id: 'rp-untrusted',
              status: 'done',
              query: 'Security Check Report',
              started_at: Date.now() / 1000,
              duration: '4s',
              source_count: 1,
            }],
          }),
        });
      }
      if (pathname === '/api/research/result-peek/rp-untrusted') {
        return route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({
            result: [
              '## Findings',
              '',
              '**Summary** verified in browser.',
              '',
              '![md-tracker](https://example.invalid/md.png)',
              '',
              '<img src="https://example.invalid/html.png" alt="html-tracker">',
              '',
              '<script>window.__inlineXss = true;</script>',
            ].join('\n'),
            sources: [{ title: 'Safe Source', url: 'https://example.org/doc' }],
          }),
        });
      }
      if (pathname.startsWith('/api/')) {
        return route.fulfill({ contentType: 'application/json', body: '{}' });
      }
      return route.continue();
    });

    await page.goto(origin + '/panel-test', { waitUntil: 'networkidle' });
    await page.evaluate(async () => {
      const md = await import('/static/js/markdown.js');
      const panel = await import('/static/js/research/panel.js');
      window.__panel = panel;
      window.__md = md;
      panel.init('', md, null);
      panel.openPanel();
    });
    await page.locator('#research-pane').waitFor({ state: 'visible' });

    // Finding 3: search no-matches, close via picker button, reopen -> options rebuilt
    const settingsBody = page.locator('#research-settings-body');
    if (!(await settingsBody.isVisible())) {
      await page.locator('#research-settings-toggle').click();
    }
    await page.waitForFunction(() => document.querySelectorAll('#research-endpoint option').length >= 3);
    await page.waitForFunction(() => document.querySelectorAll('#research-model option').length >= 2);

    for (const selectId of ['research-endpoint', 'research-model']) {
      const picker = page.locator(`#${selectId} + .research-picker`);
      const btn = picker.locator('.research-picker-btn');
      const input = picker.locator('.research-picker-search');
      await btn.click();
      const initialCount = await picker.locator('.research-picker-option').count();
      assert(initialCount >= 2, `${selectId} expected >=2 options, got ${initialCount}`);

      await input.fill('zzzz');
      assert.equal(await picker.locator('.research-picker-option').count(), 0);
      assert(await picker.locator('.research-picker-empty').isVisible());

      // Close via picker button, then reopen
      await btn.click();
      assert.equal(await picker.locator('.research-picker-menu').isVisible(), false);
      await btn.click();
      assert.equal(await input.inputValue(), '');
      assert.equal(await picker.locator('.research-picker-empty').count(), 0);
      assert.equal(await picker.locator('.research-picker-option').count(), initialCount);
      await btn.click();
    }

    // Finding 1: History -> Read formats Markdown and prevents external image requests / XSS
    await page.locator('#research-pane [data-research-tab="history"]').click();
    const card = page.locator('#research-past-list .research-job-card[data-job-id="rp-untrusted"]');
    await card.waitFor({ state: 'visible' });
    await card.locator('[data-action="read"]').click();
    const body = card.locator('.research-job-result .research-job-report-body');
    await body.waitFor({ state: 'visible' });
    await page.waitForTimeout(200);

    const h2Text = await body.locator('h2').innerText();
    const strongText = await body.locator('strong').innerText();
    const bodyText = await body.innerText();
    assert.equal(h2Text.trim(), 'Findings');
    assert.equal(strongText.trim(), 'Summary');
    assert(!bodyText.includes('## Findings'), bodyText);
    assert(!bodyText.includes('**Summary**'), bodyText);
    assert.equal(await body.locator('img[src], img[srcset]').count(), 0);
    assert.equal(await body.locator('a[href="https://example.invalid/md.png"]').count(), 1);
    assert.equal(await body.locator('script').count(), 0);
    assert.equal(await page.evaluate(() => Boolean(window.__inlineXss)), false);
    assert.deepEqual(externalRequests, []);

    // Fallback path when markdownModule is null escapes raw HTML/Markdown safely
    await page.evaluate(() => {
      window.__panel.closePanel();
      window.__panel.init('', null, null);
      window.__panel.openPanel();
    });
    await page.locator('#research-pane [data-research-tab="history"]').click();
    const fallbackCard = page.locator('#research-past-list .research-job-card[data-job-id="rp-untrusted"]');
    await fallbackCard.waitFor({ state: 'visible' });
    await fallbackCard.locator('[data-action="read"]').click();
    const fallbackBody = fallbackCard.locator('.research-job-result .research-job-report-body');
    await fallbackBody.waitFor({ state: 'visible' });
    await page.waitForTimeout(150);

    assert.equal(await fallbackBody.locator('pre').count(), 1);
    assert.equal(await fallbackBody.locator('img').count(), 0);
    assert.equal(await fallbackBody.locator('script').count(), 0);
    assert((await fallbackBody.locator('pre').innerText()).includes('<img src="https://example.invalid/html.png"'));
    assert.deepEqual(externalRequests, []);

    assert.deepEqual(errors, []);
    assert.deepEqual(consoleErrors, []);
    console.log(JSON.stringify({ width, h2Text, strongText, externalRequests: externalRequests.length }));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    out = _run_node_playwright(script, str(width), str(height))
    assert out["h2Text"] == "Findings"
    assert out["strongText"] == "Summary"
    assert out["externalRequests"] == 0
