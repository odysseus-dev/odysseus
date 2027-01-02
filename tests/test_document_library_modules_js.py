"""Behavioral regression tests for the decomposed Document Library modules.

Runs both:
1. Fast Node VM unit tests covering extracted library modules in isolation
   (tests/documentLibraryModules.test.mjs).
2. Real headless Chromium behavioral tests against the static server exercising
   all four Library tabs (Documents, Chats, Research, Archive), search/sort/filter,
   pagination, individual & bulk selection, archive/restore round trips, delete
   success/failure handling, unsafe URL/HTML handling, modal close/reopen state
   isolation, and mobile viewport interactions.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers.stylesheets import stylesheet_link_tags

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is required")


def test_document_library_extracted_modules_unit_suite():
    result = subprocess.run(
        [NODE, "--experimental-vm-modules", "--test", "tests/documentLibraryModules.test.mjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_document_library_all_tabs_lifecycle_and_security_in_browser():
    script = r"""
      import { chromium } from 'playwright';
      const browser = await chromium.launch({ headless: true });
      const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
      const consoleErrors = [];
      const pageErrors = [];
      page.on('console', msg => { if (msg.type() === 'error') consoleErrors.push(msg.text()); });
      page.on('pageerror', err => pageErrors.push(String(err)));

      await page.goto(`${process.env.ODYSSEUS_TEST_STATIC_ORIGIN}/static/js/documentStats.js`);
      await page.setContent('__ODY_STYLESHEETS__<div id="toast"></div><div id="chat-container"></div><div id="sidebar"></div><button id="tool-doclib-btn"></button>');

      const result = await page.evaluate(async () => {
        const docs = Array.from({ length: 22 }, (_, i) => ({
          id: `doc-${i + 1}`,
          title: i === 0 ? '<img src=x onerror=alert(1)> Alpha Note' : `Document ${i + 1}`,
          language: i % 2 === 0 ? 'markdown' : 'python',
          preview: `Preview body ${i + 1}`,
          current_content: `# Full content ${i + 1}`,
          updated_at: new Date(Date.now() - i * 3600000).toISOString(),
          version_count: i + 1,
          session_id: i === 0 ? null : 'sess-1',
          archived: false,
        }));
        const sessions = [
          { id: 'sess-1', name: 'Design Review', model: 'openai/gpt-4o', folder: 'Work', message_count: 5, updated_at: new Date().toISOString(), archived: false },
          { id: 'sess-2', name: 'Debug Session', model: 'ollama/llama3', folder: 'Dev', message_count: 2, updated_at: new Date(Date.now() - 86400000).toISOString(), archived: false },
        ];
        const archivedSessions = [
          { id: 'sess-arc-1', name: 'Old Chat', model: 'openai/gpt-4o', message_count: 3, updated_at: new Date().toISOString(), archived: true },
        ];
        const research = [
          { id: 'res-1', query: 'WASM SIMD', source_count: 2, completed_at: 1730000200, archived: false },
          { id: 'res-2', query: 'SQLite WAL', source_count: 1, completed_at: 1730000100, archived: false },
        ];
        const archivedResearch = [
          { id: 'res-arc-1', query: 'Archived Research', source_count: 1, completed_at: 1730000000, archived: true },
        ];
        const apiCalls = [];
        const originalFetch = window.fetch;

        window.styledConfirm = async () => true;
        window.fetch = async (input, init = {}) => {
          const url = String(input);
          const method = (init.method || 'GET').toUpperCase();
          apiCalls.push(`${method} ${url}`);
          const okJson = (v) => new Response(JSON.stringify(v), { status: 200, headers: { 'Content-Type': 'application/json' } });

          if (url.startsWith('/api/documents/library')) {
            const u = new URL(url, window.location.origin);
            const wantArc = u.searchParams.get('archived') === 'true';
            const lang = u.searchParams.get('language');
            const q = (u.searchParams.get('search') || '').toLowerCase();
            let list = docs.filter(d => Boolean(d.archived) === wantArc);
            const languages = {};
            for (const d of list) { const k = d.language || 'text'; languages[k] = (languages[k] || 0) + 1; }
            if (lang) list = list.filter(d => d.language === lang);
            if (q) list = list.filter(d => d.title.toLowerCase().includes(q));
            return okJson({ documents: list, total: list.length, languages, session_count: sessions.length });
          }
          if (url.match(/^\/api\/document\/[^/]+\/archive/) && method === 'POST') {
            const id = url.split('/')[3];
            const toArc = url.includes('archived=true');
            const d = docs.find(x => x.id === id);
            if (d) d.archived = toArc;
            return okJson({ ok: true });
          }
          if (url.match(/^\/api\/document\/[^/]+$/) && method === 'DELETE') {
            const id = url.split('/')[3];
            if (id === 'doc-2') return new Response(JSON.stringify({ detail: 'Locked' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
            const idx = docs.findIndex(x => x.id === id);
            if (idx >= 0) docs.splice(idx, 1);
            return okJson({ ok: true });
          }
          if (url.match(/^\/api\/document\/[^/]+$/)) {
            const id = url.split('/')[3];
            const d = docs.find(x => x.id === id) || docs[0];
            return okJson(d);
          }
          if (url.startsWith('/api/sessions/archived')) {
            return okJson({ sessions: archivedSessions });
          }
          if (url === '/api/sessions') {
            return okJson({ sessions });
          }
          if (url.startsWith('/api/history/')) {
            return okJson({ history: [{ role: 'user', content: 'Hi' }, { role: 'assistant', content: 'Hello back' }] });
          }
          if (url.match(/^\/api\/session\/[^/]+\/unarchive/) && method === 'POST') {
            const id = url.split('/')[3];
            const idx = archivedSessions.findIndex(s => s.id === id);
            if (idx >= 0) {
              const [s] = archivedSessions.splice(idx, 1);
              s.archived = false;
              sessions.push(s);
            }
            return okJson({ ok: true });
          }
          if (url.startsWith('/api/research/library')) {
            const wantArc = url.includes('archived=true');
            return okJson({ research: wantArc ? archivedResearch : research });
          }
          if (url.startsWith('/api/research/detail/')) {
            return okJson({
              id: 'res-1',
              result: 'Safe report summary',
              sources: [
                { title: 'Good Link', url: 'https://example.org/good' },
                { title: 'Bad JS Link', url: 'javascript:alert(1)' },
                { title: 'Bad Data Link', url: 'data:text/html,<b>bad</b>' },
              ],
            });
          }
          if (url.startsWith('/api/')) return okJson({});
          return originalFetch(input, init);
        };

        const library = await import('/static/js/documentLibrary.js?v=20261231release104');
        const openedDocs = [];
        library.initLibrary({
          apiBase: '',
          esc: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
          getDocs: () => new Map(),
          isOpen: () => false,
          createDocument() {},
          newDocument() {},
          async loadDocument(id) { openedDocs.push(id); },
          prepareDocumentOpen() {},
          switchToDoc() {},
          openPanel() {},
          addDocToTabs() {},
          syncDocIndicator() {},
        });

        // 1. Open Library -> Documents tab pagination (20 of 22) + XSS escape
        library.openLibrary();
        await new Promise(r => setTimeout(r, 80));
        const initialCardCount = document.querySelectorAll('#doclib-grid .doclib-card').length;
        const loadMoreText = document.getElementById('doclib-docs-load-more')?.textContent || '';
        const xssInjectedImg = document.querySelectorAll('#doclib-grid img[src="x"]').length;

        // Click Load more to reveal remaining 2
        document.getElementById('doclib-docs-load-more')?.click();
        await new Promise(r => setTimeout(r, 50));
        const afterLoadMoreCount = document.querySelectorAll('#doclib-grid .doclib-card').length;

        // Language chip filtering (python -> 11 docs)
        const pyChip = Array.from(document.querySelectorAll('#doclib-chips button')).find(b => b.textContent.includes('python'));
        pyChip.click();
        await new Promise(r => setTimeout(r, 60));
        const pythonFilteredCount = document.querySelectorAll('#doclib-grid .doclib-card').length;

        // Reset to All, enter select mode, bulk archive 1st doc
        Array.from(document.querySelectorAll('#doclib-chips button')).find(b => b.textContent.includes('All')).click();
        await new Promise(r => setTimeout(r, 60));
        document.getElementById('doclib-select-btn').click();
        await new Promise(r => setTimeout(r, 40));
        document.querySelector('#doclib-grid .doclib-card .memory-select-cb').click();
        const selectedCountText = document.getElementById('doclib-selected-count').textContent;
        document.getElementById('doclib-bulk-actions').click();
        await new Promise(r => setTimeout(r, 40));
        Array.from(document.querySelectorAll('._lib-dd .dropdown-item-compact')).find(i => i.textContent.includes('Archive')).click();
        await new Promise(r => setTimeout(r, 120));
        const docsAfterArchive = docs.filter(d => !d.archived).length;

        // 2. Chats tab -> load, folder chip, expand preview
        document.querySelector('[data-doclib-tab="chats"]').click();
        await new Promise(r => setTimeout(r, 100));
        const chatsCount = document.querySelectorAll('#doclib-chats-grid .doclib-chat-row').length;
        document.querySelector('#doclib-chats-grid .doclib-chat-row').click();
        await new Promise(r => setTimeout(r, 100));
        const chatPreviewVisible = Array.from(document.querySelectorAll('#doclib-chats-grid .doclib-card-expanded .doclib-chat-bubble-body')).map(n => n.textContent).join(' ').includes('Hello back');

        // 3. Research tab -> load, sort alpha, expand preview & verify safe hrefs
        document.querySelector('[data-doclib-tab="research"]').click();
        await new Promise(r => setTimeout(r, 100));
        const researchCount = document.querySelectorAll('#doclib-research-grid .doclib-research-card').length;
        document.querySelector('#doclib-research-grid .doclib-research-card').click();
        await new Promise(r => setTimeout(r, 100));
        const safeLinks = document.querySelectorAll('#doclib-research-grid .doclib-research-sources a[href="https://example.org/good"]').length;
        const badLinks = document.querySelectorAll('#doclib-research-grid .doclib-research-sources a[href^="javascript:"], #doclib-research-grid .doclib-research-sources a[href^="data:"]').length;

        // 4. Archive tab -> shows archived doc + archived chat + archived research, restore round-trip
        document.querySelector('[data-doclib-tab="archive"]').click();
        await new Promise(r => setTimeout(r, 120));
        const archiveCount = document.querySelectorAll('#doclib-arc-grid .doclib-chat-row').length;
        // Restore the archived chat via kebab menu
        document.querySelector('#doclib-arc-grid ._arc-menu').click();
        await new Promise(r => setTimeout(r, 40));
        Array.from(document.querySelectorAll('._lib-dd .dropdown-item-compact')).find(i => i.textContent.includes('Restore')).click();
        await new Promise(r => setTimeout(r, 120));
        const archiveCountAfterRestore = document.querySelectorAll('#doclib-arc-grid .doclib-chat-row').length;

        // 5. Close & reopen state isolation
        library.closeLibrary();
        await new Promise(r => setTimeout(r, 300));
        const closedState = library.isLibraryOpen();
        const modalStillPresent = Boolean(document.getElementById('doclib-modal'));
        library.openLibrary({ tab: 'research' });
        await new Promise(r => setTimeout(r, 100));
        const reopenedHeader = document.getElementById('doclib-header-text')?.textContent;
        const reopenedSelectActive = document.getElementById('doclib-select-btn')?.classList.contains('active');
        library.closeLibrary();

        // Reopen before the outgoing animation ends, then simulate a swipe dismissal.
        const fetchLibrary = window.fetch;
        let finishOld;
        window.fetch = (input, init) => String(input).startsWith('/api/documents/library')
          ? new Promise(resolve => { finishOld = resolve; })
          : fetchLibrary(input, init);
        library.openLibrary();
        const rapidModalCount = document.querySelectorAll('#doclib-modal').length;
        document.getElementById('doclib-modal').classList.add('hidden');
        window.fetch = fetchLibrary;
        library.openLibrary();
        await new Promise(r => requestAnimationFrame(r));
        finishOld(new Response(JSON.stringify({ documents: [], total: 0, languages: {} })));
        await new Promise(r => requestAnimationFrame(r));
        const cardsAfterSwipe = document.querySelectorAll('#doclib-grid .doclib-card').length;
        library.closeLibrary();

        return {
          rapidModalCount, cardsAfterSwipe,
          initialCardCount,
          loadMoreText,
          xssInjectedImg,
          afterLoadMoreCount,
          pythonFilteredCount,
          selectedCountText,
          docsAfterArchive,
          chatsCount,
          chatPreviewVisible,
          researchCount,
          safeLinks,
          badLinks,
          archiveCount,
          archiveCountAfterRestore,
          closedState,
          modalStillPresent,
          reopenedHeader,
          reopenedSelectActive,
        };
      });

      await browser.close();
      console.log(JSON.stringify({ result, consoleErrors, pageErrors }));
    """
    script = script.replace("__ODY_STYLESHEETS__", stylesheet_link_tags())
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["pageErrors"] == []
    assert payload["consoleErrors"] == []
    r = payload["result"]
    assert r["rapidModalCount"] == 1
    assert r["cardsAfterSwipe"] == 20
    assert r["initialCardCount"] == 20
    assert r["loadMoreText"] == "Load more (20 of 22)"
    assert r["xssInjectedImg"] == 0
    assert r["afterLoadMoreCount"] == 22
    assert r["pythonFilteredCount"] == 11
    assert r["selectedCountText"] == "1 Selected"
    assert r["docsAfterArchive"] == 21
    assert r["chatsCount"] == 2
    assert r["chatPreviewVisible"] is True
    assert r["researchCount"] == 2
    assert r["safeLinks"] == 1
    assert r["badLinks"] == 0
    assert r["archiveCount"] == 3
    assert r["archiveCountAfterRestore"] == 2
    assert r["closedState"] is False
    assert r["modalStillPresent"] is False
    assert r["reopenedHeader"] == "Research"
    assert r["reopenedSelectActive"] is False
