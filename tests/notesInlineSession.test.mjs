import test from 'node:test';
import assert from 'node:assert/strict';
import { createNoteSession } from '../frontend/src/features/notes/application/noteSession.js';
import { createNotesPersistence } from '../frontend/src/features/notes/infrastructure/storage.js';
import { createQuickAdd } from '../frontend/src/features/notes/ui/quickAdd.js';

function makeDom() {
  const listeners = new Map();
  const makeEl = (tag = 'div') => {
    const el = {
      tagName: tag.toUpperCase(),
      className: '',
      dataset: {},
      style: { setProperty() {} },
      attributes: {},
      children: [],
      parentNode: null,
      hidden: false,
      disabled: false,
      readOnly: false,
      value: '',
      textContent: '',
      scrollHeight: 200,
      isConnected: true,
      _listeners: new Map(),
      classList: {
        _set: new Set(),
        add(...c) { c.forEach(x => this._set.add(x)); },
        remove(...c) { c.forEach(x => this._set.delete(x)); },
        toggle(c, force) {
          if (force === undefined) { if (this._set.has(c)) this._set.delete(c); else this._set.add(c); }
          else if (force) this._set.add(c); else this._set.delete(c);
        },
        contains(c) { return this._set.has(c); },
      },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return this.attributes[k] ?? null; },
      removeAttribute(k) { delete this.attributes[k]; },
      addEventListener(type, fn) {
        if (!this._listeners.has(type)) this._listeners.set(type, []);
        this._listeners.get(type).push(fn);
      },
      removeEventListener(type, fn) {
        const list = this._listeners.get(type) || [];
        const idx = list.indexOf(fn);
        if (idx >= 0) list.splice(idx, 1);
      },
      dispatch(type, event = {}) {
        const ev = { preventDefault() {}, stopPropagation() {}, target: this, ...event };
        for (const fn of (this._listeners.get(type) || [])) fn(ev);
      },
      appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
      prepend(child) { child.parentNode = this; this.children.unshift(child); return child; },
      insertBefore(child, ref) {
        child.parentNode = this;
        const idx = this.children.indexOf(ref);
        if (idx >= 0) this.children.splice(idx, 0, child);
        else this.children.push(child);
        return child;
      },
      replaceChildren(...nodes) { this.children = []; nodes.forEach(n => this.appendChild(n)); },
      replaceWith(other) {
        if (!this.parentNode) return;
        const idx = this.parentNode.children.indexOf(this);
        if (idx >= 0) this.parentNode.children.splice(idx, 1, other);
        other.parentNode = this.parentNode;
        this.parentNode = null;
        this.isConnected = false;
      },
      remove() {
        if (this.parentNode) {
          const idx = this.parentNode.children.indexOf(this);
          if (idx >= 0) this.parentNode.children.splice(idx, 1);
        }
        this.parentNode = null;
        this.isConnected = false;
      },
      closest() { return null; },
      focus() {},
      setSelectionRange() {},
      click() { this.dispatch('click'); },
    };
    return el;
  };

  const makeFormParts = (form) => {
    const map = new Map();
    const register = (sel, tag = 'div') => {
      const node = makeEl(tag);
      node.parentNode = form;
      map.set(sel, node);
      return node;
    };
    register('.note-form-title', 'input');
    const bodyEl = register('.note-form-body', 'div');
    register('.note-form-save', 'button');
    register('.note-form-cancel', 'button');
    register('.note-form-close-mobile', 'button');
    const attachRow = register('.note-form-attach-row', 'div');
    const imgAddBtn = makeEl('button');
    attachRow.querySelector = (s) => (s === '[data-add="image"]' ? imgAddBtn : null);
    register('.note-form-attachments', 'div');
    register('.note-attach-input[data-kind="image"]', 'input');
    const seg = register('.note-form-type-seg', 'div');
    seg.querySelectorAll = () => [];
    register('.note-form-remind-btn', 'button');
    register('.note-form-due', 'input');
    register('.note-form-repeat', 'input');
    register('.note-form-pin-toggle', 'button');
    register('.note-form-archive-toggle', 'button');
    register('.note-form-more-btn', 'button');
    const moreMenu = register('.note-form-more-menu', 'div');
    moreMenu.hidden = true;
    moreMenu.contains = () => false;
    const moreItems = {
      '[data-act="attach-image"]': makeEl('button'),
      '[data-act="duplicate"]': makeEl('button'),
      '[data-act="delete"]': makeEl('button'),
    };
    moreMenu.querySelector = (s) => moreItems[s] || null;
    moreMenu.querySelectorAll = () => [];
    register('.note-form-image-wrap', 'div');
    register('.note-form-image', 'img');
    register('.note-form-image-rm', 'button');
    register('.note-form-color-row', 'div');
    register('.note-form-color-btn', 'button');

    form.querySelector = (sel) => {
      if (map.has(sel)) return map.get(sel);
      if (sel === '.note-form-content') return bodyEl.children.find(c => c.className === 'note-form-content') || null;
      if (sel === '.note-form-conflict') return form.children.find(c => c.className === 'note-form-conflict') || null;
      return null;
    };
    form.querySelectorAll = () => [];
    bodyEl.querySelector = (sel) => {
      if (sel === '.note-form-content') return bodyEl.children.find(c => c.className === 'note-form-content') || null;
      return null;
    };
    bodyEl.querySelectorAll = () => [];
  };

  const paneBody = makeEl('div');
  paneBody.className = 'notes-pane-body';
  paneBody.querySelectorAll = (sel) => {
    if (sel === '.note-form.note-form-new') return paneBody.children.filter(c => c.className.includes('note-form-new'));
    if (sel === '.note-card') return paneBody.children.filter(c => c.className.includes('note-card'));
    return [];
  };

  const doc = {
    body: makeEl('body'),
    getElementById: () => null,
    querySelector: (sel) => (sel.includes('notes-pane-body') ? paneBody : null),
    createElement: (tag) => {
      const el = makeEl(tag);
      let _innerHTML = '';
      Object.defineProperty(el, 'innerHTML', {
        get: () => _innerHTML,
        set: (v) => {
          _innerHTML = v;
          if (el.className === 'note-form note-form-new') makeFormParts(el);
          if (el.className === 'note-form-conflict') {
            const reloadBtn = makeEl('button');
            const keepBtn = makeEl('button');
            el.querySelector = (s) => (s.includes('reload') ? reloadBtn : s.includes('keep') ? keepBtn : null);
          }
        },
      });
      return el;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type) || [];
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
  };
  return { doc, paneBody };
}

function makeStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
  };
}

test('inline note editor: open -> Escape -> changed elsewhere -> reopen shows newer text and saving keeps it', async () => {
  const { doc } = makeDom();
  const storage = makeStorage();
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origRaf = globalThis.requestAnimationFrame;
  const origStorage = globalThis.localStorage;
  globalThis.document = doc;
  globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
  globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
  globalThis.localStorage = storage;

  try {
    const persistence = createNotesPersistence({ storage });
    const clock = { now: () => 1000 };
    const scheduler = { setTimeout: () => null, clearTimeout: () => {} };
    let serverNote = {
      id: 'n1',
      title: 'Meeting',
      content: 'Original text',
      note_type: 'note',
      updated_at: '2026-12-31T10:00:00Z',
      body_revision: 'rev-1',
    };
    const patches = [];
    const api = {
      getNote: async () => ({ ...serverNote }),
      saveNote: async (body) => ({ ...serverNote, ...body }),
      patchNote: async (id, body) => {
        patches.push({ id, body });
        if (body.body_revision && body.body_revision !== serverNote.body_revision) {
          const err = new Error('Conflict');
          err.status = 409;
          err.body = { detail: { note: { ...serverNote } } };
          throw err;
        }
        serverNote = {
          ...serverNote,
          ...body,
          updated_at: '2026-12-31T10:05:00Z',
          body_revision: 'rev-3',
        };
        return { ...serverNote };
      },
    };

    const quickAdd = createQuickAdd({
      openPanel() {},
      state: { open: true, notes: [serverNote] },
      canEditNote: () => true,
      createSession: (opts) => createNoteSession({ api, persistence, scheduler, clock, delay: 86400000, ...opts }),
      onNoteSaved: (n) => { serverNote = n; },
    });

    // 1. Open note and press Escape without saving
    const form1 = quickAdd._openInlineForm('note', '', { ...serverNote });
    assert.equal(form1.querySelector('.note-form-content').value, 'Original text');
    form1.dispatch('keydown', { key: 'Escape' });

    // 2. Note changes somewhere else (newer revision)
    serverNote = {
      ...serverNote,
      content: 'Newer text from another device',
      updated_at: '2026-12-31T10:02:00Z',
      body_revision: 'rev-2',
    };

    // 3. Reopen note -> newer text shows
    const form2 = quickAdd._openInlineForm('note', '', { ...serverNote });
    assert.equal(form2.querySelector('.note-form-content').value, 'Newer text from another device');

    // 4. Click Save -> keeps newer text without overwriting
    form2.querySelector('.note-form-save').click();
    await new Promise(r => setTimeout(r, 10));
    assert.equal(serverNote.content, 'Newer text from another device');
    assert.equal(patches.length, 0);
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.requestAnimationFrame = origRaf;
    globalThis.localStorage = origStorage;
  }
});

test('inline note editor: stale local draft after Escape does not overwrite newer server copy', async () => {
  const { doc } = makeDom();
  const storage = makeStorage();
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origRaf = globalThis.requestAnimationFrame;
  const origStorage = globalThis.localStorage;
  globalThis.document = doc;
  globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
  globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
  globalThis.localStorage = storage;

  try {
    const persistence = createNotesPersistence({ storage });
    const clock = { now: () => 2000 };
    const scheduler = { setTimeout: () => null, clearTimeout: () => {} };
    let serverNote = {
      id: 'n2',
      title: 'Draft Test',
      content: 'V1',
      note_type: 'note',
      updated_at: '2026-12-31T10:00:00Z',
      body_revision: 'rev-1',
    };
    const patches = [];
    const api = {
      getNote: async () => ({ ...serverNote }),
      saveNote: async (body) => ({ ...serverNote, ...body }),
      patchNote: async (id, body) => { patches.push({ id, body }); return { ...serverNote, ...body }; },
    };

    const quickAdd = createQuickAdd({
      openPanel() {},
      state: { open: true, notes: [serverNote] },
      canEditNote: () => true,
      createSession: (opts) => createNoteSession({ api, persistence, scheduler, clock, delay: 86400000, ...opts }),
    });

    // Open note, type unsaved edit, press Escape
    const form1 = quickAdd._openInlineForm('note', '', { ...serverNote });
    const ta1 = form1.querySelector('.note-form-content');
    ta1.value = 'Unsaved local edit';
    ta1.dispatch('input');
    form1.dispatch('input');
    form1.dispatch('keydown', { key: 'Escape' });

    // Changed somewhere else
    serverNote = {
      ...serverNote,
      content: 'V2 from collaborator',
      updated_at: '2026-12-31T10:03:00Z',
      body_revision: 'rev-2',
    };

    // Reopen -> newer text shows (stale draft discarded, not applied over V2)
    const form2 = quickAdd._openInlineForm('note', '', { ...serverNote });
    assert.equal(form2.querySelector('.note-form-content').value, 'V2 from collaborator');

    // Save keeps V2
    form2.querySelector('.note-form-save').click();
    await new Promise(r => setTimeout(r, 10));
    assert.equal(serverNote.content, 'V2 from collaborator');
    assert.equal(patches.length, 0);
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.requestAnimationFrame = origRaf;
    globalThis.localStorage = origStorage;
  }
});

test('inline note editor: 409 conflict on save shows conflict banner and Reload adopts server copy', async () => {
  const { doc } = makeDom();
  const storage = makeStorage();
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origRaf = globalThis.requestAnimationFrame;
  const origStorage = globalThis.localStorage;
  globalThis.document = doc;
  globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
  globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
  globalThis.localStorage = storage;

  try {
    const persistence = createNotesPersistence({ storage });
    const clock = { now: () => 3000 };
    const scheduler = { setTimeout: () => null, clearTimeout: () => {} };
    let serverNote = {
      id: 'n3',
      title: 'Conflict Test',
      content: 'V1',
      note_type: 'note',
      updated_at: '2026-12-31T10:00:00Z',
      body_revision: 'rev-1',
    };
    const api = {
      getNote: async () => ({ ...serverNote }),
      saveNote: async (body) => ({ ...serverNote, ...body }),
      patchNote: async (id, body) => {
        if (body.body_revision !== serverNote.body_revision) {
          const err = new Error('Conflict');
          err.status = 409;
          err.body = { detail: { note: { ...serverNote } } };
          throw err;
        }
        return { ...serverNote, ...body, body_revision: 'rev-3' };
      },
    };

    const quickAdd = createQuickAdd({
      openPanel() {},
      state: { open: true, notes: [serverNote] },
      canEditNote: () => true,
      createSession: (opts) => createNoteSession({ api, persistence, scheduler, clock, delay: 86400000, ...opts }),
    });

    const form = quickAdd._openInlineForm('note', '', { ...serverNote });
    const ta = form.querySelector('.note-form-content');
    ta.value = 'Local change';
    ta.dispatch('input');
    form.dispatch('input');

    // Someone else updates before Save
    serverNote = { ...serverNote, content: 'Remote change', updated_at: '2026-12-31T10:04:00Z', body_revision: 'rev-2' };

    form.querySelector('.note-form-save').click();
    await new Promise(r => setTimeout(r, 20));
    const banner = form.querySelector('.note-form-conflict');
    assert.ok(banner, 'conflict banner should render on 409');

    banner.querySelector('.note-form-conflict-reload').click();
    await new Promise(r => setTimeout(r, 20));
    assert.equal(form.querySelector('.note-form-content').value, 'Remote change');
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.requestAnimationFrame = origRaf;
    globalThis.localStorage = origStorage;
  }
});

test('background refresh guard and in-place card render preserve open inline form', async () => {
  const { readFile } = await import('node:fs/promises');
  const indexSrc = await readFile(new URL('../frontend/src/features/notes/index.js', import.meta.url), 'utf8');
  assert.ok(indexSrc.includes('.note-form.note-form-new'), 'background refresh must skip when inline form is open');
  assert.ok(indexSrc.includes('textarea:focus'), 'background refresh must skip while textarea is focused');

  const { createCardRendering } = await import('../frontend/src/features/notes/ui/cardRendering.js');
  const origDoc = globalThis.document;
  try {
    const inlineForm = { className: 'note-form note-form-new' };
    const card2 = {
      dataset: { noteId: 'n2' },
      classList: { contains: () => false },
      replacedWith: null,
      replaceWith(next) { this.replacedWith = next; },
    };
    const body = {
      querySelector: (sel) => (sel === '.note-form.note-form-new' ? inlineForm : null),
      querySelectorAll: (sel) => (sel === '.note-card[data-note-id]' ? [card2] : []),
    };
    globalThis.document = {
      querySelector: (sel) => (sel === '#notes-pane .notes-pane-body' ? body : null),
      createElement: () => ({
        _html: '',
        set innerHTML(v) { this._html = v; this.firstElementChild = { html: v }; },
        get innerHTML() { return this._html; },
      }),
    };
    const cr = createCardRendering({
      COLORS: [], COLOR_HEX: {}, _agentTagHtml: () => '', _animateReflow() {}, _applyMasonry() {},
      _bindCardEvents() {}, _captureCardPositions: () => new Map(), _customColorStyle: () => '',
      _dotBg: () => '', _dotIsActive: () => false, _esc: s => String(s || ''),
      _formatDueDate: () => '', _formatReminderTag: () => '', _hasActiveReminder: () => false,
      _isBgImage: () => false, _isDueOverdue: () => false, _isNotesMobileMode: () => false,
      _layoutCard() {}, _linkify: s => s, _loadActiveHighlights: () => new Set(),
      _renderLabelsInto() {}, _renderNoteMarkdown: s => s, _renderQuickAdd() {},
      _sortedVisibleNotes: () => [
        { id: 'n1', title: 'Editing', content: 'Draft', note_type: 'note', is_owner: true },
        { id: 'n2', title: 'Other', content: 'Updated elsewhere', note_type: 'note', is_owner: true },
      ],
      _updateRailBadge() {}, _wireTodayView() {}, _wireCards() {},
      state: { activeFilter: 'all', notes: [], selectedIds: new Set() },
      uiModule: { emptyStateIcon: () => '' },
    });
    const keptInPlace = cr._renderCardsInPlace(['n1', 'n2']);
    assert.equal(keptInPlace, true, 'must not fall back to full grid redraw while inline form is open');
    assert.ok(card2.replacedWith, 'other changed cards still update in place');
  } finally {
    globalThis.document = origDoc;
  }
});
