// frontend/src/features/documents/ui/library/documentsSelection.js
/**
 * Document Library: Documents tab selection state and bulk actions
 * (delete with confirmed-batch snapshot isolation, archive/restore, clone, export).
 */

import { downloadBlob } from '/static/js/shared/platform/downloads.js';
import { DOCUMENT_EXPORT_EXT_MAP, documentExport } from './documentActions.js';

export function createDocumentsSelection(deps) {
  const {
    getApiBase,
    getDocsList,
    isArchivedView,
    renderGrid,
    fetchDocuments,
    importDocument,
    uiModule,
  } = deps;

  let _selectMode = false;
  const _selectedIds = new Set();

  function _apiBase() {
    return typeof getApiBase === 'function' ? getApiBase() : '';
  }

  function isSelectMode() {
    return _selectMode;
  }

  function has(id) {
    return _selectedIds.has(id);
  }

  function add(id) {
    _selectedIds.add(id);
  }

  function remove(id) {
    _selectedIds.delete(id);
  }

  function size() {
    return _selectedIds.size;
  }

  function reset() {
    _selectMode = false;
    _selectedIds.clear();
  }

  function updateBulkCount() {
    const countEl = document.getElementById('doclib-selected-count');
    const actionsBtn = document.getElementById('doclib-bulk-actions');
    if (countEl) countEl.textContent = `${_selectedIds.size} Selected`;
    if (actionsBtn) actionsBtn.style.color = _selectedIds.size > 0 ? 'var(--fg)' : '';
    const deleteBtn = document.getElementById('doclib-bulk-delete');
    const exportBtn = document.getElementById('doclib-bulk-export');
    const archiveBtn = document.getElementById('doclib-bulk-archive');
    const cloneBtn = document.getElementById('doclib-bulk-clone');
    if (deleteBtn) deleteBtn.disabled = _selectedIds.size === 0;
    if (exportBtn) exportBtn.disabled = _selectedIds.size === 0;
    if (cloneBtn) cloneBtn.disabled = _selectedIds.size === 0;
    if (archiveBtn) {
      archiveBtn.disabled = _selectedIds.size === 0;
      archiveBtn.textContent = isArchivedView() ? 'Restore' : 'Archive';
    }
  }

  function enterSelectMode() {
    _selectMode = true;
    _selectedIds.clear();
    const bulkBar = document.getElementById('doclib-bulk-bar');
    const selectBtn = document.getElementById('doclib-select-btn');
    if (bulkBar) bulkBar.classList.remove('hidden');
    if (selectBtn) { selectBtn.classList.add('active'); selectBtn.textContent = 'Cancel'; }
    updateBulkCount();
    renderGrid();
  }

  function exitSelectMode() {
    _selectMode = false;
    _selectedIds.clear();
    const bulkBar = document.getElementById('doclib-bulk-bar');
    const selectBtn = document.getElementById('doclib-select-btn');
    const selectAll = document.getElementById('doclib-select-all');
    if (bulkBar) bulkBar.classList.add('hidden');
    if (selectBtn) { selectBtn.classList.remove('active'); selectBtn.textContent = 'Select'; }
    if (selectAll) selectAll.checked = false;
    renderGrid();
  }

  function toggleSelectItem(id) {
    if (_selectedIds.has(id)) {
      _selectedIds.delete(id);
    } else {
      _selectedIds.add(id);
    }
    updateBulkCount();
  }

  function toggleCardSelection(card, id) {
    const cb = card?.querySelector('.memory-select-cb');
    if (!cb) return;
    cb.checked = !cb.checked;
    cb.dispatchEvent(new Event('change', { bubbles: true }));
    card.classList.toggle('selected', _selectedIds.has(id));
  }

  function toggleSelectAll() {
    const selectAllEl = document.getElementById('doclib-select-all');
    if (!selectAllEl) return;
    if (selectAllEl.checked) {
      getDocsList().forEach(d => _selectedIds.add(d.id));
    } else {
      _selectedIds.clear();
    }
    updateBulkCount();
    renderGrid();
  }

  function selectAllLoaded() {
    getDocsList().forEach(d => _selectedIds.add(d.id));
    updateBulkCount();
    const selectAllEl = document.getElementById('doclib-select-all');
    if (selectAllEl) selectAllEl.checked = true;
    renderGrid();
  }

  async function bulkDelete() {
    // Keep the confirmed identities stable while the dialog and requests wait.
    const ids = [..._selectedIds];
    if (ids.length === 0) return;
    const count = ids.length;
    if (uiModule && uiModule.styledConfirm) {
      const ok = await uiModule.styledConfirm(
        `Delete ${count} document${count !== 1 ? 's' : ''}?`,
        { confirmText: 'Delete', danger: true }
      );
      if (!ok) return;
    } else if (!confirm(`Delete ${count} document${count !== 1 ? 's' : ''}?`)) {
      return;
    }

    let deleted = 0;
    let failed = 0;
    const deletedIds = [];
    for (const id of ids) {
      try {
        const res = await fetch(`${_apiBase()}/api/document/${id}`, {
          method: 'DELETE',
          credentials: 'same-origin',
        });
        if (res.ok) {
          deleted++;
          deletedIds.push(id);
        } else {
          failed++;
          console.warn('Delete failed for', id, 'status', res.status);
        }
      } catch (e) {
        failed++;
        console.error('Failed to delete document:', id, e);
      }
    }

    for (const id of deletedIds) {
      const card = document.querySelector(`.doclib-card[data-doc-id="${CSS.escape(String(id))}"]`);
      if (card) card.classList.add('doclib-card-deleting');
    }
    if (deletedIds.length) await new Promise(r => setTimeout(r, 320));
    exitSelectMode();
    await fetchDocuments(false);
    if (uiModule) {
      const msg = failed > 0
        ? `Deleted ${deleted} · ${failed} failed`
        : `Deleted ${deleted} document${deleted !== 1 ? 's' : ''}`;
      (failed > 0 ? uiModule.showError : uiModule.showToast)(msg);
    }
  }

  async function bulkArchive() {
    if (_selectedIds.size === 0) return;
    const toArchived = !isArchivedView();
    const ids = [..._selectedIds];
    let done = 0;
    let failed = 0;
    for (const id of ids) {
      try {
        const res = await fetch(`${_apiBase()}/api/document/${id}/archive?archived=${toArchived}`, {
          method: 'POST',
          credentials: 'same-origin',
        });
        if (res.ok) done++; else failed++;
      } catch { failed++; }
    }
    exitSelectMode();
    await fetchDocuments(false);
    if (uiModule) {
      const verb = toArchived ? 'Archived' : 'Restored';
      const msg = failed > 0 ? `${verb} ${done} · ${failed} failed` : `${verb} ${done} document${done !== 1 ? 's' : ''}`;
      (failed > 0 ? uiModule.showError : uiModule.showToast)(msg);
    }
  }

  async function bulkClone() {
    if (_selectedIds.size === 0) return;
    const ids = [..._selectedIds];
    const docsList = getDocsList();
    let done = 0;
    let failed = 0;
    for (const id of ids) {
      const doc = docsList.find(d => d.id === id);
      if (!doc) { failed++; continue; }
      try {
        const ok = await importDocument(doc);
        if (ok === false) failed++; else done++;
      } catch { failed++; }
    }
    exitSelectMode();
    if (uiModule) {
      const msg = failed > 0
        ? `Cloned ${done} · ${failed} failed`
        : `Cloned ${done} document${done !== 1 ? 's' : ''}`;
      (failed > 0 ? uiModule.showError : uiModule.showToast)(msg);
    }
  }

  async function bulkExport() {
    if (_selectedIds.size === 0) return;
    if (_selectedIds.size > 5) {
      const ids = [..._selectedIds];
      try {
        if (uiModule) uiModule.showToast(`Zipping ${ids.length} documents…`);
        const res = await fetch(`${_apiBase()}/api/documents/export-zip`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ids }),
        });
        if (!res.ok) throw new Error('zip failed');
        const blob = await res.blob();
        downloadBlob(blob, 'documents.zip', 2000);
        if (uiModule) uiModule.showToast(`Exported ${ids.length} documents (zip)`);
      } catch {
        if (uiModule) uiModule.showError('Failed to create zip');
      }
      return;
    }

    const docs = await Promise.all([..._selectedIds].map(async id => {
      try {
        const res = await fetch(`${_apiBase()}/api/document/${id}`);
        if (!res.ok) return null;
        return await res.json();
      } catch (e) {
        console.error('Failed to export document:', id, e);
        return null;
      }
    }));
    for (const doc of docs) {
      if (!doc) continue;
      const exported = documentExport(doc, DOCUMENT_EXPORT_EXT_MAP);
      const blob = new Blob([exported.content], { type: exported.type });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = exported.filename;
      a.click();
      URL.revokeObjectURL(url);
    }
    if (uiModule) uiModule.showToast(`Exported ${_selectedIds.size} document${_selectedIds.size !== 1 ? 's' : ''}`);
  }

  return {
    isSelectMode,
    has,
    add,
    remove,
    size,
    reset,
    enterSelectMode,
    exitSelectMode,
    toggleSelectItem,
    toggleCardSelection,
    toggleSelectAll,
    selectAllLoaded,
    updateBulkCount,
    bulkDelete,
    bulkArchive,
    bulkClone,
    bulkExport,
  };
}
