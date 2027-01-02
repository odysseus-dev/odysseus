/**
 * Export and project files for the image editor: Save Copy to the Gallery,
 * Download (format dialog), one-click Save as PNG, the PNG data URL used by
 * the control kit, the Save button busy and saved states, and the layered
 * project file (save as JSON, load with an undo step back to the previous
 * document).
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions these commands still call, the API base and the
 * `ui.js` module instance used for toasts (passed in so this module does not
 * import ui.js under a second cache-busting URL).
 *
 * @param {{
 *   flatten:                    () => HTMLCanvasElement,
 *   _snapshotState:             () => object,
 *   _restoreDraft:              (draft: object) => Promise<object>,
 *   composite:                  () => void,
 *   _renderLayerPanel:          () => void,
 *   _fitZoom:                   () => void,
 *   _showDocumentRestoreReport: (report: object) => void,
 *   _restoreState:              (snapshot: object) => void,
 *   _clearDraftServer:          (draftId: string) => Promise<void>,
 *   API_BASE:                   string,
 *   uiModule: { showToast: (message: string, ms?: number) => void } | null,
 * }} deps
 */
import { state } from './state.js';
import spinnerModule from '../spinner.js';
import { attachColorPicker } from '../colorPicker.js?v=20261231release104';
import { GALLERY_FORMATS, encodeExportCanvas as _encodeExportCanvas, openExportDialog as _openExportDialog } from './export-dialog.js';
import {
  EDITOR_PROJECT_MAX_BYTES as _EDITOR_PROJECT_MAX_BYTES,
  normalizeEditorView as _normalizeEditorView,
  serializeEditorDocument as _serializeEditorDocument,
} from './document-codec.js';

export function createExportCommands({
  flatten,
  _snapshotState,
  _restoreDraft,
  composite,
  _renderLayerPanel,
  _fitZoom,
  _showDocumentRestoreReport,
  _restoreState,
  _clearDraftServer,
  API_BASE,
  uiModule,
}) {
  function exportPNG() {
    return flatten().toDataURL('image/png');
  }

  // Briefly turn the Save button green with a checkmark so the user can't
  // miss a successful save (the toast alone is easy to miss on remote
  // connections where focus drifts during the upload).
  function _flashSaveButtonOk() {
    const btn = document.getElementById('ge-save-menu-btn');
    if (!btn) return;
    const origHTML = btn.innerHTML;
    const origBg = btn.style.background;
    btn.style.background = '#3aa75a';
    btn.style.color = '#fff';
    btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-3px;margin-right:4px;"><polyline points="20 6 9 17 4 12"/></svg>Saved';
    setTimeout(() => {
      btn.style.background = origBg;
      btn.style.color = '';
      btn.innerHTML = origHTML;
    }, 1800);
  }

  // Show whirlpool + label on the visible "Save ▾" topbar button while a
  // save operation runs. Returns a function to call when done (or in finally).
  function _saveButtonBusy(label) {
    const btn = document.getElementById('ge-save-menu-btn');
    if (!btn) return () => {};
    const origHTML = btn.innerHTML;
    const origWidth = btn.offsetWidth;
    btn.disabled = true;
    btn.style.minWidth = origWidth + 'px';
    btn.innerHTML = '';
    let sp = null;
    try {
      sp = spinnerModule.create('', 'clean', 'whirlpool');
      btn.appendChild(sp.createElement());
      const txt = document.createElement('span');
      txt.className = 'ge-btn-busy-label';
      txt.textContent = label || 'Saving…';
      btn.appendChild(txt);
      sp.start();
    } catch { btn.textContent = label || 'Saving…'; }
    return () => {
      try { sp && sp.stop && sp.stop(); } catch {}
      btn.disabled = false;
      btn.innerHTML = origHTML;
      btn.style.minWidth = '';
    };
  }

  function _defaultExportName() {
    return String(state.draftName || 'edited-image')
      .replace(/×/g, 'x')
      .replace(/\.[^.]+$/, '')
      .replace(/[^a-z0-9 _-]+/gi, '')
      .replace(/\s+/g, '-')
      .trim() || 'edited-image';
  }

  async function exportToGallery() {
    let blob = null;
    let savedOk = false;
    const t0 = performance.now();
    const flat = flatten();
    const settings = await _openExportDialog({
      sourceCanvas: flat,
      defaultName: _defaultExportName(),
      title: 'Save Copy',
      submitLabel: 'Save Copy',
      formats: GALLERY_FORMATS,
      attachColorPicker,
      returnFocus: document.getElementById('ge-save-menu-btn'),
    });
    if (!settings) return;
    const endBusy = _saveButtonBusy('Saving copy…');
    try {
      const encoded = await _encodeExportCanvas(flat, settings);
      blob = encoded.blob;
      const formData = new FormData();
      formData.append('file', blob, `${settings.filename}.${encoded.extension}`);

      const saveRes = await fetch(`${API_BASE}/api/gallery/upload`, {
        method: 'POST',
        credentials: 'same-origin',
        body: formData,
      });
      if (!saveRes.ok) {
        const errBody = await saveRes.text().catch(() => '');
        throw new Error(`HTTP ${saveRes.status}: ${errBody.substring(0, 120)}`);
      }
      const totalMs = Math.round(performance.now() - t0);
      window.dispatchEvent(new CustomEvent('gallery-refresh'));
      if (uiModule) uiModule.showToast(`Saved copy to gallery (${(blob.size / 1024 / 1024).toFixed(1)}MB · ${(totalMs / 1000).toFixed(1)}s)`, 4000);
      savedOk = true;
      if (state.draftId) {
        _clearDraftServer(state.draftId);
        state.draftId = null;
      }
    } catch (e) {
      console.error('[save-as-copy] error:', e);
      const sizeMB = blob ? ` (${(blob.size / 1024 / 1024).toFixed(1)}MB)` : '';
      let msg = e?.message || 'unknown';
      if (e?.name === 'TypeError' || /fetch|network|load failed/i.test(msg)) {
        msg = `network dropped${sizeMB} — check connection`;
      } else {
        msg += sizeMB;
      }
      if (uiModule) uiModule.showToast('Save failed: ' + msg, 6000);
    } finally {
      endBusy();
      if (savedOk) _flashSaveButtonOk();
    }
  }

  async function downloadPNG() {
    const source = flatten();
    const settings = await _openExportDialog({
      sourceCanvas: source,
      defaultName: _defaultExportName(),
      attachColorPicker,
      returnFocus: document.getElementById('ge-save-menu-btn'),
    });
    if (!settings) return;
    try {
      const { blob, extension } = await _encodeExportCanvas(source, settings);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${settings.filename}.${extension}`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      if (uiModule) uiModule.showToast(`Exported ${(blob.size / 1024 / 1024).toFixed(1)} MB`);
    } catch (error) {
      console.error('[image-export] error:', error);
      if (uiModule) uiModule.showToast('Export failed: ' + (error?.message || 'unknown error'), 5000);
    }
  }

  // One-click PNG export (no format dialog) — the explicit "Save as PNG" option.
  async function exportPNGFile() {
    const source = flatten();
    const name = _defaultExportName();
    try {
      const { blob, extension } = await _encodeExportCanvas(source, { filename: name, format: 'png', transparency: true });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${name}.${extension}`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      if (uiModule) uiModule.showToast(`Saved PNG (${(blob.size / 1024 / 1024).toFixed(1)} MB)`);
    } catch (error) {
      console.error('[image-export] png error:', error);
      if (uiModule) uiModule.showToast('PNG export failed: ' + (error?.message || 'unknown error'), 5000);
    }
  }

  // Save the entire layered editor state as a JSON project file. Each
  // layer is encoded as a base64 PNG so transparency / partial alpha
  // survives the round-trip. Use Load Project to restore.
  function _saveProject() {
    if (!state.layers.length) {
      if (uiModule) uiModule.showToast('Nothing to save');
      return;
    }
    const project = _serializeEditorDocument(state, {
      type: 'odysseus-gallery-editor-project',
    });
    const json = JSON.stringify(project);
    if (json.length > _EDITOR_PROJECT_MAX_BYTES) {
      if (uiModule) uiModule.showToast('Project exceeds the 256 MB export safety limit. Flatten or remove layers first.', 8000);
      return;
    }
    const blob = new Blob([json], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'project.geproj.json';
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    if (uiModule) uiModule.showToast('Project saved', 3000);
  }

  // Open-file picker for Load Project. Restores layers + canvas size.
  function _loadProjectPrompt() {
    const inp = document.createElement('input');
    inp.type = 'file';
    inp.accept = 'application/json,.json';
    inp.addEventListener('change', async () => {
      const file = inp.files && inp.files[0];
      if (!file) return;
      let previousSnapshot = null;
      let previousView = null;
      try {
        if (file.size > _EDITOR_PROJECT_MAX_BYTES) {
          throw new Error('Project file exceeds the 256 MB safety limit.');
        }
        const text = await file.text();
        const proj = JSON.parse(text);
        if (proj.type !== 'odysseus-gallery-editor-project') {
          if (uiModule) uiModule.showToast('Not a project file', 5000);
          return;
        }
        previousSnapshot = _snapshotState();
        previousView = _normalizeEditorView(state);
        const report = await _restoreDraft(proj);
        previousSnapshot._label = 'Before load project';
        previousSnapshot._ts = Date.now();
        state.undoStack = [previousSnapshot];
        state.redoStack = [];
        composite();
        _renderLayerPanel();
        _fitZoom();
        if (uiModule) uiModule.showToast('Project loaded', 3000);
        _showDocumentRestoreReport(report);
      } catch (e) {
        if (previousSnapshot) {
          Object.assign(state, previousView);
          _restoreState(previousSnapshot);
        }
        if (uiModule) uiModule.showToast('Load failed: ' + (e.message || e), 6000);
      }
    });
    inp.click();
  }

  return {
    exportPNG,
    exportToGallery,
    downloadPNG,
    exportPNGFile,
    flashSaveButtonOk: _flashSaveButtonOk,
    saveButtonBusy: _saveButtonBusy,
    saveProject: _saveProject,
    loadProjectPrompt: _loadProjectPrompt,
  };
}
