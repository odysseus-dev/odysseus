// frontend/src/features/documents/ui/library/documentsView.js
/**
 * Document Library: Documents tab controller.
 * Owns document list state, search/sort/language filtering, pagination,
 * card presentation, inline full-content / PDF preview expansion, tidy,
 * file import trigger, and bulk-selection wiring.
 */

import spinnerModule from '/static/js/spinner.js';
import { debounceTrailing } from '/static/js/shared/platform/debounce.js';
import { topPortalZ } from '/static/js/toolWindowZOrder.js';
import {
  registerMenuDismiss,
  dismissOrRemove,
  bindExpandedCardDismiss,
  unbindExpandedCardDismiss,
} from '/static/js/escMenuStack.js';
import { SELECT_MENU_ICON } from '/static/js/actionMenuOrder.js';
import {
  attachLongPressMenu,
  formatLibraryRelativeTime,
  setLibraryCountChipContent,
  showLibDropdown,
} from './cardMenus.js';
import { createDocumentsSelection } from './documentsSelection.js';

export function highlightSearch(text, query, esc) {
  const escaped = esc(text || '');
  const q = (query || '').trim();
  if (!q) return escaped;
  const toks = [...new Set(q.split(/\s+/).filter(Boolean))]
    .sort((a, b) => b.length - a.length)
    .map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  if (!toks.length) return escaped;
  try {
    return escaped.replace(
      new RegExp(`(${toks.join('|')})`, 'gi'),
      '<mark class="doclib-search-hl">$1</mark>'
    );
  } catch {
    return escaped;
  }
}

export function createDocumentsView(deps) {
  const {
    getApiBase,
    esc,
    uiModule,
    sessionModule,
    langIcon,
    maybeCascadeGrid,
    actions,
    getCreateDocument,
    getNewDocument,
    openPanel,
    closeLibrary,
  } = deps;

  let _docs = [];
  let _total = 0;
  let _offset = 0;
  let _visibleLimit = 20;
  let _languages = {};
  let _sessionCount = 0;
  let _activeLanguage = null;
  let _sort = 'recent';
  let _search = '';
  let _archivedView = false;
  let _requestId = 0;
  let _loadState = 'loading';
  let _closed = false;

  const _searchDebounce = debounceTrailing((input) => {
    _search = input.value.trim();
    fetchDocuments(false);
  }, 300);

  const selection = createDocumentsSelection({
    getApiBase,
    getDocsList: () => _docs,
    isArchivedView: () => _archivedView,
    isClosed: () => _closed,
    renderGrid: () => renderGrid(),
    fetchDocuments: (append) => fetchDocuments(append),
    importDocument: (doc, opts) => actions.importDocument(doc, opts),
    uiModule,
  });

  function _apiBase() {
    return typeof getApiBase === 'function' ? getApiBase() : '';
  }

  function _hl(text) {
    return highlightSearch(text, _search, esc);
  }

  function resetForOpen() {
    _closed = false;
    _loadState = 'loading';
    _requestId++;
    selection.reset();
    _search = '';
    _activeLanguage = null;
    _sort = 'recent';
    _offset = 0;
    _docs = [];
    _visibleLimit = 20;
  }

  function cleanupOnClose() {
    _closed = true;
    selection.reset();
    _searchDebounce.cancel();
  }

  function collapseExpandedCard(card) {
    const grid = card.closest('.doclib-grid');
    const instant = card?.dataset?.spaceToggle === '1';
    unbindExpandedCardDismiss(card);
    card.classList.remove('doclib-card-expanded');
    if (grid) {
      grid.style.minHeight = '';
      grid.style.maxHeight = '';
    }
    const reader = card.querySelector('.doclib-card-reader');
    if (reader) reader.remove();

    if (grid && !instant) {
      const siblings = [...grid.querySelectorAll('.doclib-card')].filter(c => c !== card);
      siblings.forEach(s => { s.style.opacity = '0'; });
      requestAnimationFrame(() => {
        siblings.forEach(s => {
          s.style.transition = 'opacity 0.15s ease';
          s.style.opacity = '1';
        });
        setTimeout(() => { siblings.forEach(s => { s.style.transition = ''; s.style.opacity = ''; }); }, 200);
      });
    }
  }

  async function fetchDocuments(append) {
    if (_closed || (append && _loadState !== 'ready')) return;
    _loadState = 'loading';
    const requestId = ++_requestId;
    if (!_docs.length) renderGrid();
    if (!append) _offset = 0;
    const params = new URLSearchParams({
      sort: _sort,
      offset: String(_offset),
      limit: '50',
    });
    if (_search) params.set('search', _search);
    if (_activeLanguage) params.set('language', _activeLanguage);
    if (_archivedView) params.set('archived', 'true');

    try {
      const res = await fetch(`${_apiBase()}/api/documents/library?${params}`);
      if (!res.ok) throw new Error(res.statusText);
      const data = await res.json();
      if (_closed || requestId !== _requestId) return;
      if (!Array.isArray(data?.documents)) throw new Error('Invalid document list');
      _loadState = 'ready';

      if (append) {
        _docs = _docs.concat(data.documents);
      } else {
        _docs = data.documents;
        _visibleLimit = 20;
      }
      _total = data.total;
      _languages = data.languages || {};
      const all = document.getElementById('doclib-select-all');
      if (all) all.checked = _docs.length > 0 && _docs.every(doc => selection.has(doc.id));
      _sessionCount = data.session_count;

      renderStats();
      renderLangChips();
      renderGrid();
      renderLoadMore();
    } catch (e) {
      if (_closed || requestId !== _requestId) return;
      console.error('Library fetch error:', e);
      if (append) {
        _loadState = 'ready';
        uiModule?.showToast('Could not load more documents. Please try again.');
        return;
      }
      _loadState = 'error';
      renderGrid();
    }
  }

  function renderStats() {
    const el = document.getElementById('doclib-stats');
    if (!el) return;
    const totalAll = Object.values(_languages).reduce((a, b) => a + b, 0);
    if (_search || _activeLanguage) {
      el.textContent = `${_total} of ${totalAll} document${totalAll !== 1 ? 's' : ''}`;
    } else {
      el.textContent = `${totalAll} document${totalAll !== 1 ? 's' : ''}`;
    }
  }

  function renderLangChips() {
    const wrap = document.getElementById('doclib-chips');
    if (!wrap) return;
    wrap.replaceChildren();
    const totalAll = Object.values(_languages).reduce((a, b) => a + b, 0);
    if (totalAll === 0) return;

    const allChip = document.createElement('button');
    allChip.className = 'skills-summary-chip' + (!_activeLanguage ? ' active' : '');
    setLibraryCountChipContent(allChip, 'All', totalAll);
    allChip.addEventListener('click', () => {
      if (selection.isSelectMode()) {
        selection.selectAllLoaded();
        return;
      }
      _activeLanguage = null;
      fetchDocuments(false);
    });
    wrap.appendChild(allChip);

    const sorted = Object.entries(_languages).sort((a, b) => b[1] - a[1]);
    for (const [lang, count] of sorted) {
      const chip = document.createElement('button');
      chip.className = 'skills-summary-chip' + (_activeLanguage === lang ? ' active' : '');
      setLibraryCountChipContent(chip, lang, count);
      chip.addEventListener('click', () => {
        _activeLanguage = lang;
        fetchDocuments(false);
      });
      wrap.appendChild(chip);
    }
  }

  function removeDocumentFromState(docId) {
    if (_closed) return;
    const removed = _docs.find(d => String(d.id) === String(docId));
    _docs = _docs.filter(d => String(d.id) !== String(docId));
    selection.remove(docId);
    _total = Math.max(0, _total - 1);

    const lang = removed && (removed.language || 'text');
    if (lang && Object.prototype.hasOwnProperty.call(_languages, lang)) {
      const next = Math.max(0, Number(_languages[lang] || 0) - 1);
      if (next > 0) {
        _languages[lang] = next;
      } else {
        delete _languages[lang];
      }
    }

    renderStats();
    renderLangChips();
    selection.updateBulkCount();
  }

  function renderLoadMore() {
    if (_closed) return;
    const legacy = document.getElementById('doclib-load-more');
    if (legacy) legacy.style.display = 'none';
  }

  function renderGrid() {
    if (_closed) return;
    const grid = document.getElementById('doclib-grid');
    if (!grid) return;
    document.querySelectorAll('.doclib-card-dropdown').forEach(dismissOrRemove);
    grid.innerHTML = '';
    if (grid.parentElement) {
      grid.parentElement.querySelectorAll(':scope > .doclib-inline-load-more').forEach(b => b.remove());
    }

    if (_loadState === 'error') {
      const message = document.createElement('div');
      message.className = 'lib-loading-row';
      message.style.color = 'var(--fg)';
      message.setAttribute('role', 'status');
      message.textContent = _docs.length
        ? 'Refresh failed. Showing previous results.'
        : 'Could not load documents.';
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'memory-toolbar-btn';
      retry.textContent = 'Retry';
      retry.addEventListener('click', () => {
        retry.disabled = true;
        fetchDocuments(false);
      });
      message.appendChild(retry);
      grid.appendChild(message);
      if (!_docs.length) return;
    }
    if (_docs.length === 0) {
      if (_loadState === 'loading') {
        grid.appendChild(spinnerModule.createLoadingRow());
      } else if (_search || _activeLanguage) {
        grid.innerHTML = '<div class="doclib-empty">No documents match your search.</div>';
      } else {
        const impIco = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin:0 4px;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>';
        grid.innerHTML =
          '<div class="doclib-empty" style="display:flex;align-items:center;justify-content:center;gap:8px;flex-wrap:wrap;">' +
            '<span>No documents yet</span>' +
            '<span style="opacity:0.7;font-size:11px;">' +
              '<a href="#" data-doclib-import style="color:var(--accent,var(--red));text-decoration:underline;">Import' + impIco + '</a>' +
              ' &middot; or create one in a session' +
            '</span>' +
          '</div>';
        grid.querySelector('[data-doclib-import]')?.addEventListener('click', (e) => {
          e.preventDefault();
          document.getElementById('doclib-import-file-btn')?.click();
        });
      }
      return;
    }
    maybeCascadeGrid(grid, 'documents');

    const shown = _docs.slice(0, _visibleLimit);
    for (const doc of shown) {
      grid.appendChild(createCard(doc));
    }

    const shownCount = shown.length;
    if (shownCount < _total && _loadState !== 'error') {
      const btn = document.createElement('button');
      btn.className = 'doclib-load-more doclib-inline-load-more';
      btn.id = 'doclib-docs-load-more';
      btn.textContent = `Load more (${shownCount} of ${_total})`;
      btn.addEventListener('click', async () => {
        if (_loadState !== 'ready') return;
        _visibleLimit += 20;
        if (_visibleLimit > _docs.length && _docs.length < _total) {
          _offset = _docs.length;
          await fetchDocuments(true);
        } else {
          renderGrid();
        }
      });
      grid.parentElement.appendChild(btn);
    }
  }

  function createCard(doc) {
    const card = document.createElement('div');
    card.className = 'doclib-card memory-item';
    card.dataset.docId = doc.id;
    if (selection.isSelectMode() && selection.has(doc.id)) {
      card.classList.add('selected');
    }

    if (selection.isSelectMode()) {
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'memory-select-cb';
      cb.checked = selection.has(doc.id);
      cb.addEventListener('click', (e) => e.stopPropagation());
      cb.addEventListener('change', () => {
        selection.toggleSelectItem(doc.id);
        card.classList.toggle('selected', selection.has(doc.id));
        const selectAllEl = document.getElementById('doclib-select-all');
        if (selectAllEl) selectAllEl.checked = _docs.every(d => selection.has(d.id));
      });
      card.appendChild(cb);
    }

    const content = document.createElement('div');
    content.style.cssText = 'flex:1;min-width:0;';

    const titleRow = document.createElement('div');
    titleRow.style.cssText = 'display:flex;align-items:center;gap:6px;width:100%;';
    const titleEl = document.createElement('span');
    titleEl.className = 'memory-item-title';
    titleEl.style.cssText = 'display:block;flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
    const genDocIcon = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px;opacity:0.4;flex-shrink:0;"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>';
    const langSvg = doc.language && doc.language !== 'text'
      ? langIcon(doc.language, 12, { style: 'vertical-align:-2px;margin-right:4px;opacity:0.55;flex-shrink:0;color:currentColor;' })
      : '';
    titleEl.innerHTML = (langSvg || genDocIcon) + _hl(doc.title || 'Untitled');
    titleRow.appendChild(titleEl);

    const verBadge = document.createElement('span');
    verBadge.style.cssText = 'font-size:9px;padding:1px 6px;border-radius:8px;background:color-mix(in srgb, var(--red) 15%, transparent);border:1px solid color-mix(in srgb, var(--red) 40%, transparent);color:var(--red);flex-shrink:0;';
    verBadge.textContent = 'v' + (doc.version_count || 1);
    titleRow.appendChild(verBadge);

    const chevron = document.createElement('span');
    chevron.className = 'doclib-card-chevron';
    chevron.style.cssText = 'margin-left:auto;flex:0 0 auto;';
    chevron.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';
    content.appendChild(titleRow);

    const meta = document.createElement('div');
    meta.className = 'memory-item-meta';
    meta.style.cssText = 'font-size:10px;opacity:0.55;margin-top:2px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;';
    const metaEsc = (s) => (uiModule?.esc ? uiModule.esc(String(s || '')) : esc(String(s || '')));
    const pieces = [];
    if (doc.session_name) pieces.push(`<span>${metaEsc(doc.session_name)}</span>`);
    if (doc.language && doc.language !== 'text') {
      pieces.push(`<span>${metaEsc(doc.language)}</span>`);
    }
    pieces.push(`<span>${metaEsc(formatLibraryRelativeTime(doc.updated_at))}</span>`);
    meta.innerHTML = pieces.join('<span style="opacity:0.5;">\u00b7</span>');
    content.appendChild(meta);

    const actionsWrap = document.createElement('div');
    actionsWrap.className = 'memory-item-actions';
    actionsWrap.style.cssText = 'flex:0 0 auto;margin-left:0;';
    const menuWrap = document.createElement('span');
    menuWrap.className = 'doclib-card-menu-wrap';
    menuWrap.style.position = 'relative';

    const menuBtn = document.createElement('button');
    menuBtn.className = 'memory-item-btn';
    menuBtn.title = 'Actions';
    menuBtn.style.position = 'relative';
    menuBtn.style.top = '-2px';
    menuBtn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg>';

    let _cardUnreg = () => {};
    let _cardDocClick = null;

    const dropdown = document.createElement('div');
    dropdown.className = 'dropdown session-dropdown-menu doclib-card-dropdown';
    dropdown.style.cssText = 'display:none;position:absolute;top:100%;right:0;z-index:1000;min-width:0;width:max-content;padding:4px;background:var(--panel);border:1px solid var(--border);border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,0.3);backdrop-filter:blur(12px);font-size:12px;';

    function hideCardDropdown() {
      _cardUnreg();
      _cardUnreg = () => {};
      if (_cardDocClick) { document.removeEventListener('click', _cardDocClick, true); _cardDocClick = null; }
      dropdown.style.display = 'none';
      if (dropdown.parentElement === document.body) menuWrap.appendChild(dropdown);
    }
    dropdown._dismiss = hideCardDropdown;

    menuBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      if (selection.isSelectMode()) {
        selection.toggleCardSelection(card, doc.id);
        return;
      }
      if (window.innerWidth <= 768) {
        const items = [
          {
            label: doc.session_id ? 'Open in original' : 'Open document',
            icon: 'open',
            action: () => doc.session_id ? actions.openInSession(doc) : actions.openDocument(doc),
          },
          { label: 'Open in new chat', icon: 'copy', action: () => actions.importDocument(doc, { newSession: true }) },
        ];
        showLibDropdown(menuBtn, items, {
          onSelect: () => {
            selection.enterSelectMode();
            selection.add(doc.id);
            selection.updateBulkCount();
            renderGrid();
          },
        });
        return;
      }
      const existingDd = menuWrap.querySelector('.doclib-card-dropdown') || document.body.querySelector('.doclib-card-dropdown[data-owner="' + CSS.escape(doc.id) + '"]');
      if (existingDd) {
        const isOpen = existingDd.style.display !== 'none' && existingDd.parentElement === document.body;
        if (isOpen) {
          hideCardDropdown();
        } else {
          const rect = menuBtn.getBoundingClientRect();
          document.body.appendChild(existingDd);
          existingDd.dataset.owner = doc.id;
          existingDd.style.cssText = `position:fixed;z-index:${topPortalZ()};min-width:0;width:max-content;padding:4px;background:var(--panel);border:1px solid var(--border);border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,0.3);backdrop-filter:blur(12px);font-size:12px;display:block;`;
          existingDd.style.top = (rect.bottom + 4) + 'px';
          existingDd.style.left = 'auto';
          existingDd.style.right = (window.innerWidth - rect.right) + 'px';
          requestAnimationFrame(() => {
            const mr = existingDd.getBoundingClientRect();
            if (mr.bottom > window.innerHeight - 8) existingDd.style.top = (rect.top - mr.height - 4) + 'px';
            if (mr.left < 8) { existingDd.style.left = '8px'; existingDd.style.right = 'auto'; }
          });
          _cardDocClick = (ev) => {
            if (!existingDd.contains(ev.target) && !menuWrap.contains(ev.target)) hideCardDropdown();
          };
          setTimeout(() => document.addEventListener('click', _cardDocClick, true), 0);
          _cardUnreg = registerMenuDismiss(hideCardDropdown);
        }
      }
    });
    menuWrap.appendChild(menuBtn);

    const di = (svg) => `<span class="dropdown-icon">${svg}</span>`;
    const openIco = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>';

    const openItem = document.createElement('button');
    openItem.className = 'dropdown-item-compact';
    openItem.style.cssText = 'background:none;border:none;width:100%;';
    openItem.innerHTML = di(openIco) + '<span>Open</span>';
    if (doc.session_id) {
      openItem.addEventListener('click', (e) => { e.stopPropagation(); hideCardDropdown(); actions.openInSession(doc); });
    } else {
      openItem.title = 'Open in the editor';
      openItem.addEventListener('click', (e) => { e.stopPropagation(); hideCardDropdown(); actions.openDocument(doc); });
    }
    dropdown.appendChild(openItem);

    const selectItem = document.createElement('button');
    selectItem.className = 'dropdown-item-compact';
    selectItem.style.cssText = 'background:none;border:none;width:100%;';
    selectItem.innerHTML = di(SELECT_MENU_ICON) + '<span>Select</span>';
    selectItem.addEventListener('click', (e) => {
      e.stopPropagation();
      hideCardDropdown();
      selection.enterSelectMode();
      selection.add(doc.id);
      selection.updateBulkCount();
      renderGrid();
    });

    const cloneIco = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
    const cloneItem = document.createElement('button');
    cloneItem.className = 'dropdown-item-compact';
    cloneItem.style.cssText = 'background:none;border:none;width:100%;';
    cloneItem.innerHTML = di(cloneIco) + '<span>Copy to session</span>';
    cloneItem.title = 'Copy to current session';
    cloneItem.addEventListener('click', (e) => { e.stopPropagation(); hideCardDropdown(); actions.importDocument(doc); });
    dropdown.appendChild(cloneItem);

    const exportIco = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';
    const exportItem = document.createElement('button');
    exportItem.type = 'button';
    exportItem.className = 'dropdown-item-compact';
    exportItem.style.cssText = 'background:none;border:none;width:100%;';
    exportItem.innerHTML = di(exportIco) + '<span>Export</span>';
    const exportDocumentFile = async (format = 'original') => {
      hideCardDropdown();
      await actions.exportDocumentFile(doc, format);
    };
    exportItem.addEventListener('click', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      await exportDocumentFile();
    });
    dropdown.appendChild(exportItem);
    dropdown.appendChild(selectItem);

    const archiveIco = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>';
    const archiveItem = document.createElement('button');
    archiveItem.className = 'dropdown-item-compact';
    archiveItem.style.cssText = 'background:none;border:none;width:100%;';
    archiveItem.innerHTML = di(archiveIco) + `<span>${_archivedView ? 'Restore' : 'Archive'}</span>`;
    archiveItem.title = _archivedView ? 'Restore to active documents' : 'Archive (hide from the main list)';
    archiveItem.addEventListener('click', async (e) => {
      e.stopPropagation();
      hideCardDropdown();
      await actions.archiveSingle(doc.id, !_archivedView, (id) => {
        removeDocumentFromState(id);
        renderGrid();
      });
    });
    const actionDivider = document.createElement('div');
    actionDivider.className = 'dropdown-divider';
    dropdown.appendChild(actionDivider);
    dropdown.appendChild(archiveItem);

    const deleteIco = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>';
    const deleteItem = document.createElement('button');
    deleteItem.className = 'dropdown-item-compact dropdown-item-danger';
    deleteItem.style.cssText = 'background:none;border:none;width:100%;';
    deleteItem.innerHTML = di(deleteIco) + '<span>Delete</span>';
    deleteItem.addEventListener('click', (e) => {
      e.stopPropagation();
      hideCardDropdown();
      actions.deleteSingle(doc.id, card, removeDocumentFromState);
    });
    dropdown.appendChild(deleteItem);

    menuWrap.appendChild(dropdown);
    actionsWrap.appendChild(menuWrap);

    const visibleHeader = document.createElement('div');
    visibleHeader.className = 'doclib-document-header';
    visibleHeader.style.cssText = 'display:flex;align-items:center;width:100%;gap:6px;';
    visibleHeader.appendChild(content);
    visibleHeader.appendChild(actionsWrap);
    visibleHeader.appendChild(chevron);
    card.appendChild(visibleHeader);

    if (!document.getElementById('doclib-card-styles')) {
      const s = document.createElement('style');
      s.id = 'doclib-card-styles';
      s.textContent = `.doclib-card:hover .doclib-card-icon-btn{opacity:.4}.doclib-card-icon-btn:hover{opacity:1!important}.doclib-card-text-btn{background:none;border:1px solid var(--border);color:var(--fg-muted);font-size:10px;padding:3px 8px;border-radius:4px;cursor:pointer;transition:border-color .15s,color .15s}.doclib-card-text-btn:hover{border-color:var(--accent,var(--red));color:var(--accent,var(--red))}.doclib-card-text-btn-danger{border-color:var(--color-danger,#e06c75)!important;color:var(--color-danger,#e06c75)!important}.doclib-card-text-btn-danger:hover{border-color:#ff4d4d!important;color:#ff4d4d!important}.doclib-card-chevron{display:inline-flex;align-items:center;justify-content:center;align-self:center;opacity:0.6;transition:transform .15s ease;flex-shrink:0;height:14px;line-height:0;transform:rotate(0deg)}.doclib-card-expanded .doclib-card-chevron{transform:rotate(180deg)}.doclib-card-chevron svg{display:block}`;
      document.head.appendChild(s);
    }

    const preview = document.createElement('div');
    preview.className = 'doclib-card-preview';
    const pre = document.createElement('pre');
    const code = document.createElement('code');
    try {
      if (doc.language && doc.language !== 'text' && window.hljs && !_search) {
        code.innerHTML = window.hljs.highlight(doc.preview || '', { language: doc.language }).value;
      } else if (_search) {
        code.innerHTML = _hl(doc.preview || '');
      } else {
        code.textContent = doc.preview || '';
      }
    } catch {
      code.textContent = doc.preview || '';
    }
    pre.appendChild(code);
    preview.appendChild(pre);

    const expandedActions = document.createElement('div');
    expandedActions.className = 'doclib-card-expanded-actions';

    const openBtn = document.createElement('button');
    openBtn.className = 'doclib-card-text-btn doclib-card-action-btn doclib-expanded-open-btn';
    openBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><path d="M5 12h14M13 5l7 7-7 7"/></svg>Open';
    openBtn.title = 'Open document';
    openBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      if (window.innerWidth <= 768) {
        showLibDropdown(openBtn, [
          {
            label: doc.session_id ? 'Open in original' : 'Open document',
            icon: 'open',
            action: () => doc.session_id ? actions.openInSession(doc) : actions.openDocument(doc),
          },
          { label: 'Open in new chat', icon: 'copy', action: () => actions.importDocument(doc, { newSession: true }) },
        ]);
      } else if (doc.session_id) {
        actions.openInSession(doc);
      } else {
        actions.openDocument(doc);
      }
    });

    const cloneBtn = document.createElement('button');
    cloneBtn.className = 'doclib-card-text-btn doclib-card-action-btn doclib-expanded-clone-btn';
    cloneBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>Copy to session';
    cloneBtn.title = 'Copy to current session';
    cloneBtn.addEventListener('click', (e) => { e.stopPropagation(); actions.importDocument(doc); });

    const expandedExportBtn = document.createElement('button');
    expandedExportBtn.type = 'button';
    expandedExportBtn.className = 'doclib-card-text-btn doclib-card-action-btn doclib-expanded-export-btn';
    expandedExportBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>Export';
    expandedExportBtn.title = 'Export — save to this computer';
    expandedExportBtn.addEventListener('click', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      await exportDocumentFile();
    });

    const deleteBtn = document.createElement('button');
    deleteBtn.className = 'doclib-card-text-btn doclib-card-action-btn doclib-card-text-btn-danger doclib-expanded-delete-btn';
    deleteBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>Delete';
    deleteBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      actions.deleteSingle(doc.id, card, removeDocumentFromState);
    });

    const archiveBtn = document.createElement('button');
    archiveBtn.className = 'doclib-card-text-btn doclib-card-action-btn doclib-expanded-archive-btn';
    archiveBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>' + (_archivedView ? 'Restore' : 'Archive');
    archiveBtn.title = _archivedView ? 'Restore to active documents' : 'Archive (hide from the main list)';
    archiveBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      await actions.archiveSingle(doc.id, !_archivedView, (id) => {
        removeDocumentFromState(id);
        renderGrid();
      });
    });

    const leftGroup = document.createElement('div');
    leftGroup.className = 'doclib-action-group';
    const btnRow = document.createElement('div');
    btnRow.className = 'doclib-action-btn-row';
    btnRow.appendChild(expandedExportBtn);
    btnRow.appendChild(cloneBtn);
    btnRow.appendChild(openBtn);
    leftGroup.appendChild(btnRow);
    deleteBtn.style.cssText += ';position:relative;left:-8px;';
    archiveBtn.style.cssText += ';position:relative;left:-8px;';
    expandedActions.appendChild(deleteBtn);
    expandedActions.appendChild(archiveBtn);
    expandedActions.appendChild(leftGroup);

    const mobileMoreBtn = document.createElement('button');
    mobileMoreBtn.type = 'button';
    mobileMoreBtn.className = 'doclib-card-text-btn doclib-card-action-btn doclib-expanded-mobile-more';
    mobileMoreBtn.title = 'Document actions';
    mobileMoreBtn.setAttribute('aria-label', 'Document actions');
    mobileMoreBtn.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg>';
    mobileMoreBtn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      showLibDropdown(mobileMoreBtn, [
        {
          label: 'Export file ›',
          icon: 'export',
          action: () => {
            const formatItems = [
              { label: 'Original format', icon: 'export', action: () => expandedExportBtn.click() },
              { label: 'Markdown (.md)', action: () => exportDocumentFile('markdown') },
              { label: 'Plain text (.txt)', action: () => exportDocumentFile('text') },
            ];
            const language = String(doc.language || '').toLowerCase();
            if (language === 'docx' || language === 'pdf') {
              formatItems.push(
                { label: 'PDF (.pdf)', action: () => exportDocumentFile('pdf') },
                { label: 'Word (.docx)', action: () => exportDocumentFile('docx') },
              );
            }
            showLibDropdown(mobileMoreBtn, formatItems);
          },
        },
        {
          label: _archivedView ? 'Restore document' : 'Archive document',
          icon: _archivedView ? 'restore' : 'archive',
          action: () => archiveBtn.click(),
        },
        { label: 'Delete document', icon: 'delete', danger: true, action: () => deleteBtn.click() },
      ]);
    });
    expandedActions.appendChild(mobileMoreBtn);

    preview.appendChild(expandedActions);
    card.appendChild(preview);

    card.addEventListener('click', (e) => {
      if (card._suppressNextClick) { card._suppressNextClick = false; return; }
      if (selection.isSelectMode()) {
        if (e.target.closest('.memory-select-cb, .doclib-card-menu-wrap')) return;
        selection.toggleCardSelection(card, doc.id);
      } else {
        expandCard(card, doc);
      }
    });
    attachLongPressMenu(card, '.memory-item-btn');
    return card;
  }

  async function expandCard(card, doc) {
    const grid = card.closest('.doclib-grid');
    const instant = card?.dataset?.spaceToggle === '1';

    if (card.classList.contains('doclib-card-expanded')) {
      collapseExpandedCard(card);
      return;
    }

    if (grid) {
      grid.querySelectorAll('.doclib-card-expanded').forEach(c => collapseExpandedCard(c));
    }

    const siblings = grid ? [...grid.querySelectorAll('.doclib-card')].filter(c => c !== card) : [];
    siblings.forEach(s => { s.style.opacity = '1'; });
    if (!instant) {
      if (siblings.length) siblings[0].offsetHeight;
      siblings.forEach(s => { s.style.transition = 'opacity 0.12s ease'; s.style.opacity = '0'; });
    }

    const isMobile = window.innerWidth <= 768;
    const toolbar = grid ? grid.closest('.admin-card')?.querySelector('.memory-toolbar') : null;
    const toolbarH = toolbar ? toolbar.offsetHeight : 0;
    if (grid && !isMobile) {
      grid.style.minHeight = (grid.offsetHeight + toolbarH) + 'px';
      grid.style.maxHeight = (grid.offsetHeight + toolbarH) + 'px';
    }

    if (!instant) await new Promise(r => setTimeout(r, 120));

    card.classList.add('doclib-card-expanded');
    bindExpandedCardDismiss(card, () => collapseExpandedCard(card));
    if (grid) grid.scrollTop = 0;

    siblings.forEach(s => { s.style.transition = ''; s.style.opacity = ''; });

    const preview = card.querySelector('.doclib-card-preview');
    if (!preview) return;

    const actionsBar = preview.querySelector('.doclib-card-expanded-actions');
    const existingPre = preview.querySelector('pre');

    try {
      const res = await fetch(`${_apiBase()}/api/document/${doc.id}`);
      if (!res.ok) throw new Error('Failed');
      const full = await res.json();
      const content = full.current_content || '';
      const lang = full.language || doc.language || 'text';

      const isPdfDoc = /<!--\s*pdf_(?:form_)?source\s+upload_id="[^"]+"/.test(content);
      const existingFrame = preview.querySelector('.doclib-card-pdf-frame');

      if (isPdfDoc) {
        const frame = document.createElement('iframe');
        frame.className = 'doclib-card-pdf-frame';
        frame.src = `${_apiBase()}/api/document/${doc.id}/render-pdf?t=${Date.now()}`;
        frame.style.cssText = 'width:100%;height:60vh;border:1px solid var(--border);border-radius:6px;background:var(--bg);opacity:0;transition:opacity 0.15s ease;';
        if (existingPre) existingPre.remove();
        if (existingFrame) existingFrame.remove();
        preview.insertBefore(frame, preview.firstChild);
        if (actionsBar && !preview.contains(actionsBar)) preview.appendChild(actionsBar);
        requestAnimationFrame(() => { frame.style.opacity = '1'; });
        return;
      }

      const pre = document.createElement('pre');
      const code = document.createElement('code');
      const HL_CAP = 20000;
      try {
        if (lang && lang !== 'text' && lang !== 'markdown' && window.hljs && content.length <= HL_CAP) {
          code.innerHTML = window.hljs.highlight(content, { language: lang }).value;
        } else {
          code.textContent = content;
        }
      } catch {
        code.textContent = content;
      }
      pre.appendChild(code);

      if (existingPre) existingPre.remove();
      if (existingFrame) existingFrame.remove();
      pre.style.opacity = '0';
      preview.insertBefore(pre, preview.firstChild);
      if (actionsBar && !preview.contains(actionsBar)) preview.appendChild(actionsBar);
      requestAnimationFrame(() => {
        pre.style.transition = 'opacity 0.15s ease';
        pre.style.opacity = '1';
      });
    } catch {
      if (!existingPre) {
        preview.innerHTML = '<div style="padding:8px;color:var(--color-error);font-size:10px;">Failed to load</div>';
      }
      if (actionsBar && !preview.contains(actionsBar)) preview.appendChild(actionsBar);
    }
  }

  function bindEvents(modal) {
    const searchInput = document.getElementById('doclib-search');
    if (searchInput) {
      searchInput.addEventListener('input', () => {
        _searchDebounce(searchInput);
      });
    }

    document.getElementById('doclib-sort')?.addEventListener('change', (e) => {
      _sort = e.target.value;
      fetchDocuments(false);
    });

    document.getElementById('doclib-load-more')?.addEventListener('click', () => {
      _offset = _docs.length;
      fetchDocuments(true);
    });

    const grid = document.getElementById('doclib-grid');
    if (grid) {
      grid.addEventListener('scroll', () => renderLoadMore());
      if (typeof ResizeObserver !== 'undefined') {
        new ResizeObserver(() => renderLoadMore()).observe(grid);
      }
    }

    const importFileBtn = document.getElementById('doclib-import-file-btn');
    const fileInput = document.getElementById('doclib-file-input');
    if (importFileBtn && fileInput) {
      importFileBtn.addEventListener('click', () => fileInput.click());
      fileInput.addEventListener('change', async () => {
        if (fileInput.files.length === 0) return;
        const files = Array.from(fileInput.files);
        fileInput.value = '';
        const orig = importFileBtn.innerHTML;
        importFileBtn.disabled = true;
        let sp = null;
        try {
          sp = spinnerModule.createWhirlpool(12);
          sp.element.style.cssText = 'width:12px;height:12px;margin:0 4px 0 0;display:inline-block;vertical-align:middle;position:relative;top:-2px;';
          importFileBtn.innerHTML = '';
          importFileBtn.appendChild(sp.element);
          importFileBtn.appendChild(document.createTextNode('Import'));
        } catch {}
        try {
          await actions.importFiles(files, () => fetchDocuments(false));
        } finally {
          try { sp && sp.stop(); } catch {}
          importFileBtn.innerHTML = orig;
          importFileBtn.disabled = false;
        }
      });
    }

    const createBtn = document.getElementById('doclib-create-btn');
    if (createBtn) {
      createBtn.addEventListener('click', async () => {
        try {
          const newDocFn = getNewDocument?.();
          if (newDocFn) {
            await newDocFn();
          } else {
            const sessionId = sessionModule && sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId();
            if (!sessionId) throw new Error('No active session');
            const createDocFn = getCreateDocument?.();
            await createDocFn(sessionId);
          }
          closeLibrary();
          setTimeout(() => openPanel(), 50);
        } catch (e) {
          console.error('Failed to create document:', e);
          if (uiModule) uiModule.showError('Failed to create document');
        }
      });
    }


    const tidyBtn = document.getElementById('doclib-tidy-btn');
    if (tidyBtn) {
      tidyBtn.addEventListener('click', async () => {
        tidyBtn.disabled = true;
        tidyBtn.classList.add('spinning');
        const origHTML = tidyBtn.innerHTML;
        tidyBtn.textContent = '';
        const spinner = spinnerModule.create('', 'clean', 'whirlpool');
        const spEl = spinner.createElement();
        spEl.style.position = 'relative';
        spEl.style.top = '1px';
        tidyBtn.appendChild(spEl);
        spinner.start();

        let totalDeleted = 0;
        let totalFixed = 0;
        let aiMessage = '';
        try {
          const [res1] = await Promise.all([
            fetch(`${_apiBase()}/api/documents/tidy`, { method: 'POST' }),
            new Promise(r => setTimeout(r, 600)),
          ]);
          if (res1.ok) {
            const d1 = await res1.json();
            totalDeleted += d1.deleted || 0;
            totalFixed += d1.fixed_titles || 0;
          }

          try {
            const res2 = await fetch(`${_apiBase()}/api/documents/ai-tidy`, { method: 'POST' });
            if (res2.ok) {
              const d2 = await res2.json();
              totalDeleted += d2.deleted || 0;
              if (d2.message) aiMessage = d2.message;
            }
          } catch {}

          spinner.destroy();

          if (totalDeleted === 0 && totalFixed === 0) {
            tidyBtn.innerHTML = '<span style="opacity:0.7">Already tidy</span>';
          } else {
            const msg = aiMessage || `Removed ${totalDeleted} document${totalDeleted !== 1 ? 's' : ''}`;
            if (uiModule) uiModule.showToast(msg);
            fetchDocuments(false);
          }
          setTimeout(() => {
            tidyBtn.innerHTML = origHTML;
            tidyBtn.disabled = false;
            tidyBtn.classList.remove('spinning');
          }, 1500);
        } catch (e) {
          spinner.destroy();
          console.error('Document tidy failed:', e);
          if (uiModule) uiModule.showToast('Tidy failed');
          tidyBtn.disabled = false;
          tidyBtn.classList.remove('spinning');
          tidyBtn.innerHTML = origHTML;
        }
      });
    }

    const selectBtn = document.getElementById('doclib-select-btn');
    if (selectBtn) {
      selectBtn.addEventListener('click', () => {
        if (selection.isSelectMode()) selection.exitSelectMode();
        else selection.enterSelectMode();
      });
    }

    const selectAll = document.getElementById('doclib-select-all');
    if (selectAll) selectAll.addEventListener('change', selection.toggleSelectAll);

    const bulkCheckLabel = modal.querySelector('.memory-bulk-check-all');
    if (bulkCheckLabel && selectAll) {
      bulkCheckLabel.addEventListener('click', (e) => {
        if (e.target === selectAll) return;
        e.preventDefault();
        selectAll.checked = !selectAll.checked;
        selection.toggleSelectAll();
      });
    }
    const selectedCountEl = document.getElementById('doclib-selected-count');
    if (selectedCountEl && selectAll) {
      selectedCountEl.style.cursor = 'pointer';
      selectedCountEl.addEventListener('click', () => {
        selectAll.checked = !selectAll.checked;
        selection.toggleSelectAll();
      });
    }

    const bulkActionsBtn = document.getElementById('doclib-bulk-actions');
    if (bulkActionsBtn) {
      bulkActionsBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (selection.size() === 0) {
          if (uiModule) uiModule.showToast('Select documents first');
          return;
        }
        showLibDropdown(e.currentTarget, [
          { label: _archivedView ? 'Restore' : 'Archive', icon: _archivedView ? 'restore' : 'archive', action: selection.bulkArchive },
          { label: 'Clone', icon: 'clone', action: selection.bulkClone },
          { label: 'Export', icon: 'open', action: selection.bulkExport },
        ], { onCancel: selection.exitSelectMode });
      });
    }

    document.getElementById('doclib-bulk-delete')?.addEventListener('click', selection.bulkDelete);
    document.getElementById('doclib-bulk-cancel')?.addEventListener('click', selection.exitSelectMode);
  }

  return {
    resetForOpen,
    cleanupOnClose,
    fetchDocuments,
    removeDocumentFromState,
    renderStats,
    renderLangChips,
    renderGrid,
    renderLoadMore,
    collapseExpandedCard,
    bindEvents,
    selection,
  };
}
