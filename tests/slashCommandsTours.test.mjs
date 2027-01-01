import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { register } from 'node:module';
import test from 'node:test';

import {
  COOKBOOK_TOUR,
  THEME_TOUR,
  SETTINGS_TOUR,
  GALLERY_TOUR,
  BRAIN_TOUR,
  TASK1_TOUR,
} from '../static/js/tours/domain/tourDefinitions.js';
import {
  registerEscapeLayer,
  dismissTopEscapeLayer,
  _openMenuCount,
} from '../static/js/escMenuStack.js';

// Register a minimal ESM resolve/load hook so we can import the real
// static/js/slashCommands.js (and its real tour modules + escMenuStack.js)
// under plain Node without executing unrelated UI entrypoints.
const STUB_MODULES = new Set([
  'storage.js',
  'ui.js',
  'sessions.js',
  'models.js',
  'chatRenderer.js',
  'spinner.js',
  'theme.js',
  'document.js',
  'workspace.js',
  'settings.js',
  'cookbook.js',
  'compare/index.js',
  'providerDeviceFlow.js',
  'appConfig.js',
  'document/domain/documentKinds.js',
]);

const hookSource = `
const STUBS = new Set(${JSON.stringify([...STUB_MODULES])});
export async function resolve(specifier, context, nextResolve) {
  if (specifier.startsWith('/static/js/')) {
    const mapped = new URL('../static/js/' + specifier.slice('/static/js/'.length), ${JSON.stringify(import.meta.url)}).href;
    return { url: mapped, shortCircuit: true };
  }
  const clean = specifier.split('?')[0];
  for (const suffix of STUBS) {
    if (clean.endsWith('/' + suffix) || clean === './' + suffix) {
      return { url: 'stub:///' + suffix, shortCircuit: true };
    }
  }
  return nextResolve(specifier, context);
}
export async function load(url, context, nextLoad) {
  if (url.startsWith('stub:///')) {
    const name = url.slice('stub:///'.length);
    if (name === 'compare/index.js') {
      return { format: 'module', source: 'export const EVAL_PROMPTS = [];', shortCircuit: true };
    }
    if (name === 'providerDeviceFlow.js') {
      return { format: 'module', source: 'export const PROVIDER_DEVICE_FLOWS = {}; export function formatDeviceFlowError(e) { return String(e); } export async function runProviderDeviceFlow() {}', shortCircuit: true };
    }
    if (name === 'appConfig.js') {
      return { format: 'module', source: 'export function getSettings() { return {}; }', shortCircuit: true };
    }
    if (name === 'document/domain/documentKinds.js') {
      return { format: 'module', source: 'export function _htmlToPlainText(s) { return String(s || ""); }', shortCircuit: true };
    }
    if (name === 'storage.js') {
      return { format: 'module', source: 'export default { KEYS: { TOGGLES: "toggles" }, getJSON: (_k, d) => d, setJSON: () => {} };', shortCircuit: true };
    }
    if (name === 'ui.js') {
      return { format: 'module', source: 'export default { esc: s => String(s || ""), scrollHistory: () => {} };', shortCircuit: true };
    }
    if (name === 'sessions.js') {
      return { format: 'module', source: 'export default { getCurrentSessionId: () => "sess-1" };', shortCircuit: true };
    }
    if (name === 'chatRenderer.js') {
      return { format: 'module', source: 'export default { addMessage: () => {}, hideWelcomeScreen: () => {} };', shortCircuit: true };
    }
    return { format: 'module', source: 'export default {};', shortCircuit: true };
  }
  return nextLoad(url, context);
}
`;
register(`data:text/javascript;base64,${Buffer.from(hookSource).toString('base64')}`);

const {
  clearTourInput,
  ensureModalTourStyles,
  createTourTooltip,
  createTourHalo,
  positionModalTooltip,
  renderModalStepHtml,
  clearTourOverlayDOM,
} = await import('../static/js/tours/ui/tourOverlay.js');

function createFakeDom() {
  const winListeners = new Map();
  const docListeners = new Map();
  let rafSeq = 0;
  const rafQueue = new Map();

  class FakeClassList {
    constructor(el) {
      this._el = el;
      this._set = new Set();
    }
    add(...names) { names.forEach(n => this._set.add(n)); }
    remove(...names) { names.forEach(n => this._set.delete(n)); }
    contains(name) { return this._set.has(name); }
    toggle(name, force) {
      if (force === undefined) {
        if (this._set.has(name)) { this._set.delete(name); return false; }
        this._set.add(name); return true;
      }
      if (force) this._set.add(name); else this._set.delete(name);
      return force;
    }
    toArray() { return [...this._set]; }
  }

  function matchSingleSelector(el, sel) {
    sel = sel.trim();
    if (!sel) return false;
    if (sel.includes(' ')) {
      const parts = sel.split(/\s+/).filter(Boolean);
      const leaf = parts[parts.length - 1];
      if (!matchSingleSelector(el, leaf)) return false;
      let cur = el.parentNode;
      for (let i = parts.length - 2; i >= 0; i--) {
        let matched = false;
        while (cur) {
          if (matchSingleSelector(cur, parts[i])) { matched = true; break; }
          cur = cur.parentNode;
        }
        if (!matched) return false;
        cur = cur.parentNode;
      }
      return true;
    }
    const idMatch = sel.match(/#([A-Za-z0-9_-]+)/);
    if (idMatch && el.id !== idMatch[1]) return false;
    const attrMatches = [...sel.matchAll(/\[([A-Za-z0-9_-]+)(?:="([^"]*)")?\]/g)];
    for (const [, attr, val] of attrMatches) {
      const actual = el.getAttribute(attr);
      if (actual === null || actual === undefined) return false;
      if (val !== undefined && actual !== val) return false;
    }
    const stripped = sel
      .replace(/:has\([^)]*\)/g, '')
      .replace(/\[[^\]]*\]/g, '')
      .replace(/#[A-Za-z0-9_-]+/g, '');
    const classMatches = [...stripped.matchAll(/\.([A-Za-z0-9_-]+)/g)];
    for (const [, cls] of classMatches) {
      if (!el.classList.contains(cls)) return false;
    }
    const hasMatch = sel.match(/:has\(([^)]+)\)/);
    if (hasMatch) {
      const inner = hasMatch[1].replace(/^>\s*/, '').trim();
      if (!el.querySelector(inner)) return false;
    }
    return Boolean(idMatch || attrMatches.length || classMatches.length || hasMatch);
  }

  function matchesSelector(el, selector) {
    return selector.split(',').some(part => matchSingleSelector(el, part));
  }

  class FakeElement {
    constructor(tagName) {
      this.tagName = tagName.toUpperCase();
      this.id = '';
      this.classList = new FakeClassList(this);
      this.dataset = {};
      this.attributes = new Map();
      this.style = {};
      this.children = [];
      this.parentNode = null;
      this.listeners = new Map();
      this.value = '';
      this.offsetWidth = 260;
      this.offsetHeight = 100;
      this.scrollCount = 0;
      this.clickCount = 0;
      this._innerHTML = '';
      this._textContent = '';
      this._rect = { top: 120, left: 140, width: 200, height: 60, right: 340, bottom: 180 };
    }
    get className() { return this.classList.toArray().join(' '); }
    set className(val) {
      this.classList = new FakeClassList(this);
      String(val || '').split(/\s+/).filter(Boolean).forEach(c => this.classList.add(c));
    }
    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur === doc.body || cur === doc.head || cur === doc.documentElement) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    setAttribute(k, v) {
      this.attributes.set(k, String(v));
      if (k === 'id') this.id = String(v);
      if (k === 'class') this.className = String(v);
      if (k.startsWith('data-')) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        this.dataset[camel] = String(v);
      }
    }
    getAttribute(k) {
      if (k === 'id') return this.id || null;
      if (this.attributes.has(k)) return this.attributes.get(k);
      if (k.startsWith('data-')) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        if (camel in this.dataset) return String(this.dataset[camel]);
      }
      return null;
    }
    get innerHTML() { return this._innerHTML; }
    set innerHTML(html) {
      this._innerHTML = String(html || '');
      this._textContent = '';
      this.children = [];
      const textMatch = this._innerHTML.match(/<div class="tour-text">([\s\S]*?)<\/div>/);
      if (textMatch) {
        const div = new FakeElement('div');
        div.className = 'tour-text';
        div._innerHTML = textMatch[1];
        this.appendChild(div);
      }
      const btnRe = /<button([^>]*)>([\s\S]*?)<\/button>/g;
      let m;
      while ((m = btnRe.exec(this._innerHTML)) !== null) {
        const btn = new FakeElement('button');
        const attrs = m[1];
        const clsM = attrs.match(/class="([^"]*)"/);
        if (clsM) btn.className = clsM[1];
        const actM = attrs.match(/data-act="([^"]*)"/);
        if (actM) btn.setAttribute('data-act', actM[1]);
        btn.textContent = m[2];
        this.appendChild(btn);
      }
    }
    get textContent() {
      if (this._textContent) return this._textContent;
      if (this.children.length) return this.children.map(ch => ch.textContent).join('');
      return this._innerHTML;
    }
    set textContent(v) {
      this._textContent = String(v ?? '');
      this._innerHTML = this._textContent;
      this.children = [];
    }
    appendChild(child) {
      if (child.parentNode) child.remove();
      child.parentNode = this;
      this.children.push(child);
      return child;
    }
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx !== -1) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    }
    getBoundingClientRect() { return { ...this._rect }; }
    scrollIntoView() { this.scrollCount += 1; }
    addEventListener(type, fn, opts) {
      const capture = Boolean(typeof opts === 'boolean' ? opts : opts?.capture);
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push({ fn, capture });
    }
    removeEventListener(type, fn, opts) {
      const capture = Boolean(typeof opts === 'boolean' ? opts : opts?.capture);
      const list = this.listeners.get(type);
      if (!list) return;
      const idx = list.findIndex(item => item.fn === fn && item.capture === capture);
      if (idx !== -1) list.splice(idx, 1);
    }
    dispatchEvent(evt) {
      const event = {
        type: evt.type,
        target: evt.target || this,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopImmediatePropagation() { this._stopped = true; },
      };
      const path = [];
      let cur = this;
      while (cur) { path.push(cur); cur = cur.parentNode; }
      for (let i = path.length - 1; i >= 0; i--) {
        const list = [...(path[i].listeners.get(event.type) || [])];
        for (const item of list) {
          if (item.capture) item.fn(event);
          if (event._stopped) return !event.defaultPrevented;
        }
      }
      for (let i = 0; i < path.length; i++) {
        const list = [...(path[i].listeners.get(event.type) || [])];
        for (const item of list) {
          if (!item.capture) item.fn(event);
          if (event._stopped) return !event.defaultPrevented;
        }
      }
      return !event.defaultPrevented;
    }
    click() {
      this.clickCount += 1;
      this.dispatchEvent({ type: 'click', target: this });
    }
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matchesSelector(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    }
    querySelectorAll(sel) {
      const out = [];
      const walk = (node) => {
        for (const ch of node.children) {
          if (matchesSelector(ch, sel)) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    }
  }

  const doc = {
    documentElement: new FakeElement('html'),
    head: new FakeElement('head'),
    body: new FakeElement('body'),
    createElement(tag) { return new FakeElement(tag); },
    createTextNode(text) {
      const n = new FakeElement('#text');
      n.textContent = text;
      return n;
    },
    getElementById(id) {
      return this.querySelector('#' + id);
    },
    querySelectorAll(sel) {
      return [...this.head.querySelectorAll(sel), ...this.body.querySelectorAll(sel)];
    },
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    },
    addEventListener(type, fn, opts) {
      const capture = Boolean(typeof opts === 'boolean' ? opts : opts?.capture);
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push({ fn, capture });
    },
    removeEventListener(type, fn, opts) {
      const capture = Boolean(typeof opts === 'boolean' ? opts : opts?.capture);
      const list = docListeners.get(type);
      if (!list) return;
      const idx = list.findIndex(item => item.fn === fn && item.capture === capture);
      if (idx !== -1) list.splice(idx, 1);
    },
  };
  doc.documentElement.appendChild(doc.head);
  doc.documentElement.appendChild(doc.body);

  const storageMap = new Map();
  const win = {
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener(type, fn, opts) {
      const capture = Boolean(typeof opts === 'boolean' ? opts : opts?.capture);
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push({ fn, capture });
    },
    removeEventListener(type, fn, opts) {
      const capture = Boolean(typeof opts === 'boolean' ? opts : opts?.capture);
      const list = winListeners.get(type);
      if (!list) return;
      const idx = list.findIndex(item => item.fn === fn && item.capture === capture);
      if (idx !== -1) list.splice(idx, 1);
    },
    getWindowListenerCount(type) {
      return (winListeners.get(type) || []).length;
    },
  };

  const localStorage = {
    getItem: k => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => { storageMap.set(k, String(v)); },
    removeItem: k => { storageMap.delete(k); },
    clear: () => { storageMap.clear(); },
  };

  function requestAnimationFrame(cb) {
    const id = ++rafSeq;
    rafQueue.set(id, cb);
    return id;
  }
  function cancelAnimationFrame(id) {
    rafQueue.delete(id);
  }
  function flushRaf(limit = 4) {
    for (let i = 0; i < limit && rafQueue.size > 0; i++) {
      const entries = [...rafQueue.entries()];
      rafQueue.clear();
      for (const [, cb] of entries) cb(performance.now());
    }
  }

  return {
    window: win,
    document: doc,
    localStorage,
    requestAnimationFrame,
    cancelAnimationFrame,
    flushRaf,
    FakeElement,
    Event: class FakeEvent {
      constructor(type, init = {}) {
        this.type = type;
        this.bubbles = Boolean(init.bubbles);
      }
    },
  };
}

function installDom(dom) {
  const prev = {
    window: globalThis.window,
    document: globalThis.document,
    localStorage: globalThis.localStorage,
    requestAnimationFrame: globalThis.requestAnimationFrame,
    cancelAnimationFrame: globalThis.cancelAnimationFrame,
    Event: globalThis.Event,
    fetch: globalThis.fetch,
    MutationObserver: globalThis.MutationObserver,
  };
  globalThis.window = dom.window;
  globalThis.document = dom.document;
  globalThis.localStorage = dom.localStorage;
  globalThis.requestAnimationFrame = dom.requestAnimationFrame;
  globalThis.cancelAnimationFrame = dom.cancelAnimationFrame;
  globalThis.Event = dom.Event;
  globalThis.MutationObserver = class { observe() {} disconnect() {} };
  globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });
  return () => {
    for (const [k, v] of Object.entries(prev)) {
      if (v === undefined) delete globalThis[k];
      else globalThis[k] = v;
    }
  };
}

function addEl(parent, tag, { id, classes = [], attrs = {}, rect } = {}) {
  const el = globalThis.document.createElement(tag);
  if (id) el.setAttribute('id', id);
  classes.forEach(c => el.classList.add(c));
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (rect) el._rect = { ...rect };
  parent.appendChild(el);
  return el;
}

function buildChatAndModals(dom, { includeCookbookRunning = false } = {}) {
  const body = dom.document.body;
  const chatHistory = addEl(body, 'div', { id: 'chat-history' });
  const msg = addEl(body, 'textarea', { id: 'message' });

  // Cookbook modal
  const cookbook = addEl(body, 'div', { id: 'cookbook-modal', classes: ['modal', 'hidden'] });
  const cbContent = addEl(cookbook, 'div', { classes: ['modal-content'] });
  const cbTabs = ['Settings', 'Search', 'Serve', 'Dependencies'];
  if (includeCookbookRunning) cbTabs.push('Running');
  for (const name of cbTabs) {
    addEl(cbContent, 'button', { classes: ['cookbook-tab'], attrs: { 'data-backend': name } });
  }
  addEl(cbContent, 'input', { id: 'cookbook-dl-repo' });
  const hwCard = addEl(cbContent, 'div', { classes: ['admin-card'] });
  addEl(hwCard, 'div', { id: 'hwfit-list' });
  addEl(cbContent, 'button', { id: 'hwfit-hw-manual-btn' });
  addEl(cbContent, 'button', { id: 'cookbook-hf-latest-toggle' });
  const cbOpener = addEl(body, 'button', { id: 'tool-cookbook-btn' });
  cbOpener.addEventListener('click', () => cookbook.classList.remove('hidden'));

  // Theme modal
  const theme = addEl(body, 'div', { id: 'theme-modal', classes: ['modal', 'hidden'] });
  const themePopup = addEl(theme, 'div', { id: 'theme-popup', classes: ['modal-content'] });
  const themeTabs = addEl(themePopup, 'div', { id: 'theme-tabs' });
  addEl(themeTabs, 'button', { classes: ['admin-tab'], attrs: { 'data-tab': 'theme-tab-browse' } });
  addEl(themeTabs, 'button', { classes: ['admin-tab'], attrs: { 'data-tab': 'theme-tab-customize' } });
  addEl(themePopup, 'div', { id: 'themeGrid' });
  addEl(themePopup, 'div', { id: 'theme-harmony-card' });
  addEl(themePopup, 'div', { id: 'themeCustom' });
  addEl(themePopup, 'select', { id: 'theme-bg-pattern-select' });
  addEl(themePopup, 'div', { id: 'theme-opacity-wrap' });
  const themeOpener = addEl(body, 'button', { id: 'tool-theme-btn' });
  themeOpener.addEventListener('click', () => theme.classList.remove('hidden'));

  // Settings modal (pre-openable via opener)
  const settings = addEl(body, 'div', { id: 'settings-modal', classes: ['modal', 'hidden'] });
  const settingsContent = addEl(settings, 'div', { classes: ['modal-content'] });
  for (const tab of ['services', 'ai', 'integrations', 'search', 'appearance', 'email', 'reminders']) {
    addEl(settingsContent, 'button', { classes: ['settings-nav-item'], attrs: { 'data-settings-tab': tab } });
  }
  for (const selId of ['set-defaultModelSelect', 'set-utilityModelSelect', 'set-vlModelSelect']) {
    const card = addEl(settingsContent, 'div', { classes: ['admin-card'] });
    addEl(card, 'select', { id: selId });
  }
  const settingsOpener = addEl(body, 'button', { id: 'rail-settings' });
  settingsOpener.addEventListener('click', () => settings.classList.remove('hidden'));

  // Gallery modal
  const gallery = addEl(body, 'div', { id: 'gallery-modal', classes: ['modal', 'hidden'] });
  const galleryContent = addEl(gallery, 'div', { classes: ['modal-content'] });
  for (const tab of ['images', 'albums', 'editor']) {
    addEl(galleryContent, 'button', { classes: ['gallery-tab'], attrs: { 'data-tab': tab } });
  }
  addEl(galleryContent, 'div', { id: 'gallery-upload-tile' });
  const galleryOpener = addEl(body, 'button', { id: 'tool-gallery-btn' });
  galleryOpener.addEventListener('click', () => gallery.classList.remove('hidden'));

  // Memory/Brain modal
  const memory = addEl(body, 'div', { id: 'memory-modal', classes: ['modal', 'hidden'] });
  const memoryContent = addEl(memory, 'div', { classes: ['memory-modal-content'] });
  for (const tab of ['browse', 'skills', 'settings']) {
    addEl(memoryContent, 'button', { classes: ['memory-tab'], attrs: { 'data-memory-tab': tab } });
  }
  addEl(memoryContent, 'button', { id: 'memory-tidy-btn' });
  addEl(memoryContent, 'div', { classes: ['memory-tab-panel'], attrs: { 'data-memory-panel': 'skills' } });
  addEl(memoryContent, 'div', { classes: ['memory-tab-panel'], attrs: { 'data-memory-panel': 'settings' } });
  const memoryOpener = addEl(body, 'button', { id: 'tool-memory-btn' });
  memoryOpener.addEventListener('click', () => memory.classList.remove('hidden'));

  // Tasks modal
  const tasks = addEl(body, 'div', { id: 'tasks-modal', classes: ['modal'] });
  const tasksContent = addEl(tasks, 'div', { classes: ['modal-content'] });
  addEl(tasksContent, 'button', { id: 'tasks-pause-all-btn' });
  addEl(tasksContent, 'div', { classes: ['modal-body'] });

  return { chatHistory, msg, cookbook, theme, settings, gallery, memory, tasks };
}

async function waitForTooltipText(dom, predicate, timeoutMs = 1500) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    dom.flushRaf(2);
    const tt = dom.document.getElementById('tour-tooltip');
    const txt = tt?.querySelector('.tour-text')?.innerHTML || '';
    if (tt && txt && (!predicate || predicate(txt, tt))) return tt;
    await new Promise(r => setTimeout(r, 15));
  }
  throw new Error('Timed out waiting for tour tooltip');
}

function clickTooltipAct(tt, act) {
  const btn = tt.querySelector(`[data-act="${act}"]`);
  assert.ok(btn, `Expected button [data-act="${act}"] in tooltip`);
  btn.click();
}

test('published tour modules are byte-identical to maintained frontend sources', () => {
  for (const [src, pub] of [
    ['../frontend/src/features/tours/domain/tourDefinitions.js', '../static/js/tours/domain/tourDefinitions.js'],
    ['../frontend/src/features/tours/ui/tourOverlay.js', '../static/js/tours/ui/tourOverlay.js'],
  ]) {
    const a = readFileSync(new URL(src, import.meta.url), 'utf8');
    const b = readFileSync(new URL(pub, import.meta.url), 'utf8');
    assert.equal(b, a, `${pub} must match ${src} byte-for-byte`);
  }
});

test('tour definitions preserve exact step counts, selectors, copy, and fresh-object semantics', () => {
  assert.equal(COOKBOOK_TOUR.getSteps().length, 8);
  assert.equal(COOKBOOK_TOUR.getRunningStep().tab, 'Running');
  assert.equal(THEME_TOUR.getSteps().length, 6);
  assert.equal(THEME_TOUR.getSteps()[1].extraSel, '#theme-tabs .admin-tab[data-tab="theme-tab-customize"]');
  assert.equal(THEME_TOUR.getSteps()[1].interactive, true);
  assert.equal(SETTINGS_TOUR.getSteps().length, 11);
  assert.equal(SETTINGS_TOUR.finalTab, 'services');
  assert.equal(GALLERY_TOUR.getSteps().length, 5);
  assert.equal(GALLERY_TOUR.finalTab, 'images');
  assert.equal(BRAIN_TOUR.getSteps().length, 4);
  assert.equal(TASK1_TOUR.getSteps().length, 3);
  assert.equal(TASK1_TOUR.continueLabel, 'continue →');

  // Fresh per-invocation objects so callers mutating a returned step cannot pollute future runs
  const first = COOKBOOK_TOUR.getSteps();
  const second = COOKBOOK_TOUR.getSteps();
  assert.notEqual(first, second);
  assert.notEqual(first[0], second[0]);
  first[0].text = 'mutated';
  first.push({ sel: '#extra', text: 'extra' });
  assert.equal(COOKBOOK_TOUR.getSteps().length, 8);
  assert.equal(COOKBOOK_TOUR.getSteps()[0].text, '<b>Welcome to Cookbook!</b> Download / Cook / Serve models here!');
});

test('shared overlay helpers inject styles once, clamp position, and clean up halo listeners', () => {
  const dom = createFakeDom();
  const restore = installDom(dom);
  try {
    const msg = addEl(dom.document.body, 'textarea', { id: 'message' });
    msg.value = '/tour-cookbook';
    clearTourInput();
    assert.equal(msg.value, '');

    ensureModalTourStyles();
    ensureModalTourStyles();
    assert.equal(dom.document.querySelectorAll('#tour-styles').length, 1);

    const target = addEl(dom.document.body, 'div', { id: 'target-box' });
    const halo = createTourHalo(target, { trackEntranceMs: 0 });
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 1);
    assert.equal(dom.window.getWindowListenerCount('resize'), 1);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 1);
    halo.destroy();
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);

    const tt = createTourTooltip();
    tt.innerHTML = renderModalStepHtml('Step text', { isFirst: true, isLast: false });
    assert.equal(tt.querySelector('[data-act="back"]').classList.contains('disabled'), true);
    assert.equal(tt.querySelector('[data-act="skip"]').textContent, 'skip tour');
    assert.equal(tt.querySelector('[data-act="next"]').textContent, '→');
    positionModalTooltip(tt, target, 'center-above');
    assert.equal(tt.style.left, '510px');
    clearTourOverlayDOM();
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
  } finally {
    restore();
  }
});

let _slashCommandsMod = null;
let _installedCancelActiveTour = null;

async function loadSlashCommands(dom) {
  if (!_slashCommandsMod) {
    _slashCommandsMod = await import('../static/js/slashCommands.js');
    _installedCancelActiveTour = dom.window.cancelActiveTour;
  } else if (typeof dom.window.cancelActiveTour !== 'function' && _installedCancelActiveTour) {
    dom.window.cancelActiveTour = _installedCancelActiveTour;
  }
  return _slashCommandsMod;
}

test('slashCommands.js preserves all tour COMMANDS registrations, aliases, and exports', async () => {
  const dom = createFakeDom();
  const restore = installDom(dom);
  try {
    const mod = await loadSlashCommands(dom);
    assert.equal(typeof globalThis.window.cancelActiveTour, 'function');
    assert.equal(typeof mod.handleSlashCommand, 'function');
    assert.equal(typeof mod.initSlashCommands, 'function');
    assert.equal(typeof mod.isCommand, 'function');
    assert.equal(typeof mod.default?.handleSlashCommand, 'function');

    const expectedTours = {
      demo: ['tour'],
      'tour-compare': ['compare-tour'],
      'tour-cookbook': ['cookbook-tour'],
      'tour-research': ['research-tour'],
      'tour-library': ['library-tour', 'tour-doc', 'tour-document', 'doc-tour', 'document-tour'],
      'tour-theme': ['theme-tour'],
      'tour-settings': ['tour-setting', 'settings-tour'],
      'tour-gallery': ['gallery-tour'],
      'tour-brain': ['brain-tour', 'tour-memory', 'memory-tour'],
      'tour-task-1': ['tour-task', 'tour-tasks', 'tour-tasks-1', 'tasks-tour', 'tasks-tour-1'],
      'tour-task-2': ['tour-tasks-2', 'tasks-tour-2'],
    };
    for (const [key, aliases] of Object.entries(expectedTours)) {
      assert.ok(mod.COMMANDS[key], `Missing COMMANDS.${key}`);
      assert.equal(mod.COMMANDS[key].category, 'Tours');
      assert.deepEqual(mod.COMMANDS[key].alias, aliases);
      assert.equal(typeof mod.COMMANDS[key].handler, 'function');
    }
    assert.equal('tour-notes' in mod.COMMANDS, false, 'Unregistered Notes tour must remain unregistered');
  } finally {
    restore();
  }
});

test('real handleSlashCommand walks Cookbook tour (with Running tab), Back/Next, completion, and cleans up', async () => {
  const dom = createFakeDom();
  const restore = installDom(dom);
  try {
    const { msg, cookbook } = buildChatAndModals(dom, { includeCookbookRunning: true });
    msg.value = '/tour-cookbook';
    const mod = await loadSlashCommands(dom);
    const runPromise = mod.handleSlashCommand('/tour-cookbook');

    // Step 0
    const tt = await waitForTooltipText(dom, t => t.includes('Welcome to Cookbook'));
    assert.equal(msg.value, '');
    assert.equal(dom.document.body.classList.contains('tour-active'), true);
    assert.equal(tt.querySelector('[data-act="back"]').classList.contains('disabled'), true);
    assert.equal(cookbook.querySelector('.modal-content').scrollCount, 1);

    // Next -> Step 1 -> Back -> Step 0 -> Next through all 9 steps (8 base + Running)
    clickTooltipAct(tt, 'next');
    await waitForTooltipText(dom, t => t.includes('Hosting on another machine'));
    clickTooltipAct(tt, 'back');
    await waitForTooltipText(dom, t => t.includes('Welcome to Cookbook'));

    for (let step = 0; step < 9; step++) {
      clickTooltipAct(tt, 'next');
      if (step < 8) {
        await new Promise(r => setTimeout(r, 20));
        dom.flushRaf(2);
      }
    }

    const handled = await runPromise;
    assert.equal(handled, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
    // Final tab click on Search
    assert.ok(cookbook.querySelector('.cookbook-tab[data-backend="Search"]').clickCount >= 5);
  } finally {
    restore();
  }
});

test('real handleSlashCommand exercises Theme interactive + extraSel, Brain, Gallery, Settings, Task-1, missing target, and sequential runs', async () => {
  const dom = createFakeDom();
  const restore = installDom(dom);
  try {
    const { theme, gallery, memory } = buildChatAndModals(dom);
    const mod = await loadSlashCommands(dom);

    // Theme via alias: step 0 -> next -> step 1 (2 halos: #themeGrid + extraSel) -> interactive click advances -> skip
    const themeRun = mod.handleSlashCommand('/theme-tour');
    const ttTheme = await waitForTooltipText(dom, t => t.includes('Welcome to Theme'));
    clickTooltipAct(ttTheme, 'next');
    await waitForTooltipText(dom, t => t.includes('default theme'));
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 2);
    theme.querySelector('#themeGrid').click();
    await waitForTooltipText(dom, t => t.includes('color harmony'));
    clickTooltipAct(ttTheme, 'skip');
    assert.equal(await themeRun, true);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);

    // Gallery: sets notes first-open hint flag and cleans up on skip
    const galRun = mod.handleSlashCommand('/tour-gallery');
    const ttGal = await waitForTooltipText(dom, t => t.includes('Welcome to Gallery'));
    assert.equal(dom.localStorage.getItem('odysseus-notes-first-open-hint-v1'), '1');
    clickTooltipAct(ttGal, 'skip');
    assert.equal(await galRun, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);

    // Missing target: remove #memory-tidy-btn (step 1 of /tour-brain), verify step 1 auto-skips & cleans up
    memory.querySelector('#memory-tidy-btn').remove();
    const brainRun = mod.handleSlashCommand('/tour-brain');
    const ttBrain = await waitForTooltipText(dom, t => t.includes('Memory</b> is where'));
    clickTooltipAct(ttBrain, 'next');
    assert.equal(await brainRun, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);

    // Task 1: walk all 3 steps to centered continue prompt, click "no thanks"
    const task1Run = mod.handleSlashCommand('/tour-task-1');
    const ttTask = await waitForTooltipText(dom, t => t.includes('Welcome to Tasks'));
    clickTooltipAct(ttTask, 'next');
    await waitForTooltipText(dom, t => t.includes('paused by default'));
    clickTooltipAct(ttTask, 'next');
    await waitForTooltipText(dom, t => t.includes('utility model configured'));
    clickTooltipAct(ttTask, 'next');
    await waitForTooltipText(dom, t => t.includes('Part 1 done'));
    clickTooltipAct(ttTask, 'stop');
    assert.equal(await task1Run, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);

    // Sequential re-activation leaves only one #tour-styles element
    gallery.classList.remove('hidden');
    const galRun2 = mod.handleSlashCommand('/tour-gallery');
    const ttGal2 = await waitForTooltipText(dom, t => t.includes('Welcome to Gallery'));
    assert.equal(dom.document.querySelectorAll('#tour-styles').length, 1);
    clickTooltipAct(ttGal2, 'skip');
    assert.equal(await galRun2, true);
  } finally {
    restore();
  }
});

test('external window.cancelActiveTour resolves active run, clears pending step timer, and releases halo listeners', async () => {
  const dom = createFakeDom();
  const restore = installDom(dom);
  try {
    buildChatAndModals(dom);
    const mod = await loadSlashCommands(dom);

    // Case A: cancel while paused on step 0
    const brainRun = mod.handleSlashCommand('/tour-brain');
    await waitForTooltipText(dom, t => t.includes('Memory</b> is where'));
    assert.equal(dom.window.getWindowListenerCount('resize'), 1);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 1);

    globalThis.window.cancelActiveTour('external');

    const settledA = await Promise.race([
      brainRun.then(v => ({ settled: true, value: v })),
      new Promise(r => setTimeout(() => r({ settled: false }), 250)),
    ]);
    assert.equal(settledA.settled, true, 'Active tour Promise must resolve on cancelActiveTour()');
    assert.equal(settledA.value, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0, 'resize listeners must be detached');
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0, 'scroll listeners must be detached');

    // Case B: cancel while step 1 before-delay timer (180ms) is in flight
    const brainRun2 = mod.handleSlashCommand('/tour-brain');
    const tt2 = await waitForTooltipText(dom, t => t.includes('Memory</b> is where'));
    clickTooltipAct(tt2, 'next');
    // Cancel immediately before the 180ms step-1 timer fires
    globalThis.window.cancelActiveTour('mid-timer');
    await new Promise(r => setTimeout(r, 260));
    dom.flushRaf(3);

    const settledB = await Promise.race([
      brainRun2.then(v => ({ settled: true, value: v })),
      new Promise(r => setTimeout(() => r({ settled: false }), 100)),
    ]);
    assert.equal(settledB.settled, true, 'In-flight step timer must resolve on cancelActiveTour()');
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0, 'Cancelled step timer must not recreate halos');
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
  } finally {
    restore();
  }
});

test('overlapping tour activation replaces prior run cleanly without duplicate tooltips or cross-run teardown', async () => {
  const dom = createFakeDom();
  const restore = installDom(dom);
  try {
    buildChatAndModals(dom);
    const mod = await loadSlashCommands(dom);

    let brainSettled = false;
    const brainRun = mod.handleSlashCommand('/tour-brain').then(v => { brainSettled = true; return v; });
    const oldTooltip = await waitForTooltipText(dom, t => t.includes('Memory</b> is where'));

    // Start a second tour while Brain tour is still active
    const galleryRun = mod.handleSlashCommand('/tour-gallery');
    const galTooltip = await waitForTooltipText(dom, t => t.includes('Welcome to Gallery'));

    const settledFirst = await Promise.race([
      brainRun.then(() => true),
      new Promise(r => setTimeout(() => r(false), 250)),
    ]);
    assert.equal(settledFirst, true, 'Replaced tour Promise must resolve immediately');
    assert.equal(brainSettled, true);
    assert.equal(dom.document.querySelectorAll('#tour-tooltip').length, 1, 'Only the current tour tooltip may be mounted');
    assert.equal(oldTooltip.isConnected, false, 'Previous tooltip must be removed');
    assert.equal(galTooltip.isConnected, true);
    assert.equal(dom.document.body.classList.contains('tour-active'), true);
    assert.equal(dom.window.getWindowListenerCount('resize'), 1, 'Only the current tour halo resize listener should be active');

    // Late clicks on the detached old tooltip must not advance or clear the active Gallery tour
    oldTooltip.querySelector('[data-act="skip"]')?.click();
    oldTooltip.querySelector('[data-act="next"]')?.click();
    await new Promise(r => setTimeout(r, 30));
    assert.equal(galTooltip.isConnected, true, 'Stale tooltip click must not remove current tour tooltip');
    assert.equal(dom.document.body.classList.contains('tour-active'), true);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 1);

    // Skipping the current tour tears down cleanly
    clickTooltipAct(galTooltip, 'skip');
    assert.equal(await galleryRun, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
  } finally {
    restore();
  }
});

test('Escape dismisses active guided tour before underlying modal via shared escMenuStack and unregisters cleanly', async () => {
  const dom = createFakeDom();
  const restore = installDom(dom);
  const cleanups = [];
  try {
    buildChatAndModals(dom);
    const mod = await loadSlashCommands(dom);
    const baseStackDepth = _openMenuCount();

    let modalClosed = 0;
    cleanups.push(registerEscapeLayer(() => { modalClosed += 1; }));

    const runPromise = mod.handleSlashCommand('/tour-cookbook');
    await waitForTooltipText(dom, t => t.includes('Welcome to Cookbook'));
    assert.equal(_openMenuCount(), baseStackDepth + 2, 'Active tour must register above underlying modal');

    // First Escape dismisses only the guided tour, leaving the modal intact
    assert.equal(dismissTopEscapeLayer(), true);
    assert.equal(modalClosed, 0, 'First Escape must not dismiss the underlying modal');

    const settled = await Promise.race([
      runPromise.then(v => ({ settled: true, value: v })),
      new Promise(r => setTimeout(() => r({ settled: false }), 250)),
    ]);
    assert.equal(settled.settled, true, 'Escape dismissal must resolve the tour Promise');
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);

    // Second Escape reaches the underlying modal layer as usual
    assert.equal(dismissTopEscapeLayer(), true);
    assert.equal(modalClosed, 1);
    assert.equal(_openMenuCount(), baseStackDepth);

    // Skipping normally via button also unregisters the Escape layer cleanly
    const run2 = mod.handleSlashCommand('/tour-gallery');
    const tt2 = await waitForTooltipText(dom, t => t.includes('Welcome to Gallery'));
    assert.equal(_openMenuCount(), baseStackDepth + 1);
    clickTooltipAct(tt2, 'skip');
    assert.equal(await run2, true);
    assert.equal(_openMenuCount(), baseStackDepth);
  } finally {
    cleanups.forEach(fn => fn());
    restore();
  }
});

function installControlledTimers() {
  const prevSetTimeout = globalThis.setTimeout;
  const prevClearTimeout = globalThis.clearTimeout;
  let nextId = 1;
  const queue = new Map();

  globalThis.setTimeout = (fn, delay = 0) => {
    const id = nextId++;
    queue.set(id, { id, fn, delay });
    return id;
  };
  globalThis.clearTimeout = (id) => {
    queue.delete(id);
  };

  async function flushMicrotasks(turns = 8) {
    for (let i = 0; i < turns; i++) {
      await Promise.resolve();
    }
  }

  function fireNextTimer() {
    const entry = queue.values().next().value;
    if (!entry) return false;
    queue.delete(entry.id);
    entry.fn();
    return true;
  }

  async function runNextTimer() {
    const fired = fireNextTimer();
    await flushMicrotasks();
    return fired;
  }

  async function drainTimers(limit = 64) {
    let count = 0;
    while (count < limit && fireNextTimer()) {
      count += 1;
      await flushMicrotasks();
    }
    return count;
  }

  return {
    pendingCount: () => queue.size,
    flushMicrotasks,
    runNextTimer,
    drainTimers,
    restore() {
      globalThis.setTimeout = prevSetTimeout;
      globalThis.clearTimeout = prevClearTimeout;
    },
  };
}

function buildDeferredModalDom(dom) {
  const refs = buildChatAndModals(dom);
  // Replace click-to-open synchronously with controlled deferred modal open
  // so tests can deterministically advance or hold modal readiness.
  for (const id of ['tool-cookbook-btn', 'tool-theme-btn', 'rail-settings', 'tool-gallery-btn', 'tool-memory-btn']) {
    const btn = dom.document.getElementById(id);
    if (btn) btn.listeners.delete('click');
  }
  // Remove #tasks-modal so /tour-task-1 enters _openTasksForTour's polling wait
  refs.tasks.remove();
  const tasksOpener = addEl(dom.document.body, 'button', { id: 'tool-tasks-btn' });
  return { ...refs, tasksOpener };
}

test('cancellation while modal opening is pending settles all six migrated tours without mounting or registering Escape', async () => {
  const migratedCases = [
    { command: '/tour-cookbook', modalId: 'cookbook-modal', reveal: (dom) => dom.document.getElementById('cookbook-modal').classList.remove('hidden') },
    { command: '/tour-theme', modalId: 'theme-modal', reveal: (dom) => dom.document.getElementById('theme-modal').classList.remove('hidden') },
    { command: '/tour-settings', modalId: 'settings-modal', reveal: (dom) => dom.document.getElementById('settings-modal').classList.remove('hidden') },
    { command: '/tour-gallery', modalId: 'gallery-modal', reveal: (dom) => dom.document.getElementById('gallery-modal').classList.remove('hidden') },
    { command: '/tour-brain', modalId: 'memory-modal', reveal: (dom) => dom.document.getElementById('memory-modal').classList.remove('hidden') },
    {
      command: '/tour-task-1',
      modalId: 'tasks-modal',
      reveal: (dom) => {
        const tasks = addEl(dom.document.body, 'div', { id: 'tasks-modal', classes: ['modal'] });
        const content = addEl(tasks, 'div', { classes: ['modal-content'] });
        addEl(content, 'button', { id: 'tasks-pause-all-btn' });
        addEl(content, 'div', { classes: ['modal-body'] });
      },
    },
  ];

  for (const tc of migratedCases) {
    const dom = createFakeDom();
    const restoreDom = installDom(dom);
    const timers = installControlledTimers();
    try {
      const { chatHistory } = buildDeferredModalDom(dom);
      const mod = await loadSlashCommands(dom);
      const baseEscCount = _openMenuCount();

      let settled = false;
      const runPromise = mod.handleSlashCommand(tc.command).then(v => { settled = true; return v; });
      await timers.flushMicrotasks();

      // Still opening: ownership claimed, poll timer queued, but tooltip & Escape are NOT mounted yet
      assert.equal(settled, false, `${tc.command} must wait while modal is unopened`);
      assert.equal(timers.pendingCount(), 1, `${tc.command} must have a pending poll timer`);
      assert.equal(dom.document.getElementById('tour-tooltip'), null, `${tc.command} must not mount tooltip before modal is ready`);
      assert.equal(dom.document.body.classList.contains('tour-active'), false);
      assert.equal(_openMenuCount(), baseEscCount, `${tc.command} must not register Escape layer before mount`);

      // Cancel during startup wait
      globalThis.window.cancelActiveTour('cancel-during-open');
      await timers.flushMicrotasks();

      assert.equal(settled, true, `${tc.command} must settle immediately on cancelActiveTour during open`);
      assert.equal(timers.pendingCount(), 0, `${tc.command} must clear pending poll timer on cancel`);
      assert.equal(await runPromise, true);

      // Even if the modal subsequently finishes opening asynchronously, the cancelled run stays dead
      tc.reveal(dom);
      await timers.drainTimers();
      dom.flushRaf(3);

      assert.equal(dom.document.getElementById('tour-tooltip'), null);
      assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
      assert.equal(dom.document.body.classList.contains('tour-active'), false);
      assert.equal(_openMenuCount(), baseEscCount);
      assert.equal(chatHistory.children.length, 0, `${tc.command} must not emit openError after cancellation`);
    } finally {
      timers.restore();
      restoreDom();
    }
  }
});

test('two tour starts becoming ready in reverse order keep only the newer run mounted and isolated', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const { chatHistory, cookbook, gallery } = buildDeferredModalDom(dom);
    const mod = await loadSlashCommands(dom);
    const baseEscCount = _openMenuCount();

    // Start Tour A (/tour-cookbook); modal stays hidden while polling
    let settledA = false;
    const promiseA = mod.handleSlashCommand('/tour-cookbook').then(v => { settledA = true; return v; });
    await timers.flushMicrotasks();
    assert.equal(settledA, false);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(_openMenuCount(), baseEscCount);

    // Start Tour B (/tour-gallery) while Tour A is still waiting to open
    let settledB = false;
    const promiseB = mod.handleSlashCommand('/tour-gallery').then(v => { settledB = true; return v; });
    await timers.flushMicrotasks();

    // Tour A is immediately superseded and settles cleanly without mounting, registering Escape, or replying
    assert.equal(settledA, true, 'Superseded pending tour must settle immediately');
    assert.equal(await promiseA, true);
    assert.equal(chatHistory.children.length, 0, 'Superseded pending tour must not emit openError');
    assert.equal(_openMenuCount(), baseEscCount, 'Neither tour has mounted yet');

    // Tour B's modal becomes ready FIRST -> advance poll timer + step timer so Tour B mounts
    gallery.classList.remove('hidden');
    await timers.runNextTimer();
    await timers.runNextTimer();
    dom.flushRaf(2);

    const ttB = dom.document.getElementById('tour-tooltip');
    assert.ok(ttB, 'Newer tour must mount once its modal becomes ready');
    assert.ok(ttB.querySelector('.tour-text').innerHTML.includes('Welcome to Gallery'));
    assert.equal(_openMenuCount(), baseEscCount + 1, 'Only the active mounted tour registers an Escape layer');
    assert.equal(settledB, false);

    // Now Tour A's modal becomes ready AFTER Tour B is already mounted (reverse-order readiness)
    cookbook.classList.remove('hidden');
    await timers.drainTimers();
    dom.flushRaf(2);

    // Tour B remains completely intact and Tour A did not mount, switch tabs, or tear down Tour B
    assert.equal(dom.document.querySelectorAll('#tour-tooltip').length, 1);
    assert.equal(dom.document.getElementById('tour-tooltip'), ttB);
    assert.ok(ttB.querySelector('.tour-text').innerHTML.includes('Welcome to Gallery'));
    assert.equal(dom.document.body.classList.contains('tour-active'), true);
    assert.equal(_openMenuCount(), baseEscCount + 1);
    assert.equal(cookbook.querySelector('.cookbook-tab[data-backend="Search"]').clickCount, 0);

    // Dismissing Tour B via Escape cleans up Tour B and releases its Escape layer
    assert.equal(dismissTopEscapeLayer(), true);
    await timers.flushMicrotasks();
    assert.equal(settledB, true);
    assert.equal(await promiseB, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(_openMenuCount(), baseEscCount);
  } finally {
    timers.restore();
    restoreDom();
  }
});

test('failed modal opener preserves open-error reply for current run, releases ownership, and never disturbs a newer run', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const { chatHistory, gallery } = buildDeferredModalDom(dom);
    const mod = await loadSlashCommands(dom);
    const baseEscCount = _openMenuCount();

    // Case 1: current run fails to open after all 25 poll ticks
    let failedSettled = false;
    const failedRun = mod.handleSlashCommand('/tour-cookbook').then(v => { failedSettled = true; return v; });
    await timers.flushMicrotasks();
    const ticks = await timers.drainTimers(30);
    assert.equal(ticks, 25, 'Cookbook opener polls 25 times before reporting open error');
    assert.equal(failedSettled, true);
    assert.equal(await failedRun, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(_openMenuCount(), baseEscCount, 'Failed open must not leave an Escape layer registered');
    assert.equal(chatHistory.children.length, 1);
    assert.ok(chatHistory.children[0].textContent.includes(COOKBOOK_TOUR.openError));

    // Ownership was released: a subsequent valid tour mounts and dismisses cleanly
    gallery.classList.remove('hidden');
    const validRun = mod.handleSlashCommand('/tour-gallery');
    await timers.flushMicrotasks();
    await timers.drainTimers();
    dom.flushRaf(2);
    const tt = dom.document.getElementById('tour-tooltip');
    assert.ok(tt && tt.querySelector('.tour-text').innerHTML.includes('Welcome to Gallery'));
    assert.equal(_openMenuCount(), baseEscCount + 1);
    clickTooltipAct(tt, 'skip');
    await timers.flushMicrotasks();
    assert.equal(await validRun, true);
    assert.equal(_openMenuCount(), baseEscCount);
  } finally {
    timers.restore();
    restoreDom();
  }
});

test('Task 1 to Task 2 handoff and legacy overlay clearing work deterministically', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const { tasks } = buildChatAndModals(dom);
    const tasksContent = tasks.querySelector('.modal-content');
    addEl(tasksContent, 'button', { classes: ['tasks-tab'], attrs: { 'data-tab': 'new' } });
    addEl(tasksContent, 'input', { id: 'task-ai-input' });
    addEl(tasksContent, 'div', { classes: ['memory-item'], attrs: { 'data-idx': '0' } });
    addEl(tasksContent, 'button', { classes: ['tasks-tab'], attrs: { 'data-tab': 'tasks' } });

    // Seed stale untouched legacy tour DOM before starting a migrated tour
    dom.document.body.classList.add('tour-active');
    const legacyTooltip = addEl(dom.document.body, 'div', { id: 'tour-tooltip' });
    const legacyHalo = addEl(dom.document.body, 'div', { classes: ['tour-halo'] });

    const mod = await loadSlashCommands(dom);
    const baseEscCount = _openMenuCount();
    const taskRun = mod.handleSlashCommand('/tour-task-1');
    await timers.flushMicrotasks();
    await timers.runNextTimer();
    dom.flushRaf(2);

    assert.equal(legacyTooltip.isConnected, false, 'Starting a managed tour clears stale legacy tooltip');
    assert.equal(legacyHalo.isConnected, false, 'Starting a managed tour clears stale legacy halo');

    // Step through Task 1 (3 steps) to the centered continue prompt
    for (let i = 0; i < 3; i++) {
      const tt = dom.document.getElementById('tour-tooltip');
      assert.ok(tt);
      clickTooltipAct(tt, 'next');
      await timers.flushMicrotasks();
      if (i < 2) {
        await timers.runNextTimer();
        dom.flushRaf(2);
      }
    }
    dom.flushRaf(2);
    const promptTt = dom.document.getElementById('tour-tooltip');
    assert.ok(promptTt.querySelector('.tour-text').innerHTML.includes('Part 1 done'));

    // Click continue -> hands off cleanly into _cmdTourTask2
    clickTooltipAct(promptTt, 'continue');
    await timers.flushMicrotasks();
    await timers.runNextTimer();
    dom.flushRaf(2);

    const task2Tt = dom.document.getElementById('tour-tooltip');
    assert.ok(task2Tt, 'Task 2 must mount after continue handoff');
    assert.ok(task2Tt.querySelector('.tour-text').innerHTML.includes('creates scheduled prompts'));
    assert.equal(_openMenuCount(), baseEscCount + 1);

    // First Escape dismisses Task 2 cleanly
    assert.equal(dismissTopEscapeLayer(), true);
    await timers.flushMicrotasks();
    assert.equal(await taskRun, 'skipped');
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(_openMenuCount(), baseEscCount);
  } finally {
    timers.restore();
    restoreDom();
  }
});

// ── Research tour ──

function buildResearchDom(dom, { open = true } = {}) {
  const body = dom.document.body;
  const chatHistory = addEl(body, 'div', { id: 'chat-history' });
  const msg = addEl(body, 'textarea', { id: 'message' });
  const opener = addEl(body, 'button', { id: 'tool-research-btn' });
  let overlay = null;
  let settingsToggle = null;
  const mountOverlay = () => {
    overlay = addEl(body, 'div', { id: 'research-overlay' });
    addEl(overlay, 'div', { id: 'research-pane' });
    addEl(overlay, 'input', { id: 'research-query' });
    settingsToggle = addEl(overlay, 'button', { id: 'research-settings-toggle' });
    const settingsBody = addEl(overlay, 'div', { id: 'research-settings-body' });
    settingsBody.style.display = 'none';
    settingsToggle.addEventListener('click', () => {
      settingsBody.style.display = settingsBody.style.display === 'none' ? '' : 'none';
    });
    return overlay;
  };
  if (open) mountOverlay();
  return {
    chatHistory,
    msg,
    opener,
    mountOverlay,
    get overlay() { return overlay; },
    get settingsToggle() { return settingsToggle; },
  };
}

async function flushTour(dom, turns = 8) {
  for (let i = 0; i < turns; i++) await Promise.resolve();
  dom.flushRaf(2);
}

function tooltipText(dom) {
  return dom.document.getElementById('tour-tooltip')?.querySelector('.tour-text')?.innerHTML || '';
}

test('Research tour: external cancelActiveTour settles the run, removes the overlay, and detaches halo listeners', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const refs = buildResearchDom(dom);
    const mod = await loadSlashCommands(dom);

    let settled = false;
    const runPromise = mod.handleSlashCommand('/tour-research').then(v => { settled = true; return v; });
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('Welcome to Deep Research'));
    assert.equal(dom.window.getWindowListenerCount('resize'), 1);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 1);

    globalThis.window.cancelActiveTour('modal-opened');
    await flushTour(dom);

    assert.equal(settled, true, 'Research tour Promise must settle on cancelActiveTour()');
    assert.equal(await runPromise, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0, 'resize listeners must be detached');
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0, 'scroll listeners must be detached');
    assert.equal(refs.overlay.isConnected, true, 'Cancelling the tour must leave the Research overlay open');
    assert.equal(refs.chatHistory.children.length, 0, 'Cancelled tour must not emit its completion reply');
  } finally {
    timers.restore();
    restoreDom();
  }
});

test('Research tour: cancellation while the overlay is opening settles without mounting or an open error', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const refs = buildResearchDom(dom, { open: false });
    const mod = await loadSlashCommands(dom);
    const baseEscCount = _openMenuCount();

    let settled = false;
    const runPromise = mod.handleSlashCommand('/tour-research').then(v => { settled = true; return v; });
    await timers.flushMicrotasks();
    assert.equal(refs.opener.clickCount, 1);
    assert.equal(settled, false);
    assert.equal(timers.pendingCount(), 1, 'Overlay open wait must have one pending poll timer');

    globalThis.window.cancelActiveTour('cancel-during-open');
    await timers.flushMicrotasks();

    assert.equal(settled, true, 'Research tour must settle when cancelled during the open wait');
    assert.equal(timers.pendingCount(), 0, 'Cancelled open wait must not leave a poll timer');
    assert.equal(await runPromise, true);

    refs.mountOverlay();
    await timers.drainTimers();
    dom.flushRaf(3);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(_openMenuCount(), baseEscCount);
    assert.equal(refs.chatHistory.children.length, 0, 'Cancelled open wait must not emit the open error');
  } finally {
    timers.restore();
    restoreDom();
  }
});

test('Research tour: Escape dismisses the tour before the Research overlay and unregisters cleanly', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const cleanups = [];
  try {
    const refs = buildResearchDom(dom);
    const mod = await loadSlashCommands(dom);
    const baseStackDepth = _openMenuCount();

    let overlayClosed = 0;
    cleanups.push(registerEscapeLayer(() => { overlayClosed += 1; }));

    let settled = false;
    const runPromise = mod.handleSlashCommand('/tour-research').then(v => { settled = true; return v; });
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('Welcome to Deep Research'));
    assert.equal(_openMenuCount(), baseStackDepth + 2, 'Active Research tour must register above the overlay layer');

    assert.equal(dismissTopEscapeLayer(), true);
    await flushTour(dom);
    assert.equal(overlayClosed, 0, 'First Escape must not dismiss the Research overlay');
    assert.equal(settled, true, 'Escape dismissal must settle the Research tour Promise');
    assert.equal(await runPromise, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
    assert.equal(refs.overlay.isConnected, true);

    assert.equal(dismissTopEscapeLayer(), true);
    assert.equal(overlayClosed, 1, 'Second Escape reaches the underlying overlay layer');
    assert.equal(_openMenuCount(), baseStackDepth);
  } finally {
    cleanups.forEach(fn => fn());
    restoreDom();
  }
});

test('Research tour: preserves step order, Back, settings expansion, and completion reply', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  try {
    const refs = buildResearchDom(dom);
    refs.msg.value = '/tour-research';
    const mod = await loadSlashCommands(dom);
    const baseStackDepth = _openMenuCount();

    const runPromise = mod.handleSlashCommand('/tour-research');
    await flushTour(dom);
    assert.equal(refs.msg.value, '', 'Tour must clear the composer input');
    assert.equal(dom.document.body.classList.contains('tour-active'), true);
    let tt = dom.document.getElementById('tour-tooltip');
    assert.ok(tooltipText(dom).includes('Welcome to Deep Research'));
    assert.equal(tt.querySelector('[data-act="back"]').classList.contains('disabled'), true);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 1);

    clickTooltipAct(tt, 'next');
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('Type what you want to researched here'));
    clickTooltipAct(tt, 'back');
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('Welcome to Deep Research'));

    const expected = [
      'Type what you want to researched here',
      '<b>Rounds</b> is how long',
      'When a report finishes',
    ];
    for (const fragment of expected) {
      clickTooltipAct(tt, 'next');
      await flushTour(dom);
      assert.ok(tooltipText(dom).includes(fragment), `Expected step text containing ${fragment}`);
      assert.equal(dom.document.querySelectorAll('.tour-halo').length, 1, 'Exactly one halo per step');
    }
    assert.equal(refs.settingsToggle.clickCount, 1, 'Rounds step must expand collapsed research settings once');
    tt = dom.document.getElementById('tour-tooltip');
    assert.equal(tt.querySelector('[data-act="skip"]').innerHTML, 'done');

    clickTooltipAct(tt, 'next');
    await flushTour(dom);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
    assert.equal(_openMenuCount(), baseStackDepth);

    assert.equal(await runPromise, true);
    const reply = refs.chatHistory.children[refs.chatHistory.children.length - 1];
    const replyBody = reply.querySelector('.body');
    assert.ok(replyBody.textContent.startsWith('That’s Deep Research'));
    const libLink = replyBody.children.find(ch => ch.tagName === 'BUTTON');
    assert.ok(libLink, 'Completion reply must include the Library link');
    assert.equal(libLink.textContent, 'Library');
  } finally {
    restoreDom();
  }
});

// ── Compare tour ──

function buildCompareDom(dom) {
  const body = dom.document.body;
  const chatHistory = addEl(body, 'div', { id: 'chat-history' });
  addEl(body, 'textarea', { id: 'message' });
  const overlay = addEl(body, 'div', { id: 'compare-model-overlay' });
  addEl(overlay, 'div', { classes: ['modal-body'] });
  addEl(overlay, 'div', { classes: ['compare-blind-toggle'] });
  addEl(overlay, 'div', { classes: ['compare-parallel-toggle'] });
  addEl(overlay, 'div', { classes: ['compare-dice-toggle'] });
  addEl(overlay, 'button', { classes: ['research-start-btn'] });
  const showPanes = () => {
    overlay.remove();
    addEl(body, 'button', { id: 'compare-add-btn' });
    addEl(body, 'button', { id: 'compare-shuffle-btn' });
    addEl(body, 'button', { id: 'cmp-eval-btn' });
    addEl(body, 'button', { id: 'compare-check-btn' });
  };
  return { chatHistory, overlay, showPanes };
}

async function walkComparePhaseOne(dom) {
  const expected = ['Pick what type of test', '<b>Blind Mode</b>', '<b>Parallel</b>', '<b>Shuffle</b> picks'];
  for (const fragment of expected) {
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes(fragment), `Expected Compare step text containing ${fragment}`);
    clickTooltipAct(dom.document.getElementById('tour-tooltip'), 'next');
  }
  await flushTour(dom);
  assert.ok(tooltipText(dom).includes('Click <b>Start</b> when ready'));
}

test('Compare tour: skipping during the Start wait stops the compare panes poll', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const refs = buildCompareDom(dom);
    const mod = await loadSlashCommands(dom);

    let settled = false;
    const runPromise = mod.handleSlashCommand('/tour-compare').then(v => { settled = true; return v; });
    await walkComparePhaseOne(dom);
    assert.equal(timers.pendingCount(), 1, 'Start wait polls for the compare panes');

    clickTooltipAct(dom.document.getElementById('tour-tooltip'), 'skip');
    await timers.flushMicrotasks();

    assert.equal(settled, true, 'Skip during the Start wait must end the tour');
    assert.equal(await runPromise, true);
    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
    assert.equal(timers.pendingCount(), 0, 'Skip must cancel the pending compare panes poll');

    // Even if a stale callback ran, the poll must not re-arm.
    await timers.drainTimers();
    assert.equal(timers.pendingCount(), 0);
    refs.showPanes();
    await timers.drainTimers();
    dom.flushRaf(3);
    assert.equal(dom.document.getElementById('tour-tooltip'), null, 'Skipped tour must not resume when panes appear');
    assert.equal(refs.chatHistory.children.length, 0);
  } finally {
    timers.restore();
    restoreDom();
  }
});

test('Compare tour: Start wait advances to the compare panes and completes once they appear', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const refs = buildCompareDom(dom);
    const mod = await loadSlashCommands(dom);

    const runPromise = mod.handleSlashCommand('/tour-compare');
    await walkComparePhaseOne(dom);
    assert.equal(timers.pendingCount(), 1);

    // Panes not ready yet: the poll keeps waiting.
    await timers.runNextTimer();
    assert.equal(timers.pendingCount(), 1);
    assert.ok(tooltipText(dom).includes('Click <b>Start</b> when ready'));

    // Panes appear: the poll resolves, then the 300ms breather runs.
    refs.showPanes();
    await timers.runNextTimer();
    assert.equal(timers.pendingCount(), 1, 'Only the post-wait breather is pending once panes appear');
    await timers.runNextTimer();
    dom.flushRaf(2);
    assert.equal(timers.pendingCount(), 0, 'Poll must not re-arm after the panes appear');

    const tt = dom.document.getElementById('tour-tooltip');
    assert.ok(tooltipText(dom).includes('Add more <b>Models</b>'));
    assert.equal(tt.querySelector('[data-act="back"]').classList.contains('disabled'), true);
    clickTooltipAct(tt, 'next');
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('<b>Shuffle</b> to randomize'));
    clickTooltipAct(tt, 'next');
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('curated <b>comparison prompts</b>'));
    assert.equal(tt.querySelector('[data-act="skip"]').innerHTML, 'done');
    clickTooltipAct(tt, 'next');
    await flushTour(dom);

    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
    assert.equal(await runPromise, true);
    const reply = refs.chatHistory.children[refs.chatHistory.children.length - 1];
    assert.ok(reply.querySelector('.body').textContent.startsWith('That’s it, you’ll figure out the rest!'));
  } finally {
    timers.restore();
    restoreDom();
  }
});

// ── Library tour ──

test('Library tour: Back on the first editor step stays there, and forward navigation completes', async () => {
  const dom = createFakeDom();
  const restoreDom = installDom(dom);
  const timers = installControlledTimers();
  try {
    const body = dom.document.body;
    const chatHistory = addEl(body, 'div', { id: 'chat-history' });
    addEl(body, 'textarea', { id: 'message' });
    const lib = addEl(body, 'div', { id: 'doclib-modal' });
    addEl(lib, 'div', { classes: ['doclib-modal-content'] });
    addEl(lib, 'button', { id: 'doclib-create-btn' });
    const grid = addEl(lib, 'div', { id: 'doclib-grid' });
    addEl(grid, 'div', { classes: ['doclib-card'] });
    const close = addEl(lib, 'button', { id: 'doclib-close' });
    close.addEventListener('click', () => lib.remove());

    const fetchCalls = [];
    globalThis.fetch = async (url) => {
      fetchCalls.push(String(url));
      return { ok: true, json: async () => ({ documents: [{ id: 'doc-1' }] }) };
    };
    const loaded = [];
    dom.window.documentModule = {
      loadDocument: async (id) => {
        loaded.push(id);
        const pane = addEl(body, 'div', { id: 'doc-editor-pane' });
        addEl(pane, 'div', { id: 'doc-tab-bar' });
        addEl(pane, 'select', { id: 'doc-language-select' });
        addEl(pane, 'textarea', { id: 'doc-editor-textarea' });
      },
    };

    const mod = await loadSlashCommands(dom);
    const runPromise = mod.handleSlashCommand('/tour-library');

    // Library phase: first step Back stays disabled, then walk forward.
    await flushTour(dom);
    let tt = dom.document.getElementById('tour-tooltip');
    assert.ok(tooltipText(dom).includes('Welcome to Library'));
    assert.equal(tt.querySelector('[data-act="back"]').classList.contains('disabled'), true);
    for (const fragment of ['<b>Create</b> a fresh blank document', 'Each card is a saved document']) {
      clickTooltipAct(tt, 'next');
      await flushTour(dom);
      assert.ok(tooltipText(dom).includes(fragment), `Expected Library step text containing ${fragment}`);
    }
    clickTooltipAct(tt, 'next');
    await timers.flushMicrotasks(32);
    assert.ok(fetchCalls.includes('/api/documents/library?limit=1&sort=recent'));
    assert.equal(lib.isConnected, false, 'Library closes before the editor phase');

    // 200ms hand-off before loading the most recent document.
    await timers.runNextTimer();
    await timers.flushMicrotasks(32);
    dom.flushRaf(2);
    assert.deepEqual(loaded, ['doc-1']);

    // First editor step: Back is disabled and does not advance.
    tt = dom.document.getElementById('tour-tooltip');
    assert.ok(tooltipText(dom).includes('This is your document editor'));
    assert.equal(tt.querySelector('[data-act="back"]').classList.contains('disabled'), true,
      'Back must be disabled on the first editor step');
    clickTooltipAct(tt, 'back');
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('This is your document editor'),
      'Back on the first editor step must not advance to the next editor step');
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 1);

    // Back from the second editor step returns to the first.
    clickTooltipAct(tt, 'next');
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('Just tell your model'));
    assert.equal(tt.querySelector('[data-act="back"]').classList.contains('disabled'), false);
    clickTooltipAct(tt, 'back');
    await flushTour(dom);
    assert.ok(tooltipText(dom).includes('This is your document editor'));

    // Forward navigation completes the editor phase in order.
    const editorFragments = [
      'Just tell your model',
      'Multiple docs as <b>tabs</b>',
      'Switch the <b>document type</b>',
      'Ask the LLM to <i>draft</i>',
    ];
    for (const fragment of editorFragments) {
      clickTooltipAct(tt, 'next');
      await flushTour(dom);
      assert.ok(tooltipText(dom).includes(fragment), `Expected editor step text containing ${fragment}`);
    }
    assert.equal(tt.querySelector('[data-act="skip"]').innerHTML, 'done');
    clickTooltipAct(tt, 'next');
    await flushTour(dom);

    assert.equal(dom.document.getElementById('tour-tooltip'), null);
    assert.equal(dom.document.querySelectorAll('.tour-halo').length, 0);
    assert.equal(dom.document.body.classList.contains('tour-active'), false);
    assert.equal(dom.window.getWindowListenerCount('resize'), 0);
    assert.equal(dom.window.getWindowListenerCount('scroll'), 0);
    assert.equal(await runPromise, true);
    const reply = chatHistory.children[chatHistory.children.length - 1];
    assert.equal(reply.querySelector('.body').textContent, 'All yours — write away!');
  } finally {
    timers.restore();
    restoreDom();
  }
});
