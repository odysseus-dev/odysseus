// tests/documentLibraryModules.test.mjs
/**
 * Behavior-first regression tests for the extracted Document Library modules
 * under frontend/src/features/documents/ui/library/.
 *
 * Run with:
 *   node --experimental-vm-modules --test tests/documentLibraryModules.test.mjs
 */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { SourceTextModule, SyntheticModule, createContext } from 'node:vm';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');
const LIB_DIR = path.join(ROOT, 'frontend/src/features/documents/ui/library');

function escHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function makeFakeElement(tag = 'div') {
  const attrs = new Map();
  const classes = new Set();
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    id: '',
    dataset: {},
    style: { cssText: '' },
    children: [],
    parentNode: null,
    parentElement: null,
    hidden: false,
    disabled: false,
    checked: false,
    value: '',
    textContent: '',
    _innerHTML: '',
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) {
      this._innerHTML = String(v);
      this.children = [];
      for (const m of this._innerHTML.matchAll(/<span[^>]*class="([^"]+)"/g)) {
        const child = makeFakeElement('span');
        child.className = m[1];
        child.parentElement = el;
        child.parentNode = el;
        this.children.push(child);
      }
    },
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, force) => {
        const next = force === undefined ? !classes.has(c) : Boolean(force);
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains: (c) => classes.has(c),
    },
    get className() { return [...classes].join(' '); },
    set className(v) { classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    appendChild(child) {
      child.parentNode = el;
      child.parentElement = el;
      el.children.push(child);
      return child;
    },
    append(...nodes) { nodes.forEach(n => el.appendChild(n)); },
    replaceChildren(...nodes) { el.children = []; nodes.forEach(n => el.appendChild(n)); },
    insertBefore(child, ref) {
      child.parentNode = el;
      child.parentElement = el;
      const idx = el.children.indexOf(ref);
      if (idx >= 0) el.children.splice(idx, 0, child);
      else el.children.push(child);
      return child;
    },
    remove() {
      if (el.parentElement) {
        el.parentElement.children = el.parentElement.children.filter(c => c !== el);
        el.parentElement = null;
        el.parentNode = null;
      }
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      if (!listeners.has(type)) return;
      listeners.set(type, listeners.get(type).filter(f => f !== fn));
    },
    dispatchEvent(evt) {
      const fns = listeners.get(evt.type) || [];
      fns.forEach(fn => fn({ ...evt, target: el, currentTarget: el, stopPropagation() {}, preventDefault() {} }));
      return true;
    },
    click() { el.dispatchEvent({ type: 'click' }); },
    querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const cls = sel.startsWith('.') ? sel.slice(1) : null;
      const out = [];
      const walk = (node) => {
        for (const ch of node.children || []) {
          if (cls && ch.classList?.contains(cls)) out.push(ch);
          walk(ch);
        }
      };
      walk(el);
      return out;
    },
    closest() { return null; },
    getBoundingClientRect() { return { top: 20, bottom: 40, left: 20, right: 120, height: 20, width: 100 }; },
  };
  return el;
}

async function loadLibraryModule(relFile, { globals = {}, stubs = {} } = {}) {
  const fullPath = path.join(LIB_DIR, relFile);
  const byId = new Map();
  const fakeDoc = {
    body: makeFakeElement('body'),
    head: makeFakeElement('head'),
    createElement: (tag) => makeFakeElement(tag),
    createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
    getElementById: (id) => byId.get(id) || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {},
    removeEventListener: () => {},
    _register(id, el) { el.id = id; byId.set(id, el); return el; },
  };

  const ctxObj = {
    window: {
      location: { origin: 'https://odysseus.local' },
      innerWidth: 1280,
      innerHeight: 800,
      confirm: () => true,
    },
    document: fakeDoc,
    URL,
    URLSearchParams,
    Blob,
    FormData,
    Event: class FakeEvent { constructor(type, opts = {}) { this.type = type; Object.assign(this, opts); } },
    CSS: { escape: (v) => String(v) },
    navigator: { clipboard: { writeText: async () => {} } },
    console: { log() {}, warn() {}, error() {} },
    setTimeout: (fn) => { fn(); return 1; },
    clearTimeout: () => {},
    requestAnimationFrame: (fn) => { fn(); return 1; },
    confirm: () => true,
    fetch: async () => ({ ok: true, status: 200, json: async () => ({}), text: async () => '', blob: async () => new Blob(['']) }),
    ...globals,
  };
  ctxObj.globalThis = ctxObj;
  if (!ctxObj.window.location) ctxObj.window.location = { origin: 'https://odysseus.local' };

  const context = createContext(ctxObj);
  const cache = new Map();

  async function resolveAndLink(filePath) {
    const abs = path.resolve(filePath);
    if (cache.has(abs)) return cache.get(abs);
    const code = fs.readFileSync(abs, 'utf8');
    const mod = new SourceTextModule(code, { context, identifier: abs });
    cache.set(abs, mod);
    await mod.link(async (specifier) => {
      if (stubs[specifier]) {
        const exportsObj = stubs[specifier];
        const synth = new SyntheticModule(Object.keys(exportsObj), function () {
          for (const [k, v] of Object.entries(exportsObj)) this.setExport(k, v);
        }, { context, identifier: `stub:${specifier}` });
        return synth;
      }
      if (specifier.startsWith('.')) {
        return resolveAndLink(path.resolve(path.dirname(abs), specifier));
      }
      if (specifier.startsWith('/static/')) {
        return resolveAndLink(path.join(ROOT, 'static', specifier.slice('/static/'.length)));
      }
      throw new Error(`Unexpected import in test: ${specifier}`);
    });
    await mod.evaluate();
    return mod;
  }

  const mod = await resolveAndLink(fullPath);
  return { exports: mod.namespace, document: fakeDoc, context: ctxObj };
}

describe('sortPicker', () => {
  it('provides distinct icons for all six sort modes and falls back to recent', async () => {
    const { exports: mod } = await loadLibraryModule('sortPicker.js');
    const keys = ['recent', 'oldest', 'most-messages', 'most-sources', 'edits', 'alpha'];
    const icons = keys.map(k => mod.librarySortIcon(k));
    assert.equal(new Set(icons).size, keys.length);
    assert.equal(mod.librarySortIcon('unknown-sort'), mod.LIBRARY_SORT_ICONS.recent);
  });

  it('enhances a select element idempotently and dispatches change on option click', async () => {
    const { exports: mod, document: doc } = await loadLibraryModule('sortPicker.js');
    const container = doc.createElement('div');
    const select = doc.createElement('select');
    select.options = [
      { value: 'recent', textContent: 'Recent' },
      { value: 'alpha', textContent: 'A-Z' },
    ];
    select.selectedIndex = 0;
    select.value = 'recent';
    container.appendChild(select);

    let changes = 0;
    select.addEventListener('change', () => { changes += 1; });

    mod.enhanceLibrarySortSelect(select);
    mod.enhanceLibrarySortSelect(select); // idempotent second call
    assert.equal(select.dataset.enhanced, 'true');
    assert.equal(select.style.display, 'none');

    const picker = container.children[0];
    const items = picker.querySelectorAll('.library-sort-item');
    assert.equal(items.length, 2);
    items[1].click();
    assert.equal(select.value, 'alpha');
    assert.equal(changes, 1);
  });
});

describe('researchView security & behavior', () => {
  it('whitelists only http/https URLs in safeResearchHref and escapes output', async () => {
    const { exports: mod } = await loadLibraryModule('researchView.js');
    assert.equal(mod.safeResearchHref('https://example.org/a?x=1&y=2', escHtml), 'https://example.org/a?x=1&amp;y=2');
    assert.equal(mod.safeResearchHref('http://example.org/test', escHtml), 'http://example.org/test');
    assert.equal(mod.safeResearchHref('javascript:alert(1)', escHtml), '');
    assert.equal(mod.safeResearchHref('data:text/html,<script>alert(1)</script>', escHtml), '');
    assert.equal(mod.safeResearchHref('vbscript:msgbox(1)', escHtml), '');
    assert.equal(mod.safeResearchHref('file:///etc/passwd', escHtml), '');
    assert.equal(mod.safeResearchHref('https://example.org/a"b<c>', escHtml), 'https://example.org/a%22b%3Cc%3E');
  });

  it('escapes error messages when research library load fails', async () => {
    const { exports: mod, document: doc } = await loadLibraryModule('researchView.js', {
      globals: {
        fetch: async () => ({ ok: false, statusText: '<img src=x onerror=alert(1)>' }),
      },
    });
    const grid = doc._register('doclib-research-grid', doc.createElement('div'));
    const view = mod.createResearchView({
      getApiBase: () => '',
      esc: escHtml,
      uiModule: { showToast() {}, showError() {} },
      markdownModule: { mdToHtml: (s) => escHtml(s) },
      maybeCascadeGrid: () => {},
      closeLibrary: () => {},
    });
    await view.load();
    assert.ok(grid.innerHTML.includes('&lt;img src=x onerror=alert(1)&gt;'));
    assert.ok(!grid.innerHTML.includes('<img src=x'));
  });
});

describe('documentActions', () => {
  it('formats email exports as RFC 5322 .eml and respects forced markdown/text formats', async () => {
    const { exports: mod } = await loadLibraryModule('documentActions.js');
    const emailDoc = {
      title: 'Status Update',
      language: 'email',
      current_content: 'To: alice@example.com\nSubject: Hi\n---\nBody text',
    };
    assert.equal(mod.isEmailDocument(emailDoc), true);

    const eml = mod.documentExport(emailDoc);
    assert.equal(eml.filename, 'Status Update.eml');
    assert.equal(eml.type, 'message/rfc822');
    assert.equal(eml.content, 'To: alice@example.com\nSubject: Hi\r\n\r\nBody text');

    const md = mod.documentExport(emailDoc, mod.DOCUMENT_EXPORT_EXT_MAP, 'markdown');
    assert.equal(md.filename, 'Status Update.md');
    assert.equal(md.type, 'text/markdown;charset=utf-8');
    assert.ok(md.content.includes('\n---\n'));

    const txt = mod.documentExport({ title: 'notes.txt', language: 'python', current_content: 'x=1' }, mod.DOCUMENT_EXPORT_EXT_MAP, 'text');
    assert.equal(txt.filename, 'notes.txt');
    assert.equal(txt.type, 'text/plain;charset=utf-8');
  });

  it('opens orphaned docs directly without switching sessions and marks intent before session switch', async () => {
    const events = [];
    const { exports: mod } = await loadLibraryModule('documentActions.js');
    const actions = mod.createDocumentActions({
      getApiBase: () => '',
      getDocs: () => new Map(),
      isOpen: () => false,
      loadDocument: async (id) => { events.push(['load', id]); },
      prepareDocumentOpen: (sid) => { events.push(['prepare', sid]); },
      switchToDoc: () => {},
      openPanel: () => {},
      addDocToTabs: () => {},
      syncDocIndicator: () => { events.push(['sync']); },
      closeLibrary: () => { events.push(['close']); },
      sessionModule: {
        getCurrentSessionId: () => 'sess-a',
        selectSession: async (sid) => { events.push(['select', sid]); },
      },
      uiModule: { showToast() {}, showError() {} },
    });

    await actions.openDocument({ id: 'orphan-1', session_id: null });
    assert.deepEqual(events, [['prepare', null], ['close'], ['load', 'orphan-1']]);

    events.length = 0;
    await actions.openInSession({ id: 'linked-2', session_id: 'sess-b' });
    assert.deepEqual(events, [
      ['prepare', 'sess-b'],
      ['close'],
      ['select', 'sess-b'],
      ['load', 'linked-2'],
      ['sync'],
    ]);
  });

  it('propagates delete errors without removing document from state', async () => {
    const errors = [];
    let removed = 0;
    const { exports: mod } = await loadLibraryModule('documentActions.js', {
      globals: {
        fetch: async () => ({ ok: false, status: 403, json: async () => ({ detail: 'Forbidden' }) }),
      },
    });
    const actions = mod.createDocumentActions({
      getApiBase: () => '',
      getDocs: () => new Map(),
      isOpen: () => false,
      loadDocument: async () => {},
      prepareDocumentOpen: () => {},
      switchToDoc: () => {},
      openPanel: () => {},
      addDocToTabs: () => {},
      syncDocIndicator: () => {},
      closeLibrary: () => {},
      sessionModule: {},
      uiModule: {
        styledConfirm: async () => true,
        showToast() {},
        showError: (m) => errors.push(m),
      },
    });
    await actions.deleteSingle('doc-9', null, () => { removed += 1; });
    assert.equal(removed, 0);
    assert.deepEqual(errors, ['Failed to delete document: Forbidden']);
  });

  it('sends deduplicated title in POST /api/document when importing a document', async () => {
    const requests = [];
    const tabsAdded = [];
    const { exports: mod } = await loadLibraryModule('documentActions.js', {
      globals: {
        fetch: async (url, init = {}) => {
          requests.push({ url, method: init.method || 'GET', body: init.body ? JSON.parse(init.body) : null });
          if (url === '/api/document/doc-src-1') {
            return {
              ok: true,
              json: async () => ({
                id: 'doc-src-1',
                title: 'Project Plan',
                language: 'markdown',
                current_content: '# Plan',
              }),
            };
          }
          if (url === '/api/document' && init.method === 'POST') {
            const payload = JSON.parse(init.body);
            return {
              ok: true,
              json: async () => ({
                id: 'doc-copy-1',
                title: payload.title,
                language: payload.language,
                current_content: payload.content,
              }),
            };
          }
          throw new Error(`Unexpected fetch: ${url}`);
        },
      },
    });

    const existingDocs = new Map([
      ['d1', { sessionId: 'sess-a', title: 'Project Plan' }],
      ['d2', { sessionId: 'sess-a', title: 'Project Plan (2)' }],
      ['d3', { sessionId: 'sess-other', title: 'Project Plan (3)' }],
    ]);

    const actions = mod.createDocumentActions({
      getApiBase: () => '',
      getDocs: () => existingDocs,
      isOpen: () => true,
      loadDocument: async () => {},
      prepareDocumentOpen: () => {},
      switchToDoc: () => {},
      openPanel: () => {},
      addDocToTabs: (created, sid) => { tabsAdded.push({ created, sid }); },
      syncDocIndicator: () => {},
      closeLibrary: () => {},
      sessionModule: {
        getCurrentSessionId: () => 'sess-a',
      },
      uiModule: { showToast() {}, showError() {} },
    });

    await actions.importDocument({ id: 'doc-src-1', title: 'Fallback Title', language: 'markdown' });

    const postReq = requests.find(r => r.url === '/api/document' && r.method === 'POST');
    assert.ok(postReq, 'expected POST /api/document request');
    assert.deepEqual(postReq.body, {
      session_id: 'sess-a',
      title: 'Project Plan (3)',
      language: 'markdown',
      content: '# Plan',
    });
    assert.equal(tabsAdded.length, 1);
    assert.equal(tabsAdded[0].created.title, 'Project Plan (3)');
  });
});

describe('documentsSelection', () => {
  it('uses zip export when >5 documents are selected and reports errors cleanly', async () => {
    const downloads = [];
    const toasts = [];
    const posted = [];
    const { exports: mod } = await loadLibraryModule('documentsSelection.js', {
      stubs: {
        '/static/js/shared/platform/downloads.js': {
          downloadBlob: (blob, filename, delay) => downloads.push({ filename, delay, size: blob.size }),
        },
      },
      globals: {
        fetch: async (url, init) => {
          posted.push({ url, body: JSON.parse(init.body) });
          return { ok: true, blob: async () => new Blob(['PK\x03\x04']) };
        },
      },
    });

    const sel = mod.createDocumentsSelection({
      getApiBase: () => '',
      getDocsList: () => [],
      isArchivedView: () => false,
      renderGrid: () => {},
      fetchDocuments: async () => {},
      importDocument: async () => {},
      uiModule: { showToast: (m) => toasts.push(m), showError: (m) => toasts.push(`ERR:${m}`) },
    });

    for (let i = 1; i <= 6; i += 1) sel.add(`doc-${i}`);
    await sel.bulkExport();
    assert.equal(posted.length, 1);
    assert.equal(posted[0].url, '/api/documents/export-zip');
    assert.equal(posted[0].body.ids.length, 6);
    assert.equal(downloads.length, 1);
    assert.equal(downloads[0].filename, 'documents.zip');
    assert.ok(toasts.some(t => t.includes('Exported 6 documents (zip)')));
  });
});

describe('Documents tab loading', () => {
  async function setup(fetch) {
    const { exports: mod, document: doc } = await loadLibraryModule('documentsView.js', {
      globals: { fetch },
      stubs: { '/static/js/spinner.js': { default: { createLoadingRow: () => makeFakeElement() } } },
    });
    const grid = doc._register('doclib-grid', doc.createElement('div'));
    const view = mod.createDocumentsView({ getApiBase: () => '', esc: escHtml });
    view.resetForOpen();
    return { grid, view, doc };
  }

  const empty = { ok: true, json: async () => ({ documents: [], total: 0, languages: {}, session_count: 0 }) };

  for (const status of [401, 503, 'offline']) {
    it(`offers retry after ${status} and shows the empty state only after success`, async () => {
      let calls = 0;
      const { grid, view } = await setup(async () => {
        if (++calls > 1) return empty;
        if (status === 'offline') throw new Error('offline');
        return { ok: false, status };
      });
      await view.fetchDocuments(false);
      assert.doesNotMatch(grid.innerHTML, /No documents yet/);
      const retry = grid.querySelector('.memory-toolbar-btn');
      assert.equal(retry?.textContent, 'Retry');
      retry.click();
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(calls, 2);
      assert.match(grid.innerHTML, /No documents yet/);
    });
  }

  it('ignores a response from a closed Library when a new view owns the grid', async () => {
    let finish;
    const { grid, view } = await setup(() => new Promise(resolve => { finish = resolve; }));
    const pending = view.fetchDocuments(false);
    view.cleanupOnClose();
    grid.innerHTML = 'Reopened documents';
    finish(empty);
    await pending;
    assert.equal(grid.innerHTML, 'Reopened documents');
  });

  it('does not let pagination replace an in-flight refresh', async () => {
    let finish;
    let calls = 0;
    const { view } = await setup(() => {
      if (++calls === 2) return new Promise(resolve => { finish = resolve; });
      return empty;
    });
    await view.fetchDocuments(false);
    const refresh = view.fetchDocuments(false);
    await view.fetchDocuments(true);
    finish(empty);
    await refresh;
    assert.equal(calls, 2);
  });

  it('does not display an empty library while a first load is pending', async () => {
    let finish;
    const { view, grid } = await setup(() => new Promise(resolve => { finish = resolve; }));
    const pending = view.fetchDocuments(false);
    view.selection.enterSelectMode();
    assert.doesNotMatch(grid.innerHTML, /No documents yet/);
    finish(empty);
    await pending;
    assert.match(grid.innerHTML, /No documents yet/);
  });

  it('keeps a late archive from resetting the reopened Library', async () => {
    let finish;
    const { view, grid, doc } = await setup(url => url.includes('/archive?')
      ? new Promise(resolve => { finish = resolve; })
      : empty);
    view.selection.enterSelectMode();
    view.selection.add('demo');
    const pending = view.selection.bulkArchive();
    view.cleanupOnClose();
    const selectAll = doc._register('doclib-select-all', doc.createElement('input'));
    selectAll.checked = true;
    grid.innerHTML = 'Reopened documents';
    finish({ ok: true });
    await pending;
    assert.equal(grid.innerHTML, 'Reopened documents');
    assert.equal(selectAll.checked, true);
  });

  it('ignores a stale failure after a successful refresh', async () => {
    let finish;
    const { grid, view } = await setup(() => finish ? empty : new Promise(resolve => { finish = resolve; }));
    const first = view.fetchDocuments(false);
    await view.fetchDocuments(false);
    finish({ ok: false, status: 503 });
    await first;
    assert.match(grid.innerHTML, /No documents yet/);
    assert.equal(grid.querySelector('.memory-toolbar-btn'), null);
  });
});

describe('documentsView search highlighting & counters', () => {
  it('escapes HTML before applying multi-term search highlight marks', async () => {
    const { exports: mod } = await loadLibraryModule('documentsView.js');
    const out = mod.highlightSearch('<script>alpha beta</script>', 'alpha beta', escHtml);
    assert.ok(!out.includes('<script>'));
    assert.ok(out.includes('&lt;script&gt;'));
    assert.ok(out.includes('<mark class="doclib-search-hl">alpha</mark>'));
    assert.ok(out.includes('<mark class="doclib-search-hl">beta</mark>'));
  });
});

describe('chatsView transcript copy', () => {
  it('strips think blocks and formats User/Assistant transcript lines', async () => {
    let copied = '';
    const { exports: mod } = await loadLibraryModule('chatsView.js', {
      globals: {
        fetch: async () => ({
          ok: true,
          json: async () => ([
            { role: 'system', content: 'hidden' },
            { role: 'user', content: 'Hello there' },
            { role: 'assistant', content: '<think>secret reasoning</think>Final answer.' },
          ]),
        }),
      },
    });
    await mod.copyChatById('sess-42', {
      getApiBase: () => '',
      uiModule: { copyToClipboard: async (txt) => { copied = txt; }, showError() {} },
    });
    assert.equal(copied, 'User: Hello there\n\nAssistant: Final answer.');
  });
});
