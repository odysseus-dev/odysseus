// frontend/src/features/documents/ui/library/researchView.js
/**
 * Document Library: Research tab controller.
 * Owns research list loading, filtering, sorting, pagination, inline report
 * preview (with strict source URL whitelisting), tidy, and bulk actions.
 */

import spinnerModule from '/static/js/spinner.js';
import { bindExpandedCardDismiss, unbindExpandedCardDismiss } from '/static/js/escMenuStack.js';
import {
  appendInlineLoadMore,
  attachLongPressMenu,
  showLibDropdown,
} from './cardMenus.js';

export function safeResearchHref(raw, esc) {
  try {
    const parsed = new URL(String(raw || '').trim(), window.location.origin);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return esc(parsed.href);
    }
  } catch {}
  return '';
}

export function createResearchView(deps) {
  const {
    getApiBase,
    esc,
    uiModule,
    markdownModule,
    maybeCascadeGrid,
    closeLibrary,
    onRefreshArchive,
    pageSize = 20,
  } = deps;

  let _researchItems = [];
  let _researchSearch = '';
  let _researchSelectMode = false;
  let _researchArchivedView = false;
  let _researchVisibleLimit = pageSize;
  const _researchSelected = new Set();

  function _apiBase() {
    return typeof getApiBase === 'function' ? getApiBase() : '';
  }

  function _openResearchReport(rid) {
    const a = document.createElement('a');
    a.href = '/api/research/report/' + rid;
    a.target = '_blank';
    a.rel = 'noopener';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function _updateResearchCount() {
    const el = document.getElementById('doclib-research-selected-count');
    if (el) el.textContent = _researchSelected.size + ' Selected';
    const arc = document.getElementById('doclib-research-bulk-archive');
    if (arc) arc.textContent = _researchArchivedView ? 'Restore' : 'Archive';
  }

  async function load() {
    const grid = document.getElementById('doclib-research-grid');
    if (!grid) return;
    grid.innerHTML = '';
    try {
      const sp = spinnerModule.createWhirlpool(22);
      sp.element.style.cssText = 'margin:18px auto;display:block;';
      grid.appendChild(sp.element);
    } catch {
      grid.innerHTML = '<div class="hwfit-loading">Loading…</div>';
    }
    try {
      const res = await fetch('/api/research/library' + (_researchArchivedView ? '?archived=true' : ''), { credentials: 'same-origin' });
      if (!res.ok) throw new Error(res.statusText);
      const data = await res.json();
      _researchItems = data.research || data || [];
    } catch (e) {
      grid.innerHTML = `<div class="hwfit-loading">Failed to load: ${esc(e.message)}</div>`;
      return;
    }
    renderGrid();
  }

  async function togglePreview(card, item) {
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

    let detail = item;
    try {
      const res = await fetch(`${_apiBase()}/api/research/detail/${item.id}`, { credentials: 'same-origin' });
      if (res.ok) detail = await res.json();
    } catch {}

    const sources = Array.isArray(detail.sources) ? detail.sources : [];
    const sourcesList = sources.slice(0, 12).map((src, i) => {
      const title = esc(src.title || src.url || `Source ${i + 1}`);
      const url = safeResearchHref(src.url, esc);
      return url
        ? `<li><a href="${url}" target="_blank" rel="noopener">${title}</a></li>`
        : `<li>${title}</li>`;
    }).join('');
    const sourcesHtml = sources.length
      ? `<div class="doclib-research-sources"><div class="doclib-research-section-label">Sources (${sources.length})</div><ol>${sourcesList}${sources.length > 12 ? `<li style="opacity:0.5;">…and ${sources.length - 12} more</li>` : ''}</ol></div>`
      : '';

    const summary = (detail.summary || detail.report_summary || detail.result || detail.raw_report || '').toString().trim();
    const summaryHtml = summary
      ? `<div class="doclib-research-summary"><div class="doclib-research-section-label">Report</div><div>${markdownModule?.mdToHtml ? markdownModule.mdToHtml(summary) : esc(summary)}</div></div>`
      : '';

    preview.innerHTML =
      '<div class="doclib-chat-preview-messages">' +
        (summaryHtml || sourcesHtml || '<div style="opacity:0.4;font-size:11px;padding:6px 4px;">No preview available</div>') +
        (summaryHtml && sourcesHtml ? sourcesHtml : '') +
      '</div>' +
      '<div class="doclib-chat-preview-actions">' +
        '<button class="doclib-chat-delete-btn">' +
          '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>' +
          'Delete' +
        '</button>' +
        '<button class="doclib-chat-archive-btn">' +
          '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>' +
          ((_researchArchivedView || item.archived) ? 'Restore' : 'Archive') +
        '</button>' +
        (item.archived ? '' :
        '<button class="doclib-chat-discuss-btn">' +
          '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>' +
          'Discuss' +
        '</button>') +
        '<button class="doclib-chat-open-btn">' +
          '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 5l7 7-7 7"/></svg>' +
          'Open' +
        '</button>' +
      '</div>';

    const discussBtn = preview.querySelector('.doclib-chat-discuss-btn');
    if (discussBtn) discussBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const orig = discussBtn.innerHTML;
      discussBtn.disabled = true;
      discussBtn.textContent = 'Creating…';
      try {
        const sid = detail.session_id || detail.id || item.id;
        const res = await fetch(`${_apiBase()}/api/research/spinoff/${sid}`, { method: 'POST', credentials: 'same-origin' });
        if (!res.ok) {
          let d = '';
          try { d = (await res.json()).detail || ''; } catch {}
          throw new Error(d || ('HTTP ' + res.status));
        }
        const payload = await res.json();
        if (window.sessionModule && payload.session_id) {
          await window.sessionModule.loadSessions().catch(() => {});
          await window.sessionModule.selectSession(payload.session_id);
        }
        closeLibrary();
      } catch (err) {
        discussBtn.disabled = false;
        discussBtn.innerHTML = orig;
        if (uiModule) uiModule.showError('Could not start discussion: ' + (err.message || err));
      }
    });

    const openBtn = preview.querySelector('.doclib-chat-open-btn');
    if (openBtn) openBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      _openResearchReport(item.id);
    });

    const delBtn = preview.querySelector('.doclib-chat-delete-btn');
    if (delBtn) delBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const ok = uiModule && uiModule.styledConfirm
        ? await uiModule.styledConfirm('Delete this research report?', { confirmText: 'Delete', danger: true })
        : window.confirm('Delete this research report?');
      if (!ok) return;
      try {
        const res = await fetch(`${_apiBase()}/api/research/${item.id}`, { method: 'DELETE', credentials: 'same-origin' });
        if (!res.ok) throw new Error(await res.text());
        if (item.archived) {
          onRefreshArchive?.();
        } else {
          _researchItems = _researchItems.filter(r => r.id !== item.id);
          renderGrid();
        }
      } catch (err) {
        if (uiModule && uiModule.showError) uiModule.showError('Failed to delete: ' + err.message);
      }
    });

    const arcBtn = preview.querySelector('.doclib-chat-archive-btn');
    if (arcBtn) arcBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const fromArchiveTab = !!item.archived;
      const toArchived = fromArchiveTab ? false : !_researchArchivedView;
      try {
        await fetch(`${_apiBase()}/api/research/${item.id}/archive?archived=${toArchived}`, { method: 'POST', credentials: 'same-origin' });
        if (fromArchiveTab) {
          onRefreshArchive?.();
        } else {
          _researchItems = _researchItems.filter(r => r.id !== item.id);
          renderGrid();
        }
        if (uiModule) uiModule.showToast(toArchived ? 'Archived' : 'Restored');
      } catch {
        if (uiModule) uiModule.showError('Failed to ' + (toArchived ? 'archive' : 'restore'));
      }
    });
  }

  function renderGrid() {
    const grid = document.getElementById('doclib-research-grid');
    const stats = document.getElementById('doclib-research-stats');
    if (!grid) return;

    const rsb = document.getElementById('doclib-research-select-btn');
    if (rsb) {
      rsb.classList.toggle('active', _researchSelectMode);
      rsb.textContent = _researchSelectMode ? 'Cancel' : 'Select';
    }

    let items = _researchItems;
    if (_researchSearch) {
      const s = _researchSearch.toLowerCase();
      items = items.filter(r => (r.query || '').toLowerCase().includes(s));
    }

    const rSort = document.getElementById('doclib-research-sort')?.value || 'recent';
    if (rSort === 'recent') items.sort((a, b) => (b.completed_at || 0) - (a.completed_at || 0));
    else if (rSort === 'oldest') items.sort((a, b) => (a.completed_at || 0) - (b.completed_at || 0));
    else if (rSort === 'most-sources') items.sort((a, b) => (b.source_count || 0) - (a.source_count || 0));
    else if (rSort === 'alpha') items.sort((a, b) => (a.query || '').localeCompare(b.query || ''));

    if (stats) stats.textContent = items.length + ' research' + (items.length !== 1 ? 'es' : '');
    if (!items.length) {
      grid.innerHTML =
        '<div class="hwfit-loading" style="display:flex;align-items:center;justify-content:center;gap:8px;flex-wrap:wrap;">' +
          '<span>No research yet</span>' +
          '<span style="opacity:0.7;font-size:11px;">' +
            'create one in the <a href="#" data-doclib-open-research style="color:var(--accent,var(--red));text-decoration:underline;">Deep Research</a> tab' +
          '</span>' +
        '</div>';
      grid.querySelector('[data-doclib-open-research]')?.addEventListener('click', (e) => {
        e.preventDefault();
        document.getElementById('rail-research')?.click();
      });
      appendInlineLoadMore(grid, 0, _researchVisibleLimit, () => {});
      return;
    }

    const total = items.length;
    items = items.slice(0, _researchVisibleLimit);
    let html = '';
    for (const r of items) {
      const date = r.completed_at ? new Date(r.completed_at * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }) : '';
      const time = r.completed_at ? new Date(r.completed_at * 1000).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }) : '';
      const sources = r.source_count || 0;
      const duration = r.duration || '';
      const rounds = r.rounds || '';
      const selected = _researchSelected.has(r.id);
      const metaBits = [];
      if (date) metaBits.push(`${date} ${time}`);
      if (sources) metaBits.push(`${sources} sources`);
      if (rounds) metaBits.push(`${rounds} rounds`);
      if (duration) metaBits.push(`${duration}`);
      const metaText = metaBits.join(' \u00B7 ');
      html += `<div class="memory-item doclib-chat-row doclib-research-card" data-research-id="${r.id}" style="cursor:pointer;">`;
      html += `<div class="doclib-chat-header" style="display:flex;align-items:center;width:100%;gap:6px;">`;
      if (_researchSelectMode) html += `<input type="checkbox" class="memory-select-cb _res-cb" data-rid="${r.id}"${selected ? ' checked' : ''}>`;
      html += `<div style="flex:1;min-width:0;">`;
      html += `<div class="memory-item-title"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;opacity:0.4;flex-shrink:0;"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>${esc(r.query || 'Untitled Research')}</div>`;
      html += `<div class="memory-item-meta" style="font-size:10px;opacity:0.4;margin-top:2px;">${metaText}</div>`;
      html += `</div>`;
      html += `<span class="doclib-card-chevron" aria-hidden="true"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg></span>`;
      if (!_researchSelectMode) html += `<div class="memory-item-actions"><button class="memory-item-btn doclib-research-delete" data-rid="${r.id}" title="Delete"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg></button></div>`;
      html += `</div>`;
      html += `<div class="doclib-chat-preview" style="display:none;"></div>`;
      html += `</div>`;
    }
    grid.innerHTML = html;
    maybeCascadeGrid(grid, 'research');

    grid.querySelectorAll('._res-cb').forEach(cb => {
      cb.addEventListener('click', e => e.stopPropagation());
      cb.addEventListener('change', () => {
        if (cb.checked) _researchSelected.add(cb.dataset.rid);
        else _researchSelected.delete(cb.dataset.rid);
        _updateResearchCount();
      });
    });

    grid.querySelectorAll('.doclib-research-card').forEach(card => {
      card.addEventListener('click', (e) => {
        if (card._suppressNextClick) { card._suppressNextClick = false; return; }
        if (e.target.closest('.doclib-research-delete') || e.target.closest('._res-cb') || e.target.closest('.doclib-chat-open-btn')) return;
        const rid = card.dataset.researchId;
        if (_researchSelectMode) {
          const cb = card.querySelector('._res-cb');
          if (cb) { cb.checked = !cb.checked; cb.dispatchEvent(new Event('change')); }
          return;
        }
        const item = _researchItems.find(r => r.id === rid);
        if (item) togglePreview(card, item);
      });
      attachLongPressMenu(card, '.doclib-research-delete');
    });

    grid.querySelectorAll('.doclib-research-delete').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const rid = btn.dataset.rid;
        showLibDropdown(btn, [
          { label: 'Open', action: () => _openResearchReport(rid) },
          {
            label: _researchArchivedView ? 'Restore' : 'Archive',
            action: async () => {
              const toArchived = !_researchArchivedView;
              const card = btn.closest('.doclib-research-card');
              if (card) { card.style.transition = 'opacity 0.25s, transform 0.25s'; card.style.opacity = '0'; card.style.transform = 'scale(0.95)'; }
              try { await fetch('/api/research/' + rid + '/archive?archived=' + toArchived, { method: 'POST', credentials: 'same-origin' }); } catch {}
              await new Promise(r => setTimeout(r, 200));
              _researchItems = _researchItems.filter(r => r.id !== rid);
              renderGrid();
              if (uiModule) uiModule.showToast(toArchived ? 'Archived' : 'Restored');
            },
          },
          {
            label: 'Delete',
            danger: true,
            action: async () => {
              const confirmFn = window.styledConfirm || uiModule?.styledConfirm;
              if (confirmFn) {
                if (!await confirmFn('Delete this research?', { confirmText: 'Delete', danger: true })) return;
              } else if (!window.confirm('Delete this research?')) {
                return;
              }
              const card = btn.closest('.doclib-research-card');
              if (card) {
                card.style.transition = 'opacity 0.25s, transform 0.25s';
                card.style.opacity = '0';
                card.style.transform = 'scale(0.95)';
              }
              await new Promise(r => setTimeout(r, 250));
              await fetch('/api/research/' + rid, { method: 'DELETE', credentials: 'same-origin' });
              _researchItems = _researchItems.filter(r => r.id !== rid);
              renderGrid();
            },
          },
        ], {
          onSelect: () => {
            _researchSelectMode = true;
            _researchSelected.add(rid);
            document.getElementById('doclib-research-bulk')?.classList.remove('hidden');
            renderGrid();
          },
        });
      });
    });

    appendInlineLoadMore(grid, total, _researchVisibleLimit, () => {
      _researchVisibleLimit += pageSize;
      renderGrid();
    });
  }

  function bindEvents() {
    const researchSortEl = document.getElementById('doclib-research-sort');
    if (researchSortEl) researchSortEl.addEventListener('change', () => renderGrid());

    const researchSearchEl = document.getElementById('doclib-research-search');
    if (researchSearchEl) {
      researchSearchEl.addEventListener('input', () => {
        _researchSearch = researchSearchEl.value.trim();
        renderGrid();
      });
    }

    document.getElementById('doclib-research-select-btn')?.addEventListener('click', () => {
      _researchSelectMode = !_researchSelectMode;
      _researchSelected.clear();
      document.getElementById('doclib-research-bulk')?.classList.toggle('hidden', !_researchSelectMode);
      renderGrid();
    });

    document.getElementById('doclib-research-tidy-btn')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const origHTML = btn.innerHTML;
      btn.disabled = true;
      btn.classList.add('spinning');
      btn.textContent = '';
      const sp = spinnerModule.create('', 'clean', 'whirlpool');
      const el = sp.createElement();
      el.style.position = 'relative';
      el.style.top = '1px';
      btn.appendChild(el);
      sp.start();
      try {
        const candidates = [];
        const needFetch = [];
        for (const r of _researchItems) {
          if ((r.source_count || 0) === 0) candidates.push(r);
          else needFetch.push(r);
        }
        const results = await Promise.all(needFetch.map(async r => {
          try {
            const res = await fetch('/api/research/detail/' + r.id, { credentials: 'same-origin' });
            if (!res.ok) return null;
            const d = await res.json();
            const body = (d.result || d.raw_report || '').trim();
            return body.length < 200 ? r : null;
          } catch { return null; }
        }));
        for (const r of results) if (r) candidates.push(r);
        if (candidates.length === 0) {
          if (uiModule) uiModule.showToast('Nothing to tidy');
          return;
        }
        await Promise.all(candidates.map(r => fetch('/api/research/' + r.id, { method: 'DELETE', credentials: 'same-origin' }).catch(() => {})));
        const ids = new Set(candidates.map(r => r.id));
        _researchItems = _researchItems.filter(r => !ids.has(r.id));
        renderGrid();
        if (uiModule) uiModule.showToast('Deleted ' + candidates.length);
      } finally {
        sp.stop();
        btn.disabled = false;
        btn.classList.remove('spinning');
        btn.innerHTML = origHTML;
      }
    });

    document.getElementById('doclib-research-archived-btn')?.addEventListener('click', (e) => {
      _researchArchivedView = !_researchArchivedView;
      e.currentTarget.classList.toggle('active', _researchArchivedView);
      e.currentTarget.title = _researchArchivedView ? 'Show active research' : 'Show archived research';
      if (_researchSelectMode) {
        _researchSelectMode = false;
        _researchSelected.clear();
        document.getElementById('doclib-research-bulk')?.classList.add('hidden');
      }
      load();
    });

    document.getElementById('doclib-research-bulk-cancel')?.addEventListener('click', () => {
      _researchSelectMode = false;
      _researchSelected.clear();
      document.getElementById('doclib-research-bulk')?.classList.add('hidden');
      renderGrid();
    });

    document.getElementById('doclib-research-select-all')?.addEventListener('change', () => {
      const allCb = document.getElementById('doclib-research-select-all');
      const newState = allCb?.checked;
      _researchItems.forEach(r => {
        if (newState) _researchSelected.add(r.id);
        else _researchSelected.delete(r.id);
      });
      _updateResearchCount();
      renderGrid();
    });

    document.getElementById('doclib-research-bulk-delete')?.addEventListener('click', async () => {
      const count = _researchSelected.size;
      if (!count) return;
      const confirmFn = window.styledConfirm || uiModule?.styledConfirm;
      if (confirmFn) {
        if (!await confirmFn(`Delete ${count} research report${count > 1 ? 's' : ''} permanently?`, { confirmText: 'Delete', danger: true })) return;
      } else if (!window.confirm(`Delete ${count} research report${count > 1 ? 's' : ''} permanently?`)) {
        return;
      }
      const grid = document.getElementById('doclib-research-grid');
      if (grid) {
        grid.querySelectorAll('.doclib-research-card').forEach(card => {
          if (_researchSelected.has(card.dataset.researchId)) {
            card.style.transition = 'opacity 0.25s, transform 0.25s';
            card.style.opacity = '0';
            card.style.transform = 'scale(0.95)';
          }
        });
      }
      await new Promise(r => setTimeout(r, 250));
      await Promise.all([..._researchSelected].map(rid => fetch('/api/research/' + rid, { method: 'DELETE', credentials: 'same-origin' })));
      _researchItems = _researchItems.filter(r => !_researchSelected.has(r.id));
      _researchSelected.clear();
      _researchSelectMode = false;
      document.getElementById('doclib-research-bulk')?.classList.add('hidden');
      renderGrid();
    });

    document.getElementById('doclib-research-bulk-archive')?.addEventListener('click', async () => {
      const count = _researchSelected.size;
      if (!count) return;
      const toArchived = !_researchArchivedView;
      const grid = document.getElementById('doclib-research-grid');
      if (grid) {
        grid.querySelectorAll('.doclib-research-card').forEach(card => {
          if (_researchSelected.has(card.dataset.researchId)) {
            card.style.transition = 'opacity 0.25s, transform 0.25s';
            card.style.opacity = '0';
            card.style.transform = 'scale(0.95)';
          }
        });
      }
      await new Promise(r => setTimeout(r, 250));
      await Promise.all([..._researchSelected].map(rid => fetch('/api/research/' + rid + '/archive?archived=' + toArchived, { method: 'POST', credentials: 'same-origin' })));
      _researchItems = _researchItems.filter(r => !_researchSelected.has(r.id));
      _researchSelected.clear();
      _researchSelectMode = false;
      document.getElementById('doclib-research-bulk')?.classList.add('hidden');
      renderGrid();
      if (uiModule) uiModule.showToast(toArchived ? 'Archived' : 'Restored');
    });
  }

  return {
    load,
    renderGrid,
    togglePreview,
    bindEvents,
  };
}
