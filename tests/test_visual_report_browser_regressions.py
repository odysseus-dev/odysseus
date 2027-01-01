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
    await page.route(origin + '/api/**', r => r.fulfill({
      contentType: 'application/json',
      body: '{}',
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

    // Finding 2: links inside Read view use theme color, not default browser blue
    const linkColor = await body.locator('a[href="https://example.invalid/md.png"]').evaluate(
      el => getComputedStyle(el).color
    );
    assert.notEqual(linkColor, 'rgb(0, 0, 238)', `Read link fell back to browser default blue: ${linkColor}`);

    // Finding 3: history heading, description, and toolbar collapse completely while reading
    const layoutMetrics = await page.evaluate(() => {
      const container = document.querySelector('#research-pane .research-history-card');
      const expanded = document.querySelector('#research-past-list .research-job-card.doclib-card-expanded');
      const titleRow = document.querySelector('#research-pane .research-history-title-row');
      const desc = document.querySelector('#research-pane .research-history-desc');
      const toolbar = document.querySelector('#research-pane .research-history-toolbar');
      const cRect = container.getBoundingClientRect();
      const eRect = expanded.getBoundingClientRect();
      return {
        topOffset: Math.round(eRect.top - cRect.top),
        titleDisplay: getComputedStyle(titleRow).display,
        descDisplay: getComputedStyle(desc).display,
        toolbarDisplay: getComputedStyle(toolbar).display,
        toolbarHeight: Math.round(toolbar.getBoundingClientRect().height),
      };
    });
    assert.equal(layoutMetrics.titleDisplay, 'none');
    assert.equal(layoutMetrics.descDisplay, 'none');
    assert.equal(layoutMetrics.toolbarDisplay, 'none');
    assert.equal(layoutMetrics.toolbarHeight, 0);
    assert(layoutMetrics.topOffset < 40, JSON.stringify(layoutMetrics));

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


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_story_toc_keyboard_focus_and_html_export_in_browser(tmp_path, width, height):
    filler = ("\n\n".join(["Paragraph of detailed research findings for scrolling."] * 14))
    report_md = (
        "# Long Visual Report\n\n"
        "Lead overview paragraph before sections.\n\n"
        f"## Section Alpha\n\n{filler}\n\n"
        f"## Section Beta\n\n{filler}\n\n"
        f"## Section Gamma\n\n{filler}\n"
    )
    report_file = tmp_path / "long-report.html"
    report_file.write_text(
        generate_visual_report(
            "Long Visual Report",
            report_md,
            sources=[{"title": "Primary Source", "url": "https://example.org/src"}],
            stats={"Rounds": 2, "URLs": 1},
            session_id="rp-long-story",
        ),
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
    const width = Number(process.argv[2]);
    const height = Number(process.argv[3]);
    const page = await browser.newPage({ viewport: { width, height } });
    const errors = [], consoleErrors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()); });

    await page.route(origin + '/long-report*', r => r.fulfill({
      contentType: 'text/html',
      body: fs.readFileSync(process.argv[1], 'utf8'),
    }));
    await page.route(origin + '/api/**', r => r.fulfill({
      contentType: 'application/json',
      body: '{}',
    }));

    await page.goto(origin + '/long-report', { waitUntil: 'networkidle' });

    // Capture the downloaded HTML blob from Export -> HTML
    await page.evaluate(() => {
      window.__exportedBlob = null;
      const origCreate = URL.createObjectURL.bind(URL);
      URL.createObjectURL = (blob) => {
        window.__exportedBlob = blob;
        return origCreate(blob);
      };
    });

    // Open Story mode and verify no duplicate IDs exist inside #story-stage (Finding 1)
    await page.locator('#btn-present').click();
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    const originalSlideCount = await page.locator('#story-stage .story-slide').count();
    assert.equal(originalSlideCount, 6); // Cover + Overview + 3 sections + Sources
    assert.equal(await page.locator('#story-stage [id]').count(), 0);

    // Finding 4: Space on Previous goes back (not forward), Space on Exit closes Story,
    // and Tab stays trapped inside #story-mode while background is inert.
    assert.equal(await page.evaluate(() => document.querySelector('.layout').inert), true);
    await page.locator('#story-next').click();
    assert.equal(await page.locator('#story-counter').innerText(), '2 / 6');

    await page.locator('#story-prev').focus();
    await page.keyboard.press('Space');
    assert.equal(await page.locator('#story-counter').innerText(), '1 / 6');

    await page.locator('#story-next').click();
    assert.equal(await page.locator('#story-counter').innerText(), '2 / 6');

    // Tabbing repeatedly from #story-next must remain inside #story-mode
    await page.locator('#story-next').focus();
    for (let i = 0; i < 8; i++) {
      await page.keyboard.press('Tab');
      const insideStory = await page.evaluate(() => {
        const sm = document.getElementById('story-mode');
        return Boolean(sm && sm.contains(document.activeElement));
      });
      assert.equal(insideStory, true, `Tab ${i + 1} escaped #story-mode`);
    }

    await page.locator('#story-exit').focus();
    await page.keyboard.press('Space');
    await page.waitForFunction(() => !document.getElementById('story-mode').classList.contains('is-open'));
    assert.equal(await page.evaluate(() => document.querySelector('.layout').inert), false);

    // Finding 1: TOC / mobile section nav still scrolls to the real heading after Story view
    assert.equal(await page.evaluate(() => {
      const h = document.getElementById('section-gamma');
      return Boolean(h && h.closest('main.content'));
    }), true);
    if (width >= 900) {
      await page.locator('.toc-sidebar a[href="#section-gamma"]').click();
    } else {
      await page.locator('#mobile-section-select').selectOption('section-gamma');
    }
    await page.waitForFunction(() => window.scrollY > 200);
    const scrolledY = await page.evaluate(() => window.scrollY);
    assert(scrolledY > 200, `Expected scrollY > 200, got ${scrolledY}`);

    // Finding 5: Export -> HTML after using Story strips built slides & open state
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.locator('#btn-present').click();
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    await page.locator('#story-next').click();
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.getElementById('story-mode').classList.contains('is-open'));

    await page.locator('#btn-export').click();
    await page.locator('#btn-html').click();
    const exportedHtml = await page.evaluate(async () => {
      if (!window.__exportedBlob) return '';
      return await window.__exportedBlob.text();
    });
    assert(exportedHtml.includes('<!DOCTYPE html>'));

    // Open exported HTML in a fresh page and enter Present mode -> exact single set of slides
    const page2 = await browser.newPage({ viewport: { width, height } });
    const errors2 = [], consoleErrors2 = [];
    page2.on('pageerror', e => errors2.push(e.message));
    page2.on('console', m => { if (m.type() === 'error') consoleErrors2.push(m.text()); });
    await page2.route(origin + '/exported-report*', r => r.fulfill({
      contentType: 'text/html',
      body: exportedHtml,
    }));
    await page2.route(origin + '/api/**', r => r.fulfill({
      contentType: 'application/json',
      body: '{}',
    }));
    await page2.goto(origin + '/exported-report', { waitUntil: 'networkidle' });
    assert.equal(await page2.locator('#story-stage .story-slide').count(), 0);
    await page2.locator('#btn-present').click();
    await page2.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    assert.equal(await page2.locator('#story-stage .story-slide').count(), originalSlideCount);
    assert.equal(await page2.locator('#story-stage .story-slide.is-active').count(), 1);
    assert.equal(await page2.locator('#story-counter').innerText(), `1 / ${originalSlideCount}`);

    assert.deepEqual(errors, []);
    assert.deepEqual(consoleErrors, []);
    assert.deepEqual(errors2, []);
    assert.deepEqual(consoleErrors2, []);
    console.log(JSON.stringify({ width, originalSlideCount, scrolledY }));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    out = _run_node_playwright(script, str(report_file), str(width), str(height))
    assert out["originalSlideCount"] == 6
    assert out["scrolledY"] > 200


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_selection_mode_reading_and_story_image_sync_and_product_quick_links(tmp_path, width, height):
    product_report_md = (
        "# Research title here\n\n"
        "## Overview\n\n"
        "Intro.\n\n"
        "## Market trends\n\n"
        "Here are the results.\n\n"
        "### Widget\n\n"
        "More text.\n\n"
        "### Example\n\n"
        "Other product.\n"
    )
    sources = [
        {
            "image": f"https://test.invalid/picture{i}.jpg",
            "title": f"Picture {i}",
            "url": f"https://test.invalid/doc{i}",
        }
        for i in range(3)
    ]
    standard_file = tmp_path / "standard.html"
    product_file = tmp_path / "product.html"
    standard_file.write_text(
        generate_visual_report("Report", product_report_md, sources=sources, session_id="rp-img"),
        encoding="utf-8",
    )
    product_file.write_text(
        generate_visual_report(
            "Report", product_report_md, sources=sources, session_id="rp-prod", category="product"
        ),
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

    await page.route('**/*', async route => {
      const url = route.request().url();
      if (url.startsWith('https://test.invalid/picture')) {
        return route.fulfill({
          contentType: 'image/svg+xml',
          headers: { 'Access-Control-Allow-Origin': '*' },
          body: '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="250"><rect width="100%" height="100%" fill="gray"/></svg>',
        });
      }
      if (!url.startsWith(origin + '/')) return route.abort();
      const pathname = new URL(url).pathname;
      if (pathname === '/select-panel') {
        return route.fulfill({
          contentType: 'text/html',
          body: `<!doctype html><html><head>
            <meta charset="utf-8">
            <link rel="stylesheet" href="/static/css/00-tokens.css">
            <link rel="stylesheet" href="/static/css/07-documents.css">
            <link rel="stylesheet" href="/static/css/17-research.css">
          </head><body><div id="chat-container"></div></body></html>`,
        });
      }
      if (pathname === '/api/model-endpoints') {
        return route.fulfill({ contentType: 'application/json', body: '[]' });
      }
      if (pathname === '/api/research/active') {
        return route.fulfill({ contentType: 'application/json', body: '{"tasks":[]}' });
      }
      if (pathname === '/api/research/library') {
        return route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({
            research: [
              { id: 'rp-checked', status: 'done', query: 'Checked report', duration: '3s', source_count: 1 },
              { id: 'rp-unchecked', status: 'done', query: 'Unchecked report', duration: '4s', source_count: 1 },
            ],
          }),
        });
      }
      if (pathname.startsWith('/api/research/result-peek/')) {
        return route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({ result: '## Findings\n\n**Summary** body text.' }),
        });
      }
      if (pathname === '/standard-report') {
        return route.fulfill({ contentType: 'text/html', body: fs.readFileSync(process.argv[1], 'utf8') });
      }
      if (pathname === '/product-report') {
        return route.fulfill({ contentType: 'text/html', body: fs.readFileSync(process.argv[2], 'utf8') });
      }
      if (pathname.startsWith('/api/')) {
        return route.fulfill({ contentType: 'application/json', body: '{}' });
      }
      return route.continue();
    });

    // 1. Reading in selection mode preserves both unchecked and checked cards, count, and Delete button
    await page.goto(origin + '/select-panel', { waitUntil: 'networkidle' });
    await page.evaluate(async () => {
      const md = await import('/static/js/markdown.js');
      const panel = await import('/static/js/research/panel.js');
      panel.init('', md, null);
      panel.openPanel();
    });
    await page.locator('#research-pane [data-research-tab="history"]').click();
    await page.locator('#research-history-select-btn').click();

    const checkedCard = page.locator('#research-past-list .research-job-card[data-job-id="rp-checked"]');
    const uncheckedCard = page.locator('#research-past-list .research-job-card[data-job-id="rp-unchecked"]');
    const countEl = page.locator('#research-history-selected-count');
    const deleteBtn = page.locator('#research-history-bulk-delete');

    await uncheckedCard.waitFor({ state: 'visible' });
    assert.equal(await countEl.textContent(), '0 Selected');
    assert.equal(await deleteBtn.isEnabled(), false);

    // Read unchecked card, click report text, collapse -> remains unchecked
    await uncheckedCard.locator('[data-action="read"]').click();
    await uncheckedCard.locator('.research-job-report-body strong').click();
    assert.equal(await countEl.textContent(), '0 Selected');
    await uncheckedCard.locator('[data-action="read"]').click();
    assert.equal(await countEl.textContent(), '0 Selected');
    assert.equal(await deleteBtn.isEnabled(), false);
    assert.equal(await uncheckedCard.locator('input.research-history-select-cb').isChecked(), false);

    // Check rp-checked, read it, click report text, collapse -> remains checked
    await checkedCard.locator('input.research-history-select-cb').check();
    assert.equal(await countEl.textContent(), '1 Selected');
    assert.equal(await deleteBtn.isEnabled(), true);
    await checkedCard.locator('[data-action="read"]').click();
    await checkedCard.locator('.research-job-report-body strong').click();
    assert.equal(await countEl.textContent(), '1 Selected');
    await checkedCard.locator('[data-action="read"]').click();
    assert.equal(await countEl.textContent(), '1 Selected');
    assert.equal(await deleteBtn.isEnabled(), true);
    assert.equal(await checkedCard.locator('input.research-history-select-cb').isChecked(), true);
    assert.equal(await uncheckedCard.locator('input.research-history-select-cb').isChecked(), false);

    // 2. Story omits Swap/Hide buttons, clears stage on exit, and reflects swapped/hidden/fading article images
    await page.goto(origin + '/standard-report?present=1', { waitUntil: 'networkidle' });
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    await page.keyboard.press('ArrowRight');
    await page.keyboard.press('ArrowRight');
    const storyImage = page.locator('#story-stage .section-image');
    await storyImage.waitFor({ state: 'visible' });
    const initialStoryImgUrl = await storyImage.getAttribute('data-img-url');
    assert.equal(await page.locator('#story-stage .img-hide-btn').count(), 0);
    assert.equal(await page.locator('#story-stage .img-reroll-btn').count(), 0);

    // Exit clears #story-stage
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.getElementById('story-mode').classList.contains('is-open'));
    assert.equal(await page.locator('#story-stage .story-slide').count(), 0);

    // Swap image in article -> reopen Story shows swapped image without Swap/Hide buttons
    const articleImage = page.locator('main.content .section-image');
    await articleImage.hover();
    await articleImage.locator('.img-reroll-btn').click();
    await page.waitForFunction(
      (prev) => {
        const el = document.querySelector('main.content .section-image');
        return Boolean(el && el.getAttribute('data-img-url') !== prev);
      },
      initialStoryImgUrl
    );
    const swappedUrl = await articleImage.getAttribute('data-img-url');
    assert.notEqual(swappedUrl, initialStoryImgUrl);

    await page.locator('#btn-present').click();
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    await page.keyboard.press('ArrowRight');
    await page.keyboard.press('ArrowRight');
    assert.equal(await page.locator('#story-stage .section-image').getAttribute('data-img-url'), swappedUrl);
    assert.equal(await page.locator('#story-stage .img-hide-btn').count(), 0);
    assert.equal(await page.locator('#story-stage .img-reroll-btn').count(), 0);

    // Exit, click Hide in article and IMMEDIATELY open Story while .fading is still active (<280ms)
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.getElementById('story-mode').classList.contains('is-open'));
    await articleImage.hover();
    await page.evaluate(() => {
      document.querySelector('main.content .section-image .img-hide-btn').click();
      document.getElementById('btn-present').click();
    });
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    assert.equal(await page.locator('#story-stage .section-image').count(), 0);

    // Exit, ensure article image finishes detaching, reopen Story -> still absent
    await page.keyboard.press('Escape');
    await articleImage.waitFor({ state: 'detached' });
    await page.locator('#btn-present').click();
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    assert.equal(await page.locator('#story-stage .section-image').count(), 0);

    // 3. Product report without introduction has no Overview slide and no quick links in Story
    await page.goto(origin + '/product-report?present=1', { waitUntil: 'networkidle' });
    await page.locator('#story-mode.is-open').waitFor({ state: 'visible' });
    assert.equal(await page.locator('#story-stage .quick-links-bar').count(), 0);
    assert.equal(await page.locator('#story-stage .quick-link').count(), 0);
    const kickers = await page.locator('#story-stage .story-slide-kicker').allInnerTexts();
    assert(!kickers.some(k => k.trim().toLowerCase() === 'overview'), JSON.stringify(kickers));
    // Cover + 2 sections + Sources = 4 slides (no empty Overview slide)
    assert.equal(await page.locator('#story-stage .story-slide').count(), 4);

    assert.deepEqual(errors, []);
    assert.deepEqual(consoleErrors, []);
    console.log(JSON.stringify({ width, initialStoryImgUrl, swappedUrl, productSlides: 4 }));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    out = _run_node_playwright(script, str(standard_file), str(product_file), str(width), str(height))
    assert out["swappedUrl"] != out["initialStoryImgUrl"]
    assert out["productSlides"] == 4
