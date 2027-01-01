// frontend/src/features/documents/ui/library/archiveView.js
/**
 * Document Library: Archive tab controller.
 * Displays archived chats, documents, and research reports together with
 * type filters, search, sort, inline previews, and composite-key bulk actions.
 */

import spinnerModule from '/static/js/spinner.js';
import { bindExpandedCardDismiss, unbindExpandedCardDismiss } from '/static/js/escMenuStack.js';
import {
  appendInlineLoadMore,
  attachLongPressMenu,
  formatArchiveRelativeTime,
  setLibraryCountChipContent,
  showLibDropdown,
} from './cardMenus.js';

export function createArchiveView(deps) {
  const {
    getApiBase,
    esc,
    uiModule,
    sessionModule,
    maybeCascadeGrid,
    toggleChatPreview,
    toggleResearchPreview,
    copyChatById,
    importDocument,
    pageSize = 20,
  } = deps;

  let _arcSessions = [];
  let _arcDocs = [];
  let _arcResearch = [];
  let _arcSearch = '';
  let _arcSort = 'recent';
  let _arcSelectMode = false;
  let _arcModelFilter = '';
  let _arcTypeFilter = '';
  let _arcVisibleLimit = pageSize;
  const _arcSelected = new Set();

  function _apiBase() {
    return typeof getApiBase === 'function' ? getApiBase() : '';
  }

  function _sessionMod() {
    return window.sessionModule || sessionModule;
  }

  function _notifySessionDeleted(id) {
    if (!id) return;
    const sm = _sessionMod();
    if (typeof sm?.notifySessionDeleted === 'function') {
      sm.notifySessionDeleted(id);
      return;
    }
    const sid = String(id);
    try {
      const raw = localStorage.getItem('odysseus-inline-compares-v1');
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          let changed = false;
          for (const [key, entry] of Object.entries(parsed)) {
            if ((entry && String(entry.sessionId) === sid) || key.startsWith(`${sid}::`)) {
              delete parsed[key];
              changed = true;
            }
          }
          if (changed) {
            if (Object.keys(parsed).length === 0) localStorage.removeItem('odysseus-inline-compares-v1');
            else localStorage.setItem('odysseus-inline-compares-v1', JSON.stringify(parsed));
          }
        }
      }
    } catch (_) {}
    try {
      const key = 'odysseus-inline-compare-signal';
      localStorage.setItem(key, JSON.stringify({
        type: 'session-deleted',
        sessionId: sid,
        ts: Date.now(),
        nonce: Math.random().toString(36).slice(2),
      }));
      localStorage.removeItem(key);
    } catch (_) {}
    if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
      window.dispatchEvent(new CustomEvent('odysseus:session-deleted', { detail: { sessionId: sid } }));
    }
  }

  async function _confirm(message, options) {
    const fn = window.styledConfirm || uiModule?.styledConfirm;
    if (fn) return await fn(message, options);
    return window.confirm(message);
  }

  function _updateArcCount() {
    const el = document.getElementById('doclib-arc-selected-count');
    if (el) el.textContent = _arcSelected.size + ' Selected';
  }

  function load() {
    const grid = document.getElementById('doclib-arc-grid');
    if (!grid) return;
    grid.innerHTML = '';
    grid.appendChild(spinnerModule.createLoadingRow('Loading…'));
    Promise.all([
      fetch(_apiBase() + '/api/sessions/archived?limit=100&sort=recent', { credentials: 'same-origin' }).then(r => r.json()).catch(() => ({})),
      fetch(_apiBase() + '/api/documents/library?archived=true&limit=50', { credentials: 'same-origin' }).then(r => r.json()).catch(() => ({})),
      fetch('/api/research/library?archived=true', { credentials: 'same-origin' }).then(r => r.json()).catch(() => ({})),
    ]).then(([s, d, r]) => {
      _arcSessions = (s.sessions || []).map(x => ({ ...x, archived: true }));
      _arcDocs = d.documents || [];
      _arcResearch = (r.research || []).map(x => ({ ...x, archived: true }));
      renderGrid();
      renderChips();
    }).catch(() => { grid.innerHTML = '<div class="doclib-empty">Failed to load</div>'; });
  }

  async function toggleArcDocPreview(card, d) {
    const preview = card.querySelector('.doclib-chat-preview');
    if (!preview) return;
    const grid = card.closest('.doclib-grid');
    if (grid) {
      grid.querySelectorAll('.doclib-card-expanded').forEach(c => {
        if (c !== card) {
          unbindExpandedCardDismiss(c);
          c.classList.remove('doclib-card-expanded');
          const p = c.querySelector('.doclib-chat-preview');
          if (p) { p.style.display = 'none'; p.innerHTML = ''; }
        }
      });
    }
    if (card.classList.contains('doclib-card-expanded')) {
      unbindExpandedCardDismiss(card);
      card.classList.remove('doclib-card-expanded');
      preview.style.display = 'none';
      preview.innerHTML = '';
      return;
    }
    card.classList.add('doclib-card-expanded');
    bindExpandedCardDismiss(card, () => {
      unbindExpandedCardDismiss(card);
      card.classList.remove('doclib-card-expanded');
      preview.style.display = 'none';
      preview.innerHTML = '';
    });
    preview.style.display = 'block';
    preview.innerHTML = '<div style="opacity:0.4;font-size:11px;padding:8px 4px;">Loading…</div>';
    try {
      const res = await fetch(`${_apiBase()}/api/document/${d.id}`, { credentials: 'same-origin' });
      if (!res.ok) throw new Error('failed');
      const full = await res.json();
      const content = (full.current_content || '').slice(0, 20000);
      const pre = document.createElement('pre');
      pre.style.cssText = 'white-space:pre-wrap;word-break:break-word;font-size:11px;margin:6px 4px;max-height:50vh;overflow:auto;';
      pre.textContent = content || '(empty document)';
      preview.innerHTML = '';
      preview.appendChild(pre);

      const actions = document.createElement('div');
      actions.className = 'doclib-chat-preview-actions';
      actions.innerHTML =
        '<button class="doclib-chat-delete-btn"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>Delete</button>' +
        '<button class="doclib-chat-restore-btn"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 14 4 9 9 4"/><path d="M4 9h11a5 5 0 0 1 5 5v0a5 5 0 0 1-5 5H9"/></svg>Restore</button>' +
        '<button class="doclib-chat-open-btn"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 5l7 7-7 7"/></svg>Open</button>';
      actions.querySelector('.doclib-chat-delete-btn').addEventListener('click', async (ev) => {
        ev.stopPropagation();
        if (!await _confirm('Delete this document?', { confirmText: 'Delete', danger: true })) return;
        await fetch(`${_apiBase()}/api/document/${d.id}`, { method: 'DELETE', credentials: 'same-origin' });
        load();
      });
      actions.querySelector('.doclib-chat-restore-btn').addEventListener('click', async (ev) => {
        ev.stopPropagation();
        await fetch(`${_apiBase()}/api/document/${d.id}/archive?archived=false`, { method: 'POST', credentials: 'same-origin' });
        load();
      });
      actions.querySelector('.doclib-chat-open-btn').addEventListener('click', (ev) => {
        ev.stopPropagation();
        importDocument(d);
      });
      preview.appendChild(actions);
    } catch {
      preview.innerHTML = '<div style="opacity:0.4;font-size:11px;padding:8px 4px;">Failed to load preview</div>';
    }
  }

  function renderGrid() {
    const grid = document.getElementById('doclib-arc-grid');
    if (!grid) return;
    const asb = document.getElementById('doclib-arc-select-btn');
    if (asb) {
      asb.classList.toggle('active', _arcSelectMode);
      asb.textContent = _arcSelectMode ? 'Cancel' : 'Select';
    }

    let filtered = _arcSessions.slice();
    if (_arcSearch) {
      const q = _arcSearch.toLowerCase();
      filtered = filtered.filter(s => (s.name || '').toLowerCase().includes(q) || (s.model || '').toLowerCase().includes(q));
    }
    if (_arcModelFilter) filtered = filtered.filter(s => (s.model || '').split('/').pop() === _arcModelFilter);
    if (_arcSort === 'oldest') filtered.sort((a, b) => (a.updated_at || '') > (b.updated_at || '') ? 1 : -1);
    else if (_arcSort === 'most-messages') filtered.sort((a, b) => (b.message_count || 0) - (a.message_count || 0));
    else if (_arcSort === 'alpha') filtered.sort((a, b) => (a.name || '').localeCompare(b.name || ''));
    else filtered.sort((a, b) => (b.updated_at || '') > (a.updated_at || '') ? 1 : -1);

    const aq = (_arcSearch || '').toLowerCase();
    let filtDocs = aq ? _arcDocs.filter(d => (d.title || '').toLowerCase().includes(aq)) : _arcDocs;
    let filtResearch = aq ? _arcResearch.filter(r => (r.query || '').toLowerCase().includes(aq)) : _arcResearch;

    const showChats = !_arcTypeFilter || _arcTypeFilter === 'chats';
    const showDocs = !_arcTypeFilter || _arcTypeFilter === 'documents';
    const showResearch = !_arcTypeFilter || _arcTypeFilter === 'research';
    if (!showChats) filtered = [];
    if (!showDocs) filtDocs = [];
    if (!showResearch) filtResearch = [];

    const stats = document.getElementById('doclib-arc-stats');
    if (stats) stats.textContent = (filtered.length + filtDocs.length + filtResearch.length) + ' archived';

    if (!filtered.length && !filtDocs.length && !filtResearch.length) {
      const neutralIco = '<span style="vertical-align:-3px;margin-left:6px;">' + uiModule.emptyStateIcon('neutral') + '</span>';
      grid.innerHTML = '<div class="doclib-empty">No archived items' + neutralIco + '</div>';
      appendInlineLoadMore(grid, 0, _arcVisibleLimit, () => {});
      return;
    }

    const total = filtered.length;
    const visible = filtered.slice(0, _arcVisibleLimit);
    grid.innerHTML = '';
    maybeCascadeGrid(grid, 'archive');

    for (const s of visible) {
      const card = document.createElement('div');
      card.className = 'memory-item doclib-chat-row';
      card.style.cursor = 'pointer';
      card.dataset.sid = s.id;
      card.dataset.arckey = 'chats:' + s.id;
      const model = (s.model || '').split('/').pop();
      const cbHtml = _arcSelectMode ? '<input type="checkbox" class="memory-select-cb" data-arckey="chats:' + s.id + '"' + (_arcSelected.has('chats:' + s.id) ? ' checked' : '') + '>' : '';
      const arcIconSvg = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;opacity:0.5;flex-shrink:0;"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>';
      card.innerHTML =
        '<div class="doclib-chat-header" style="display:flex;align-items:center;width:100%;gap:6px;">' +
          cbHtml +
          '<div style="flex:1;min-width:0;">' +
            '<div class="memory-item-title">' + arcIconSvg + esc(s.name || 'Untitled') + '</div>' +
            '<div class="memory-item-meta" style="font-size:10px;opacity:0.4;margin-top:2px;">' + [model, formatArchiveRelativeTime(s.updated_at)].filter(Boolean).join(' \u00b7 ') + '</div>' +
          '</div>' +
          '<span class="doclib-card-chevron" aria-hidden="true"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg></span>' +
          '<div class="memory-item-actions"><button class="memory-item-btn _arc-menu" title="Actions"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg></button></div>' +
        '</div>' +
        '<div class="doclib-chat-preview" style="display:none;"></div>';

      const cb = card.querySelector('.memory-select-cb');
      if (cb) {
        cb.addEventListener('click', e => e.stopPropagation());
        cb.addEventListener('change', () => {
          if (cb.checked) _arcSelected.add('chats:' + s.id);
          else _arcSelected.delete('chats:' + s.id);
          _updateArcCount();
        });
      }

      card.querySelector('._arc-menu').addEventListener('click', (e) => {
        e.stopPropagation();
        showLibDropdown(e.currentTarget, [
          { label: 'Open', action: () => { const sm = _sessionMod(); if (sm) sm.selectSession(s.id); } },
          { label: 'Copy', action: () => copyChatById(s.id) },
          { label: 'Restore', action: async () => { await fetch(_apiBase() + '/api/session/' + s.id + '/unarchive', { method: 'POST' }); load(); } },
          {
            label: 'Delete',
            danger: true,
            action: async () => {
              if (!await _confirm('Delete this chat permanently?', { confirmText: 'Delete', danger: true })) return;
              const res = await fetch(_apiBase() + '/api/session/' + s.id, { method: 'DELETE' });
              if (res.ok) _notifySessionDeleted(s.id);
              load();
            },
          },
        ], {
          onSelect: () => {
            _arcSelectMode = true;
            _arcSelected.add('chats:' + s.id);
            document.getElementById('doclib-arc-bulk')?.classList.remove('hidden');
            renderGrid();
          },
        });
      });

      card.addEventListener('click', (e) => {
        if (card._suppressNextClick) { card._suppressNextClick = false; return; }
        if (_arcSelectMode) {
          const c = card.querySelector('.memory-select-cb');
          if (c) {
            c.checked = !c.checked;
            if (c.checked) _arcSelected.add('chats:' + s.id);
            else _arcSelected.delete('chats:' + s.id);
            _updateArcCount();
          }
          return;
        }
        if (e.target.closest('._arc-menu') || e.target.closest('.memory-select-cb') || e.target.closest('.doclib-chat-open-btn')) return;
        toggleChatPreview(card, s);
      });
      attachLongPressMenu(card, '._arc-menu');
      grid.appendChild(card);
    }

    const arcDocIco = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;opacity:0.5;flex-shrink:0;"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg>';
    for (const d of filtDocs) {
      const card = document.createElement('div');
      card.className = 'memory-item doclib-chat-row';
      card.style.cursor = 'pointer';
      card.dataset.arckey = 'documents:' + d.id;
      const dcb = _arcSelectMode ? '<input type="checkbox" class="memory-select-cb" data-arckey="documents:' + d.id + '"' + (_arcSelected.has('documents:' + d.id) ? ' checked' : '') + '>' : '';
      card.innerHTML =
        '<div class="doclib-chat-header" style="display:flex;align-items:center;width:100%;gap:6px;">' +
          dcb +
          '<div style="flex:1;min-width:0;">' +
            '<div class="memory-item-title">' + arcDocIco + esc(d.title || 'Untitled') + '</div>' +
            '<div class="memory-item-meta" style="font-size:10px;opacity:0.4;margin-top:2px;">' + ['Document', (d.language || 'text'), formatArchiveRelativeTime(d.updated_at)].filter(Boolean).join(' · ') + '</div>' +
          '</div>' +
          '<span class="doclib-card-chevron" aria-hidden="true"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg></span>' +
          '<div class="memory-item-actions"><button class="memory-item-btn _arc-doc-menu" title="Actions"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg></button></div>' +
        '</div>' +
        '<div class="doclib-chat-preview" style="display:none;"></div>';

      const dcbEl = card.querySelector('.memory-select-cb');
      if (dcbEl) {
        dcbEl.addEventListener('click', e => e.stopPropagation());
        dcbEl.addEventListener('change', () => {
          if (dcbEl.checked) _arcSelected.add('documents:' + d.id);
          else _arcSelected.delete('documents:' + d.id);
          _updateArcCount();
        });
      }

      card.addEventListener('click', (e) => {
        if (e.target.closest('._arc-doc-menu') || e.target.closest('.memory-select-cb')) return;
        if (_arcSelectMode) {
          const c = card.querySelector('.memory-select-cb');
          if (c) {
            c.checked = !c.checked;
            if (c.checked) _arcSelected.add('documents:' + d.id);
            else _arcSelected.delete('documents:' + d.id);
            _updateArcCount();
          }
          return;
        }
        toggleArcDocPreview(card, d);
      });

      card.querySelector('._arc-doc-menu').addEventListener('click', (e) => {
        e.stopPropagation();
        showLibDropdown(e.currentTarget, [
          { label: 'Restore', action: async () => { await fetch(_apiBase() + '/api/document/' + d.id + '/archive?archived=false', { method: 'POST', credentials: 'same-origin' }); load(); } },
          {
            label: 'Delete',
            danger: true,
            action: async () => {
              if (!await _confirm('Delete this document?', { confirmText: 'Delete', danger: true })) return;
              await fetch(_apiBase() + '/api/document/' + d.id, { method: 'DELETE', credentials: 'same-origin' });
              load();
            },
          },
        ], {
          onSelect: () => {
            _arcSelectMode = true;
            _arcSelected.add('documents:' + d.id);
            document.getElementById('doclib-arc-bulk')?.classList.remove('hidden');
            renderGrid();
          },
        });
      });

      attachLongPressMenu(card, '._arc-doc-menu');
      grid.appendChild(card);
    }

    const arcResIco = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;opacity:0.5;flex-shrink:0;"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>';
    for (const r of filtResearch) {
      const card = document.createElement('div');
      card.className = 'memory-item doclib-chat-row';
      card.style.cursor = 'pointer';
      card.dataset.arckey = 'research:' + r.id;
      const rcb = _arcSelectMode ? '<input type="checkbox" class="memory-select-cb" data-arckey="research:' + r.id + '"' + (_arcSelected.has('research:' + r.id) ? ' checked' : '') + '>' : '';
      card.innerHTML =
        '<div class="doclib-chat-header" style="display:flex;align-items:center;width:100%;gap:6px;">' +
          rcb +
          '<div style="flex:1;min-width:0;">' +
            '<div class="memory-item-title">' + arcResIco + esc(r.query || 'Research') + '</div>' +
            '<div class="memory-item-meta" style="font-size:10px;opacity:0.4;margin-top:2px;">' + ['Research', (r.source_count ? r.source_count + ' sources' : ''), formatArchiveRelativeTime(r.completed_at ? new Date(r.completed_at * 1000).toISOString() : '')].filter(Boolean).join(' · ') + '</div>' +
          '</div>' +
          '<span class="doclib-card-chevron" aria-hidden="true"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg></span>' +
          '<div class="memory-item-actions"><button class="memory-item-btn _arc-res-menu" title="Actions"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg></button></div>' +
        '</div>' +
        '<div class="doclib-chat-preview" style="display:none;"></div>';

      const rcbEl = card.querySelector('.memory-select-cb');
      if (rcbEl) {
        rcbEl.addEventListener('click', e => e.stopPropagation());
        rcbEl.addEventListener('change', () => {
          if (rcbEl.checked) _arcSelected.add('research:' + r.id);
          else _arcSelected.delete('research:' + r.id);
          _updateArcCount();
        });
      }

      card.addEventListener('click', (e) => {
        if (e.target.closest('._arc-res-menu') || e.target.closest('.memory-select-cb')) return;
        if (_arcSelectMode) {
          const c = card.querySelector('.memory-select-cb');
          if (c) {
            c.checked = !c.checked;
            if (c.checked) _arcSelected.add('research:' + r.id);
            else _arcSelected.delete('research:' + r.id);
            _updateArcCount();
          }
          return;
        }
        toggleResearchPreview(card, r);
      });

      card.querySelector('._arc-res-menu').addEventListener('click', (e) => {
        e.stopPropagation();
        showLibDropdown(e.currentTarget, [
          {
            label: 'Open',
            action: () => {
              const a = document.createElement('a');
              a.href = '/api/research/report/' + r.id;
              a.target = '_blank';
              a.rel = 'noopener';
              document.body.appendChild(a);
              a.click();
              a.remove();
            },
          },
          { label: 'Restore', action: async () => { await fetch('/api/research/' + r.id + '/archive?archived=false', { method: 'POST', credentials: 'same-origin' }); load(); } },
          {
            label: 'Delete',
            danger: true,
            action: async () => {
              if (!await _confirm('Delete this research?', { confirmText: 'Delete', danger: true })) return;
              await fetch('/api/research/' + r.id, { method: 'DELETE', credentials: 'same-origin' });
              load();
            },
          },
        ], {
          onSelect: () => {
            _arcSelectMode = true;
            _arcSelected.add('research:' + r.id);
            document.getElementById('doclib-arc-bulk')?.classList.remove('hidden');
            renderGrid();
          },
        });
      });

      attachLongPressMenu(card, '._arc-res-menu');
      grid.appendChild(card);
    }

    appendInlineLoadMore(grid, total, _arcVisibleLimit, () => {
      _arcVisibleLimit += pageSize;
      renderGrid();
    });
  }

  function renderChips() {
    const el = document.getElementById('doclib-arc-chips');
    if (!el) return;
    el.innerHTML = '';
    const mk = (label, val, count) => {
      const c = document.createElement('button');
      c.className = 'skills-summary-chip' + (_arcTypeFilter === val ? ' active' : '');
      setLibraryCountChipContent(c, label, count);
      c.addEventListener('click', () => {
        _arcTypeFilter = _arcTypeFilter === val ? '' : val;
        renderGrid();
        renderChips();
      });
      el.appendChild(c);
    };
    const total = _arcSessions.length + _arcDocs.length + _arcResearch.length;
    if (!total) return;
    mk('All', '', total);
    if (_arcSessions.length) mk('Chats', 'chats', _arcSessions.length);
    if (_arcDocs.length) mk('Documents', 'documents', _arcDocs.length);
    if (_arcResearch.length) mk('Research', 'research', _arcResearch.length);
  }

  function _arcToggleAll() {
    const cbs = document.querySelectorAll('#doclib-arc-grid .memory-select-cb');
    const newState = _arcSelected.size < cbs.length;
    const allCb = document.getElementById('doclib-arc-select-all');
    if (allCb) allCb.checked = newState;
    cbs.forEach(cb => {
      cb.checked = newState;
      const k = cb.dataset.arckey;
      if (k) {
        if (newState) _arcSelected.add(k);
        else _arcSelected.delete(k);
      }
    });
    _updateArcCount();
  }

  function _arcRestoreOne(key) {
    const i = key.indexOf(':');
    const type = key.slice(0, i);
    const id = key.slice(i + 1);
    if (type === 'documents') return fetch(_apiBase() + '/api/document/' + id + '/archive?archived=false', { method: 'POST', credentials: 'same-origin' });
    if (type === 'research') return fetch('/api/research/' + id + '/archive?archived=false', { method: 'POST', credentials: 'same-origin' });
    return fetch(_apiBase() + '/api/session/' + id + '/unarchive', { method: 'POST', credentials: 'same-origin' });
  }

  function _arcDeleteOne(key) {
    const i = key.indexOf(':');
    const type = key.slice(0, i);
    const id = key.slice(i + 1);
    if (type === 'documents') return fetch(_apiBase() + '/api/document/' + id, { method: 'DELETE', credentials: 'same-origin' });
    if (type === 'research') return fetch('/api/research/' + id, { method: 'DELETE', credentials: 'same-origin' });
    return fetch(_apiBase() + '/api/session/' + id, { method: 'DELETE', credentials: 'same-origin' })
      .then((res) => { if (res.ok) _notifySessionDeleted(id); return res; });
  }

  function bindEvents() {
    document.getElementById('doclib-arc-sort')?.addEventListener('change', (e) => {
      _arcSort = e.target.value;
      renderGrid();
    });

    document.getElementById('doclib-arc-search')?.addEventListener('input', (e) => {
      _arcSearch = e.target.value.trim();
      renderGrid();
    });

    document.getElementById('doclib-arc-select-btn')?.addEventListener('click', () => {
      _arcSelectMode = !_arcSelectMode;
      _arcSelected.clear();
      document.getElementById('doclib-arc-bulk')?.classList.toggle('hidden', !_arcSelectMode);
      renderGrid();
    });

    document.getElementById('doclib-arc-bulk-cancel')?.addEventListener('click', () => {
      _arcSelectMode = false;
      _arcSelected.clear();
      document.getElementById('doclib-arc-bulk')?.classList.add('hidden');
      renderGrid();
    });

    document.getElementById('doclib-arc-select-all')?.addEventListener('change', _arcToggleAll);

    document.getElementById('doclib-arc-bulk')?.addEventListener('click', (e) => {
      if (e.target.closest('button') || e.target.closest('input')) return;
      _arcToggleAll();
    });

    document.getElementById('doclib-arc-bulk-restore')?.addEventListener('click', async () => {
      if (!_arcSelected.size) return;
      await Promise.all([..._arcSelected].map(_arcRestoreOne));
      _arcSelected.clear();
      _arcSelectMode = false;
      document.getElementById('doclib-arc-bulk')?.classList.add('hidden');
      load();
    });

    document.getElementById('doclib-arc-bulk-delete')?.addEventListener('click', async () => {
      const count = _arcSelected.size;
      if (!count) return;
      if (!await _confirm(`Delete ${count} archived item${count > 1 ? 's' : ''} permanently?`, { confirmText: 'Delete', danger: true })) return;
      const grid = document.getElementById('doclib-arc-grid');
      if (grid) {
        grid.querySelectorAll('.memory-item[data-arckey]').forEach(card => {
          if (_arcSelected.has(card.dataset.arckey)) {
            card.style.transition = 'opacity 0.25s, transform 0.25s';
            card.style.opacity = '0';
            card.style.transform = 'scale(0.95)';
          }
        });
      }
      await new Promise(r => setTimeout(r, 250));
      await Promise.all([..._arcSelected].map(_arcDeleteOne));
      _arcSelected.clear();
      _arcSelectMode = false;
      document.getElementById('doclib-arc-bulk')?.classList.add('hidden');
      load();
    });
  }

  return {
    load,
    renderGrid,
    renderChips,
    toggleArcDocPreview,
    bindEvents,
  };
}
