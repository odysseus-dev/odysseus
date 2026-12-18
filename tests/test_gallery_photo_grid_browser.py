"""Browser regressions for Gallery Photos grid through the real gallery.js entrypoint.

Exercises fresh empty libraries vs filtered no-match empty states, loading
skeletons, populated photo/video cards, pagination Load more, selection mode,
and detail/Edit handoff in headless Chromium against the session static server.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers.stylesheets import stylesheet_link_tags

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is required")


def test_gallery_photo_grid_empty_states_and_library_flows_in_browser():
    script = r"""
      import { chromium } from 'playwright';

      const origin = process.env.ODYSSEUS_TEST_STATIC_ORIGIN;
      const GALLERY_URL = '/static/js/gallery.js?v=20260910promptcopy1';
      const PIXEL = 'data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 width=%2260%22 height=%2260%22%3E%3Crect width=%2260%22 height=%2260%22 fill=%22%23666%22/%3E%3C/svg%3E';
      const STYLES = __ODY_STYLESHEETS__;

      const launchOpts = {
        headless: true,
        args: ['--disable-dev-shm-usage', '--no-sandbox'],
      };
      if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH) {
        launchOpts.executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
      }

      const browser = await chromium.launch(launchOpts);
      const consoleErrors = [];
      const pageErrors = [];

      function makeItems(count) {
        return Array.from({ length: count }, (_, i) => ({
          id: `p${i}`,
          url: i === 1 ? `${origin}/synthetic-clip.mp4` : PIXEL,
          filename: i === 1 ? '20260101_clip.mp4' : `20260101_photo_${i}.png`,
          prompt: i === 0 ? '<img src=x onerror=alert(1)> Alpha' : `Photo ${i}`,
          model: i % 2 === 0 ? 'imported' : 'flux',
          created_at: '2026-08-31T00:00:00Z',
          favorite: i === 0,
        }));
      }

      async function openGalleryPage({ items, delayMs = 0, failInitial500 = false, failSearchTerm = null, badItemsTerm = null, holdFirst = false, holdTerm = null }) {
        const context = await browser.newContext({ viewport: { width: 1280, height: 860 } });
        const page = await context.newPage();
        page.on('console', msg => { if (msg.type() === 'error') consoleErrors.push(msg.text()); });
        page.on('pageerror', err => pageErrors.push(String(err)));
        await page.route('**/synthetic-clip.mp4', route => route.fulfill({
          status: 200,
          contentType: 'video/mp4',
          body: Buffer.alloc(0),
        }));

        await page.goto(`${origin}/static/js/documentStats.js`);
        await page.setContent(
          STYLES
          + '<div id="toast"></div><div id="chat-container"></div><div id="sidebar"></div>'
          + '<button id="tool-gallery-btn"></button><button id="rail-gallery"></button>'
        );

        await page.evaluate(({ items: seed, delayMs: waitMs, failInitial500: failCold, failSearchTerm: failTerm, badItemsTerm: badTerm, holdFirst: hold, holdTerm: holdSearch }) => {
          // Mutable per-page controls: failAll toggles a cold outage; releaseFirst frees the held first request.
          const ctl = window.__lib = { failAll: failCold, releaseFirst: null, releaseHeld: null, calls: 0, urls: [] };
          const failBody = () => new Response(JSON.stringify({ detail: 'Failed to fetch gallery library' }), {
            status: 500,
            headers: { 'Content-Type': 'application/json' },
          });
          const okJson = (v) => new Response(JSON.stringify(v), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
          window.fetch = async (input) => {
            const url = String(input);
            if (url.includes('/api/gallery/library')) {
              if (waitMs) await new Promise(r => setTimeout(r, waitMs));
              const q = new URL(url, window.location.origin).searchParams;
              const search = (q.get('search') || '').toLowerCase();
              ctl.calls += 1;
              ctl.urls.push(url);
              if (hold && ctl.calls === 1) {
                // Held first request: fails with HTTP 500 only once released.
                await new Promise(r => { ctl.releaseFirst = r; });
                return failBody();
              }
              if (holdSearch && search === holdSearch) {
                // Held successful request: served normally only once released.
                await new Promise(r => { ctl.releaseHeld = r; });
              }
              if (ctl.failAll || (failTerm && search === failTerm)) return failBody();
              if (badTerm && search === badTerm) return okJson({ items: 'not-an-array', total: 99 });
              const offset = Number(q.get('offset') || 0);
              const limit = Number(q.get('limit') || 24);
              let list = seed.slice();
              const tag = (q.get('tag') || '').toLowerCase();
              const model = q.get('model') || '';
              const favorites = q.get('favorites') === 'true';
              if (search) list = list.filter(it => (it.prompt || '').toLowerCase().includes(search));
              if (tag) list = list.filter(() => false);
              if (model) list = list.filter(it => it.model === model);
              if (favorites) list = list.filter(it => it.favorite);
              return okJson({
                items: list.slice(offset, offset + limit),
                total: list.length,
                total_tagged: 0,
                tags: [],
                models: ['flux', 'imported', 'nomatch-model'],
              });
            }
            if (url.includes('/api/gallery/albums')) return okJson({ albums: [] });
            if (url.includes('/api/editor/image-models')) return okJson({ models: [] });
            return okJson({});
          };
        }, { items, delayMs, failInitial500, failSearchTerm, badItemsTerm, holdFirst, holdTerm });

        await page.evaluate(async (url) => {
          const mod = await import(url);
          mod.openGallery();
        }, GALLERY_URL);
        await page.waitForSelector('#gallery-modal');
        return { context, page };
      }

      try {
        // 1. Fresh empty library (no filters active).
        let freshEmpty;
        {
          const { context, page } = await openGalleryPage({ items: [] });
          await page.waitForSelector('#gallery-grid .gallery-empty');
          freshEmpty = await page.evaluate(() => ({
            text: document.querySelector('#gallery-grid .gallery-empty')?.textContent?.trim() || '',
            filteredClass: document.querySelector('#gallery-grid .gallery-empty')?.classList.contains('gallery-empty-filtered') || false,
            uploadTile: Boolean(document.getElementById('gallery-upload-tile')),
            loadMoreHidden: document.getElementById('gallery-load-more')?.style.display === 'none',
          }));
          await context.close();
        }

        // 2. Filtered no-match empty states: search, tag pill, model select, and favorites.
        const filteredEmpty = {};
        {
          const { context, page } = await openGalleryPage({
            items: makeItems(3).map(it => ({ ...it, favorite: false })),
          });
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');

          const captureEmpty = () => page.evaluate(() => ({
            text: document.querySelector('#gallery-grid .gallery-empty')?.textContent?.trim() || '',
            filteredClass: document.querySelector('#gallery-grid .gallery-empty')?.classList.contains('gallery-empty-filtered') || false,
            uploadTile: Boolean(document.getElementById('gallery-upload-tile')),
            loadMoreHidden: document.getElementById('gallery-load-more')?.style.display === 'none',
          }));

          // Search filter
          await page.fill('#gallery-search', 'does-not-exist');
          await page.waitForSelector('#gallery-grid .gallery-empty');
          filteredEmpty.search = await captureEmpty();
          await page.click('.gallery-clear-all-filters');
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');

          // Tag pill filter
          await page.fill('#gallery-search', 'missing-tag');
          await page.press('#gallery-search', 'Enter');
          await page.waitForSelector('#gallery-grid .gallery-empty');
          filteredEmpty.tag = await captureEmpty();
          await page.click('.gallery-clear-all-filters');
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');

          // Model filter
          await page.selectOption('#gallery-model-filter', 'nomatch-model');
          await page.waitForSelector('#gallery-grid .gallery-empty');
          filteredEmpty.model = await captureEmpty();
          await page.click('.gallery-clear-all-filters');
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');

          // Favorites filter
          await page.click('.gallery-chip-fav');
          await page.waitForSelector('#gallery-grid .gallery-empty');
          filteredEmpty.favorites = await captureEmpty();

          await context.close();
        }

        // 3. Loading skeletons, populated photo/video cards, escaping, pagination, selection, detail.
        let populated;
        {
          const { context, page } = await openGalleryPage({ items: makeItems(50), delayMs: 250 });
          await page.waitForSelector('#gallery-grid .gallery-card-skeleton', { state: 'attached' });
          const skeletonCount = await page.locator('#gallery-grid .gallery-card-skeleton').count();
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');
          const firstPageCount = await page.locator('#gallery-grid .gallery-card[data-id]').count();
          const loadMoreBefore = await page.evaluate(() => document.getElementById('gallery-load-more')?.style.display);
          const videoCardCount = await page.locator('#gallery-grid .gallery-card[data-id="p1"] video').count();
          const xssImgCount = await page.locator('#gallery-grid .gallery-card-prompt img').count();

          await page.evaluate(() => document.getElementById('gallery-load-more').click());
          await page.waitForFunction(() => document.querySelectorAll('#gallery-grid .gallery-card[data-id]').length === 50);
          const secondPageCount = await page.locator('#gallery-grid .gallery-card[data-id]').count();
          const loadMoreAfter = await page.evaluate(() => document.getElementById('gallery-load-more')?.style.display);

          // Selection mode toggle + Escape cancel
          await page.evaluate(() => document.getElementById('gallery-select-btn').click());
          await page.click('.gallery-card[data-id="p0"]');
          const selectedCount = await page.locator('.gallery-select-dot.selected').count();
          const detailDuringSelect = await page.evaluate(() => document.getElementById('gallery-detail')?.style.display === 'flex');
          await page.keyboard.press('Escape');
          const bulkHiddenAfterEsc = await page.locator('#gallery-bulk-bar.hidden').count();

          // Normal click opens detail with Edit handoff button
          await page.click('.gallery-card[data-id="p0"]');
          const detailAfterClick = await page.evaluate(() => document.getElementById('gallery-detail')?.style.display === 'flex');
          const editBtnPresent = await page.locator('#gallery-edit-direct-btn').count();

          populated = {
            skeletonCount,
            firstPageCount,
            loadMoreBefore,
            videoCardCount,
            xssImgCount,
            secondPageCount,
            loadMoreAfter,
            selectedCount,
            detailDuringSelect,
            bulkHiddenAfterEsc,
            detailAfterClick,
            editBtnPresent,
          };
          await context.close();
        }

        // fetch is mocked in-page, so library requests are observed via the mock's own log.
        const libraryCallSince = async (page, from, needle = '') => {
          await page.waitForFunction(({ from, needle }) => window.__lib.urls.slice(from).some(u => u.includes(needle)), { from, needle });
          const urls = await page.evaluate(() => window.__lib.urls.slice());
          return new URL(urls.slice(from).find(u => u.includes(needle)), 'http://x');
        };
        const libraryCallCount = (page) => page.evaluate(() => window.__lib.urls.length);
        const isFetchError = (msg) => msg.type() === 'error' && msg.text().startsWith('Gallery fetch error:');
        const gridSnapshot = (page) => page.evaluate(() => ({
          cards: document.querySelectorAll('#gallery-grid .gallery-card[data-id]').length,
          stats: document.getElementById('gallery-stats')?.textContent?.trim() || '',
          loadMore: document.getElementById('gallery-load-more')?.style.display || '',
          skeletons: document.querySelectorAll('#gallery-grid .gallery-card-skeleton').length,
          emptyEls: document.querySelectorAll('#gallery-grid .gallery-empty').length,
          errorEls: document.querySelectorAll('#gallery-grid .gallery-load-error').length,
          knownEmpty: localStorage.getItem('gallery-known-empty'),
        }));

        // 4. HTTP 500 under an active filter preserves prior cards and stats.
        let filteredError;
        {
          const { context, page } = await openGalleryPage({
            items: makeItems(3),
            failSearchTerm: 'server-500',
          });
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');
          const before = await gridSnapshot(page);
          const seen = await libraryCallCount(page);
          const handled = page.waitForEvent('console', { predicate: isFetchError });
          await page.fill('#gallery-search', 'server-500');
          await libraryCallSince(page, seen, 'search=server-500');
          await handled;
          const after = await gridSnapshot(page);
          filteredError = { before, after };

          // Subsequent HTTP 200 zero-result under active filter still renders the no-match message.
          await page.fill('#gallery-search', 'does-not-exist');
          await page.waitForSelector('#gallery-grid .gallery-empty');
          filteredError.subsequent200Text = await page.evaluate(
            () => document.querySelector('#gallery-grid .gallery-empty')?.textContent?.trim() || ''
          );
          await context.close();
        }

        // 4b. HTTP 200 with a non-array items payload keeps the known-good render.
        let badItems;
        {
          const { context, page } = await openGalleryPage({
            items: makeItems(3),
            badItemsTerm: 'bad-items',
          });
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');
          const before = await gridSnapshot(page);
          const seen = await libraryCallCount(page);
          const handled = page.waitForEvent('console', { predicate: isFetchError });
          await page.fill('#gallery-search', 'bad-items');
          await libraryCallSince(page, seen, 'search=bad-items');
          await handled;
          badItems = { before, after: await gridSnapshot(page) };
          await context.close();
        }

        // 5. Cold-load HTTP 500 (no prior cards): skeletons become a distinct error state
        // with Retry, no empty copy, no known-empty flag; Retry recovers via page one.
        let initialLoadError;
        {
          const { context, page } = await openGalleryPage({ items: makeItems(3), failInitial500: true });
          await page.waitForSelector('#gallery-grid .gallery-load-error');
          const errorState = await gridSnapshot(page);
          const errorText = await page.locator('#gallery-grid .gallery-load-error').innerText();
          const retryCount = await page.locator('#gallery-grid .gallery-retry-btn').count();
          await page.evaluate(() => { window.__lib.failAll = false; });
          const seen = await libraryCallCount(page);
          await page.click('#gallery-grid .gallery-retry-btn');
          const retryUrl = await libraryCallSince(page, seen);
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p0"]');
          initialLoadError = {
            errorState,
            errorText,
            retryCount,
            retryOffset: retryUrl.searchParams.get('offset'),
            recovered: await gridSnapshot(page),
          };
          await context.close();
        }

        // 6. Retry uses the current filters: with a search active, the retry requests page one of it.
        let retryFilters;
        {
          const { context, page } = await openGalleryPage({ items: makeItems(3), failInitial500: true });
          await page.waitForSelector('#gallery-grid .gallery-load-error');
          const filteredFail = page.waitForEvent('console', { predicate: isFetchError });
          await page.fill('#gallery-search', 'Photo 1');
          await filteredFail;
          await page.waitForSelector('#gallery-grid .gallery-load-error');
          await page.evaluate(() => { window.__lib.failAll = false; });
          const seen = await libraryCallCount(page);
          await page.click('#gallery-grid .gallery-retry-btn');
          const params = (await libraryCallSince(page, seen)).searchParams;
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p1"]');
          retryFilters = {
            search: params.get('search'),
            offset: params.get('offset'),
            snapshot: await gridSnapshot(page),
          };
          await context.close();
        }

        // 7. A stale failure must not replace a newer successful render. The first (cold)
        // request is held; a newer search succeeds and renders; then the first fails.
        let staleFailure;
        {
          const { context, page } = await openGalleryPage({ items: makeItems(3), holdFirst: true });
          await page.waitForSelector('#gallery-grid .gallery-card-skeleton', { state: 'attached' });
          await page.fill('#gallery-search', 'Photo 1');
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p1"]');
          const newer = await gridSnapshot(page);
          const handled = page.waitForEvent('console', { predicate: isFetchError });
          await page.evaluate(() => window.__lib.releaseFirst());
          await handled;
          staleFailure = { newer, after: await gridSnapshot(page) };
          await context.close();
        }

        // 7b. Same race, but the newer request is still in flight when the stale one fails:
        // its skeletons must stay and no error state may appear before it settles.
        let staleWhileNewerPending;
        {
          const { context, page } = await openGalleryPage({ items: makeItems(3), holdFirst: true, holdTerm: 'photo 1' });
          await page.waitForSelector('#gallery-grid .gallery-card-skeleton', { state: 'attached' });
          const seen = await libraryCallCount(page);
          await page.fill('#gallery-search', 'Photo 1');
          await libraryCallSince(page, seen, 'search=Photo+1');
          const handled = page.waitForEvent('console', { predicate: isFetchError });
          await page.evaluate(() => window.__lib.releaseFirst());
          await handled;
          const whilePending = await gridSnapshot(page);
          await page.evaluate(() => window.__lib.releaseHeld());
          await page.waitForSelector('#gallery-grid .gallery-card[data-id="p1"]');
          staleWhileNewerPending = { whilePending, settled: await gridSnapshot(page) };
          await context.close();
        }

        console.log(JSON.stringify({
          freshEmpty,
          filteredEmpty,
          populated,
          filteredError,
          badItems,
          initialLoadError,
          retryFilters,
          staleFailure,
          staleWhileNewerPending,
          consoleErrors,
          pageErrors,
        }));
      } finally {
        await browser.close();
      }
    """
    script = script.replace("__ODY_STYLESHEETS__", json.dumps(stylesheet_link_tags()))
    env = dict(os.environ)
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["pageErrors"] == []
    # Intentional failure cases log 'Gallery fetch error:' via the existing catch path;
    # no other console errors may occur.
    unexpected_console = [e for e in data["consoleErrors"] if not e.startswith("Gallery fetch error:")]
    assert unexpected_console == [], data["consoleErrors"]
    assert len(data["consoleErrors"]) == 7, data["consoleErrors"]

    assert data["freshEmpty"] == {
        "text": "No photos yet. Click Upload or drag-and-drop to get started!",
        "filteredClass": False,
        "uploadTile": True,
        "loadMoreHidden": True,
    }
    for mode in ("search", "tag", "model", "favorites"):
        assert data["filteredEmpty"][mode] == {
            "text": "No photos match the current filters.",
            "filteredClass": True,
            "uploadTile": True,
            "loadMoreHidden": True,
        }, mode

    pop = data["populated"]
    assert 8 <= pop["skeletonCount"] <= 20
    assert 24 <= pop["firstPageCount"] < 50
    assert pop["loadMoreBefore"] == "block"
    assert pop["videoCardCount"] == 1
    assert pop["xssImgCount"] == 0
    assert pop["secondPageCount"] == 50
    assert pop["loadMoreAfter"] == "none"
    assert pop["selectedCount"] == 1
    assert pop["detailDuringSelect"] is False
    assert pop["bulkHiddenAfterEsc"] == 1
    assert pop["detailAfterClick"] is True
    assert pop["editBtnPresent"] == 1

    err = data["filteredError"]
    assert err["before"]["cards"] == 3
    assert err["after"] == err["before"]
    assert err["after"]["emptyEls"] == 0 and err["after"]["errorEls"] == 0
    assert err["subsequent200Text"] == "No photos match the current filters."

    bad = data["badItems"]
    assert bad["before"]["cards"] == 3
    assert bad["after"] == bad["before"]

    cold = data["initialLoadError"]
    state = cold["errorState"]
    assert state["skeletons"] == 0
    assert state["errorEls"] == 1
    assert state["emptyEls"] == 0
    assert state["knownEmpty"] is None
    assert state["loadMore"] == "none"
    assert "No photos" not in cold["errorText"]
    assert cold["retryCount"] == 1
    assert cold["retryOffset"] == "0"
    assert cold["recovered"]["cards"] == 3
    assert cold["recovered"]["errorEls"] == 0
    assert cold["recovered"]["knownEmpty"] is None

    retry = data["retryFilters"]
    assert retry["search"] == "Photo 1"
    assert retry["offset"] == "0"
    assert retry["snapshot"]["cards"] == 1
    assert retry["snapshot"]["errorEls"] == 0

    stale = data["staleFailure"]
    assert stale["newer"]["cards"] == 1
    assert stale["after"] == stale["newer"]
    assert stale["after"]["errorEls"] == 0

    pending = data["staleWhileNewerPending"]
    assert pending["whilePending"]["skeletons"] > 0
    assert pending["whilePending"]["errorEls"] == 0
    assert pending["settled"]["cards"] == 1
    assert pending["settled"]["errorEls"] == 0
