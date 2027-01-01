// frontend/src/features/documents/ui/library/chatsView.js
/**
 * Document Library: Chats tab controller.
 * Owns active chat session loading, filtering, folder chips, sorting,
 * inline transcript preview, clipboard export, AI tidy, and bulk actions.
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

export async function copyChatById(sessionId, { getApiBase, uiModule } = {}) {
  const apiBase = typeof getApiBase === 'function' ? getApiBase() : '';
  try {
    const res = await fetch(`${apiBase}/api/history/${sessionId}`, { credentials: 'same-origin' });
    if (!res.ok) throw new Error(res.statusText);
    const data = await res.json();
    const history = Array.isArray(data) ? data : (data.history || []);
    const lines = [];
    for (const m of history) {
      if (m.role !== 'user' && m.role !== 'assistant') continue;
      const label = m.role === 'user' ? 'User' : 'Assistant';
      const body = (m.content || '')
        .replace(/<think>[\s\S]*?<\/think>/g, '')
        .replace(/<think>[\s\S]*$/, '')
        .trim();
      if (body) lines.push(`${label}: ${body}`);
    }
    const text = lines.join('\n\n');
    if (uiModule && uiModule.copyToClipboard) {
      await uiModule.copyToClipboard(text);
    } else {
      await navigator.clipboard.writeText(text);
    }
  } catch {
    if (uiModule && uiModule.showError) uiModule.showError('Failed to copy chat');
  }
}

export function createChatsView(deps) {
  const {
    getApiBase,
    esc,
    uiModule,
    sessionModule,
    markdownModule,
    maybeCascadeGrid,
    closeLibrary,
    onRefreshArchive,
    pageSize = 20,
  } = deps;

  let _chatsSessions = [];
  let _chatsSearch = '';
  let _chatsSort = 'recent';
  let _chatsSelectMode = false;
  let _chatsModelFilter = '';
  let _chatsVisibleLimit = pageSize;
  const _chatsSelected = new Set();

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

  function _uiMod() {
    return window.uiModule || uiModule;
  }

  async function _confirm(message, options) {
    const fn = window.styledConfirm || uiModule?.styledConfirm;
    if (fn) return await fn(message, options);
    return window.confirm(message);
  }

  function _updateChatsCount() {
    const el = document.getElementById('doclib-chats-selected-count');
    if (el) el.textContent = _chatsSelected.size + ' Selected';
  }

  function load() {
    const grid = document.getElementById('doclib-chats-grid');
    if (!grid) return;
    grid.innerHTML = '';
    grid.appendChild(spinnerModule.createLoadingRow('Loading…'));
    fetch(_apiBase() + '/api/sessions', { credentials: 'same-origin' })
      .then(r => r.json())
      .then(data => {
        const raw = Array.isArray(data) ? data : (data.sessions || []);
        _chatsSessions = raw.filter(s => !s.archived);
        renderGrid();
        renderChips();
      })
      .catch(() => { grid.innerHTML = '<div class="doclib-empty">Failed to load</div>'; });
  }

  async function togglePreview(card, session) {
    const preview = card.querySelector('.doclib-chat-preview');
    if (!preview) return;
    const isOpen = card.classList.contains('doclib-card-expanded');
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
    if (isOpen) {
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
      const res = await fetch(`${_apiBase()}/api/history/${session.id}`, { credentials: 'same-origin' });
      if (!res.ok) throw new Error('Failed');
      const data = await res.json();
      const history = Array.isArray(data) ? data : (data.history || []);
      const recent = history.filter(m => m.role === 'user' || m.role === 'assistant').slice(-5);
      const sessionModel = (session.model || '').split('/').pop();
      const msgsHtml = recent.length
        ? recent.map(m => {
            const isUser = m.role === 'user';
            const raw = m.content || '';
            const truncated = raw.length > 600 ? raw.slice(0, 600) + '…' : raw;
            const cleaned = truncated
              .replace(/<think>[\s\S]*?<\/think>/g, '')
              .replace(/<think>[\s\S]*$/, '')
              .trim();
            let body;
            try {
              body = markdownModule.withImagesAsLinks(m.metadata?.images_as_links, () => markdownModule.mdToHtml(cleaned));
            } catch { body = esc(cleaned); }
            const msgModel = (m.metadata && (m.metadata.model || m.metadata.model_name)) || '';
            const modelTag = !isUser && (msgModel || sessionModel)
              ? `<span class="doclib-chat-msg-model">${esc(msgModel || sessionModel)}</span>`
              : '';
            return `<div class="doclib-chat-bubble-row ${isUser ? 'user' : 'assistant'}">
              <div class="doclib-chat-bubble">
                ${modelTag}
                <div class="doclib-chat-bubble-body">${body}</div>
              </div>
            </div>`;
          }).join('')
        : '<div style="opacity:0.4;font-size:11px;padding:6px 4px;">No messages yet</div>';

      const isArchive = !!session.archived;
      const archiveHtml = isArchive
        ? '<button class="doclib-chat-restore-btn">' +
            '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 14 4 9 9 4"/><path d="M4 9h11a5 5 0 0 1 5 5v0a5 5 0 0 1-5 5H9"/></svg>' +
            'Restore' +
          '</button>'
        : '<button class="doclib-chat-archive-btn">' +
            '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>' +
            'Archive' +
          '</button>';
      const copyHtml = isArchive ? '' : '<button class="doclib-chat-copy-btn">' +
            '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>' +
            'Copy' +
          '</button>';
      const deleteHtml = '<button class="doclib-chat-delete-btn">' +
            '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>' +
            'Delete' +
          '</button>';

      preview.innerHTML =
        '<div class="doclib-chat-preview-messages">' + msgsHtml + '</div>' +
        '<div class="doclib-chat-preview-actions">' +
          deleteHtml +
          archiveHtml +
          copyHtml +
          '<button class="doclib-chat-open-btn">' +
            '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 5l7 7-7 7"/></svg>' +
            'Open' +
          '</button>' +
        '</div>';

      const openBtn = preview.querySelector('.doclib-chat-open-btn');
      if (openBtn) openBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const sm = _sessionMod();
        if (sm) sm.selectSession(session.id);
        closeLibrary();
        if (window.innerWidth <= 768) {
          const sb = document.getElementById('sidebar');
          if (sb) {
            sb.classList.add('hidden');
            try { window.syncRailSide && window.syncRailSide(); } catch {}
          }
        }
      });

      const archiveBtn = preview.querySelector('.doclib-chat-archive-btn');
      if (archiveBtn) archiveBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        await fetch(_apiBase() + '/api/session/' + session.id + '/archive', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
        });
        load();
      });

      const restoreBtn = preview.querySelector('.doclib-chat-restore-btn');
      if (restoreBtn) restoreBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        await fetch(_apiBase() + '/api/session/' + session.id + '/unarchive', { method: 'POST' });
        onRefreshArchive?.();
      });

      const copyBtn = preview.querySelector('.doclib-chat-copy-btn');
      if (copyBtn) copyBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        copyChatById(session.id, { getApiBase, uiModule });
      });

      const deleteBtn = preview.querySelector('.doclib-chat-delete-btn');
      if (deleteBtn) deleteBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (!await _confirm('Delete this chat?', { confirmText: 'Delete', danger: true })) return;
        const res = await fetch(_apiBase() + '/api/session/' + session.id, { method: 'DELETE' });
        if (res.ok) _notifySessionDeleted(session.id);
        card.style.maxHeight = `${Math.max(card.getBoundingClientRect().height, card.scrollHeight)}px`;
        card.classList.add('memory-tidy-removing');
        await new Promise(r => setTimeout(r, 520));
        if (isArchive) onRefreshArchive?.();
        else load();
      });
    } catch {
      preview.innerHTML = '<div style="opacity:0.5;font-size:11px;padding:6px 4px;color:var(--color-error);">Failed to load preview</div>';
    }
  }

  function renderGrid() {
    const grid = document.getElementById('doclib-chats-grid');
    if (!grid) return;
    const csb = document.getElementById('doclib-chats-select-btn');
    if (csb) {
      csb.classList.toggle('active', _chatsSelectMode);
      csb.textContent = _chatsSelectMode ? 'Cancel' : 'Select';
    }

    let filtered = _chatsSessions.slice();
    if (_chatsSearch) {
      const q = _chatsSearch.toLowerCase();
      filtered = filtered.filter(s => (s.name || '').toLowerCase().includes(q) || (s.model || '').toLowerCase().includes(q));
    }
    if (_chatsModelFilter) filtered = filtered.filter(s => s.folder === _chatsModelFilter);
    if (_chatsSort === 'oldest') filtered.sort((a, b) => (a.updated_at || '') > (b.updated_at || '') ? 1 : -1);
    else if (_chatsSort === 'most-messages') filtered.sort((a, b) => (b.message_count || 0) - (a.message_count || 0));
    else if (_chatsSort === 'alpha') filtered.sort((a, b) => (a.name || '').localeCompare(b.name || ''));
    else filtered.sort((a, b) => (b.updated_at || '') > (a.updated_at || '') ? 1 : -1);

    const stats = document.getElementById('doclib-chats-stats');
    if (stats) stats.textContent = filtered.length + ' chat' + (filtered.length !== 1 ? 's' : '');

    if (!filtered.length) {
      const sadIco = '<span style="vertical-align:-3px;margin-left:6px;">' + uiModule.emptyStateIcon('sad') + '</span>';
      grid.innerHTML = '<div class="doclib-empty">No chats' + sadIco + '</div>';
      appendInlineLoadMore(grid, 0, _chatsVisibleLimit, () => {});
      return;
    }

    const total = filtered.length;
    const visible = filtered.slice(0, _chatsVisibleLimit);
    grid.innerHTML = '';
    maybeCascadeGrid(grid, 'chats');

    for (const s of visible) {
      const card = document.createElement('div');
      card.className = 'memory-item doclib-chat-row';
      card.style.cursor = 'pointer';
      card.dataset.sid = s.id;
      const model = (s.model || '').split('/').pop();
      const cbHtml = _chatsSelectMode ? '<input type="checkbox" class="memory-select-cb"' + (_chatsSelected.has(s.id) ? ' checked' : '') + '>' : '';
      const chatIconSvg = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;opacity:0.4;flex-shrink:0;"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>';
      const chevronSvg = '<span class="doclib-card-chevron"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg></span>';
      const chatMsgs = s.message_count || 0;
      const msgCountHtml = chatMsgs > 0
        ? '<span style="color:var(--accent,var(--red));opacity:0.8;font-weight:normal;font-size:0.9em;margin-left:6px;">\u00b7 ' + chatMsgs + ' msg' + (chatMsgs === 1 ? '' : 's') + '</span>'
        : '';
      card.innerHTML =
        '<div class="doclib-chat-header" style="display:flex;align-items:center;width:100%;gap:6px;">' +
          cbHtml +
          '<div style="flex:1;min-width:0;">' +
            '<div class="memory-item-title">' + chatIconSvg + esc(s.name || 'Untitled') + msgCountHtml + '</div>' +
            '<div class="memory-item-meta" style="font-size:10px;opacity:0.4;margin-top:2px;">' + [model, formatArchiveRelativeTime(s.updated_at)].filter(Boolean).join(' \u00b7 ') + '</div>' +
          '</div>' +
          chevronSvg +
          '<div class="memory-item-actions"><button class="memory-item-btn _chat-menu" title="Actions"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg></button></div>' +
        '</div>' +
        '<div class="doclib-chat-preview" style="display:none;"></div>';

      const cb = card.querySelector('.memory-select-cb');
      if (cb) {
        cb.addEventListener('click', e => e.stopPropagation());
        cb.addEventListener('change', () => {
          if (cb.checked) _chatsSelected.add(s.id);
          else _chatsSelected.delete(s.id);
          _updateChatsCount();
        });
      }

      card.querySelector('._chat-menu').addEventListener('click', (e) => {
        e.stopPropagation();
        showLibDropdown(e.currentTarget, [
          { label: 'Open', action: () => { const sm = _sessionMod(); if (sm) sm.selectSession(s.id); } },
          { label: 'Copy', action: () => copyChatById(s.id, { getApiBase, uiModule }) },
          { label: 'Archive', action: async () => { await fetch(_apiBase() + '/api/session/' + s.id + '/archive', { method: 'POST', headers: { 'Content-Type': 'application/json' } }); load(); } },
          {
            label: 'Delete',
            danger: true,
            action: async () => {
              if (!await _confirm('Delete this chat?', { confirmText: 'Delete', danger: true })) return;
              const res = await fetch(_apiBase() + '/api/session/' + s.id, { method: 'DELETE' });
              if (res.ok) _notifySessionDeleted(s.id);
              card.style.maxHeight = `${Math.max(card.getBoundingClientRect().height, card.scrollHeight)}px`;
              card.classList.add('memory-tidy-removing');
              await new Promise(r => setTimeout(r, 520));
              load();
            },
          },
        ], {
          onSelect: () => {
            _chatsSelectMode = true;
            _chatsSelected.add(s.id);
            document.getElementById('doclib-chats-bulk')?.classList.remove('hidden');
            renderGrid();
          },
        });
      });

      card.addEventListener('click', (e) => {
        if (card._suppressNextClick) { card._suppressNextClick = false; return; }
        if (_chatsSelectMode) {
          const c = card.querySelector('.memory-select-cb');
          if (c) {
            c.checked = !c.checked;
            if (c.checked) _chatsSelected.add(s.id);
            else _chatsSelected.delete(s.id);
            _updateChatsCount();
          }
          return;
        }
        if (e.target.closest('._chat-menu') || e.target.closest('.memory-select-cb') || e.target.closest('.doclib-chat-open-btn')) return;
        togglePreview(card, s);
      });

      attachLongPressMenu(card, '._chat-menu');
      grid.appendChild(card);
    }

    appendInlineLoadMore(grid, total, _chatsVisibleLimit, () => {
      _chatsVisibleLimit += pageSize;
      renderGrid();
    });
  }

  function renderChips() {
    const el = document.getElementById('doclib-chats-chips');
    if (!el) return;
    const counts = {};
    _chatsSessions.forEach(s => { const f = s.folder; if (f) counts[f] = (counts[f] || 0) + 1; });
    const folders = Object.keys(counts).sort();
    if (folders.length < 1) { el.innerHTML = ''; return; }
    el.innerHTML = '';
    const mk = (label, val, count) => {
      const c = document.createElement('button');
      c.className = 'skills-summary-chip' + (_chatsModelFilter === val ? ' active' : '');
      setLibraryCountChipContent(c, label, count);
      c.addEventListener('click', () => {
        _chatsModelFilter = _chatsModelFilter === val ? '' : val;
        renderGrid();
        renderChips();
      });
      el.appendChild(c);
    };
    mk('All', '', _chatsSessions.length);
    folders.forEach(f => mk(f, f, counts[f]));
  }

  function _chatsToggleAll() {
    const allCb = document.getElementById('doclib-chats-select-all');
    const newState = _chatsSelected.size < _chatsSessions.length;
    if (allCb) allCb.checked = newState;
    document.querySelectorAll('#doclib-chats-grid .memory-select-cb').forEach(cb => { cb.checked = newState; });
    _chatsSessions.forEach(s => {
      if (newState) _chatsSelected.add(s.id);
      else _chatsSelected.delete(s.id);
    });
    _updateChatsCount();
  }

  function bindEvents() {
    document.getElementById('doclib-chats-sort')?.addEventListener('change', (e) => {
      _chatsSort = e.target.value;
      renderGrid();
    });

    document.getElementById('doclib-chats-search')?.addEventListener('input', (e) => {
      _chatsSearch = e.target.value.trim();
      renderGrid();
    });

    document.getElementById('doclib-chats-select-btn')?.addEventListener('click', () => {
      _chatsSelectMode = !_chatsSelectMode;
      _chatsSelected.clear();
      document.getElementById('doclib-chats-bulk')?.classList.toggle('hidden', !_chatsSelectMode);
      renderGrid();
    });

    document.getElementById('doclib-chats-bulk-cancel')?.addEventListener('click', () => {
      _chatsSelectMode = false;
      _chatsSelected.clear();
      document.getElementById('doclib-chats-bulk')?.classList.add('hidden');
      renderGrid();
    });

    document.getElementById('doclib-chats-select-all')?.addEventListener('change', _chatsToggleAll);

    document.getElementById('doclib-chats-bulk')?.addEventListener('click', (e) => {
      if (e.target.closest('button') || e.target.closest('input')) return;
      _chatsToggleAll();
    });

    document.getElementById('doclib-chats-bulk-archive')?.addEventListener('click', async () => {
      const count = _chatsSelected.size;
      if (!count) return;
      const grid = document.getElementById('doclib-chats-grid');
      if (grid) {
        grid.querySelectorAll('.doclib-card').forEach(card => {
          const sid = card.dataset.sid || card.dataset.sessionId;
          if (sid && _chatsSelected.has(sid)) {
            card.style.transition = 'opacity 0.25s, transform 0.25s';
            card.style.opacity = '0';
            card.style.transform = 'scale(0.95)';
          }
        });
      }
      await new Promise(r => setTimeout(r, 250));
      const ids = [..._chatsSelected];
      const results = await Promise.all(
        ids.map(sid => fetch(_apiBase() + '/api/session/' + sid + '/archive', { method: 'POST', headers: { 'Content-Type': 'application/json' } })
          .then(r => ({ sid, ok: r.ok }))
          .catch(() => ({ sid, ok: false }))
        )
      );
      const failed = results.filter(r => !r.ok).map(r => r.sid);
      if (failed.length && grid) {
        grid.querySelectorAll('.doclib-card').forEach(card => {
          const sid = card.dataset.sid || card.dataset.sessionId;
          if (sid && failed.includes(sid)) {
            card.style.opacity = '';
            card.style.transform = '';
          }
        });
        const ui = _uiMod();
        if (ui) ui.showError(`Failed to archive ${failed.length} of ${ids.length} chat${ids.length > 1 ? 's' : ''}`);
      }
      _chatsSelected.clear();
      _chatsSelectMode = false;
      document.getElementById('doclib-chats-bulk')?.classList.add('hidden');
      load();
    });

    document.getElementById('doclib-chats-bulk-delete')?.addEventListener('click', async () => {
      const count = _chatsSelected.size;
      if (!count) return;
      if (!await _confirm(`Delete ${count} chat${count > 1 ? 's' : ''}? This cannot be undone.`, { confirmText: 'Delete', danger: true })) return;
      const grid = document.getElementById('doclib-chats-grid');
      if (grid) {
        grid.querySelectorAll('.doclib-card').forEach(card => {
          const sid = card.dataset.sid || card.dataset.sessionId;
          if (sid && _chatsSelected.has(sid)) {
            card.style.transition = 'opacity 0.25s, transform 0.25s';
            card.style.opacity = '0';
            card.style.transform = 'scale(0.95)';
          }
        });
      }
      await new Promise(r => setTimeout(r, 250));
      const ids = [..._chatsSelected];
      const results = await Promise.all(
        ids.map(sid => fetch(_apiBase() + '/api/session/' + sid, { method: 'DELETE' })
          .then(r => { if (r.ok) _notifySessionDeleted(sid); return { sid, ok: r.ok }; })
          .catch(() => ({ sid, ok: false }))
        )
      );
      const failed = results.filter(r => !r.ok).map(r => r.sid);
      if (failed.length && grid) {
        grid.querySelectorAll('.doclib-card').forEach(card => {
          const sid = card.dataset.sid || card.dataset.sessionId;
          if (sid && failed.includes(sid)) {
            card.style.opacity = '';
            card.style.transform = '';
          }
        });
        const ui = _uiMod();
        if (ui) ui.showError(`Failed to delete ${failed.length} of ${ids.length} chat${ids.length > 1 ? 's' : ''}`);
      }
      _chatsSelected.clear();
      _chatsSelectMode = false;
      document.getElementById('doclib-chats-bulk')?.classList.add('hidden');
      load();
    });

    document.getElementById('doclib-chats-tidy-btn')?.addEventListener('click', async () => {
      const tidyBtn = document.getElementById('doclib-chats-tidy-btn');
      if (!tidyBtn) return;
      const origHTML = tidyBtn.innerHTML;
      tidyBtn.disabled = true;
      tidyBtn.classList.add('spinning');
      tidyBtn.textContent = '';
      const sp = spinnerModule.create('', 'clean', 'whirlpool');
      const el = sp.createElement();
      el.style.position = 'relative';
      el.style.top = '1px';
      tidyBtn.appendChild(el);
      sp.start();
      try {
        const res = await fetch(_apiBase() + '/api/sessions/auto-sort', { method: 'POST', credentials: 'same-origin' });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Tidy failed');
        const ui = _uiMod();
        if (data.status === 'ok') {
          if (ui) ui.showToast('Sorted ' + data.updated + ' sessions into ' + data.folders.length + ' folders');
          const sm = _sessionMod();
          if (sm) await sm.loadSessions();
          load();
        } else {
          if (ui) ui.showToast(data.reason || 'Nothing to tidy');
        }
      } catch (e) {
        const ui = _uiMod();
        if (ui) ui.showError('Tidy: ' + e.message);
      } finally {
        tidyBtn.disabled = false;
        tidyBtn.classList.remove('spinning');
        tidyBtn.innerHTML = origHTML;
      }
    });
  }

  return {
    load,
    renderGrid,
    renderChips,
    togglePreview,
    bindEvents,
  };
}
