/**
 * SAM selection: by point, by text, and for the tools and control commands that
 * send their own payload. One query at a time; a new one aborts the previous one.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions this calls and the `ui.js` module instance used for
 * toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL).
 * The running query is private here; the window key guard asks
 * `isSamQueryRunning`.
 */
import { state } from './state.js';
import { canvasCoords as _canvasCoords } from './canvas-coords.js';
import { activeLayer } from './layer-model.js';
import {
  commitSelectionMask as _commitSelectionMask,
  showWandLoading as _showWandLoading,
} from './wand-selection.js';

export function createSamSelection({
  _saveState,
  composite,
  _syncToolClearIndicators,
  uiModule,
}) {
  let _samAbortController = null;

  function _cancelSamQuery(showToast = true) {
    if (!_samAbortController) return false;
    try { _samAbortController.abort(); } catch {}
    if (showToast && uiModule) uiModule.showToast('SAM query cancelled');
    return true;
  }

  function isSamQueryRunning() {
    return !!_samAbortController;
  }

  async function _runSamSelection(e) {
    const layer = activeLayer();
    if (!layer) {
      if (uiModule) uiModule.showToast('Select a layer');
      return;
    }
    const coords = _canvasCoords(e, state.mainCanvas);
    const off = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const lx = Math.floor(coords.x - off.x);
    const ly = Math.floor(coords.y - off.y);
    if (lx < 0 || ly < 0 || lx >= layer.canvas.width || ly >= layer.canvas.height) return;

    let mode = state.wandMode || 'replace';
    if (e.shiftKey) mode = 'add';
    else if (e.altKey) mode = 'subtract';

    _cancelSamQuery(false);
    const controller = new AbortController();
    _samAbortController = controller;
    const cleanup = _showWandLoading();
    try {
      await _requestAndApplySamMask(layer, {
        points: [{ x: lx, y: ly, label: 1 }],
      }, mode, { x: coords.x, y: coords.y }, { signal: controller.signal });
    } catch (err) {
      if (err?.name !== 'AbortError' && uiModule) {
        uiModule.showToast(err.message || String(err), 7000);
      }
    } finally {
      cleanup();
      if (_samAbortController === controller) _samAbortController = null;
    }
  }

  async function _runSamTextSelection() {
    const layer = activeLayer();
    if (!layer) {
      if (uiModule) uiModule.showToast('Select a layer');
      return;
    }
    const input = document.getElementById('ge-sam-query');
    const text = (input?.value || '').trim();
    if (!text) {
      if (uiModule) uiModule.showToast('Type an object to find');
      input?.focus();
      return;
    }
    const btn = document.getElementById('ge-sam-find');
    const old = btn?.innerHTML;
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = '<span class="ge-btn-ai-mark" aria-hidden="true">✦</span>Finding…';
    }
    _cancelSamQuery(false);
    const controller = new AbortController();
    _samAbortController = controller;
    const cleanup = _showWandLoading();
    try {
      await _requestAndApplySamMask(layer, { text }, state.wandMode || 'replace', null, { signal: controller.signal });
    } catch (err) {
      if (err?.name !== 'AbortError' && uiModule) {
        uiModule.showToast(err.message || String(err), 7000);
      }
    } finally {
      cleanup();
      if (_samAbortController === controller) _samAbortController = null;
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = old || '<span class="ge-btn-ai-mark" aria-hidden="true">✦</span>Find';
      }
    }
  }

  async function _requestAndApplySamMask(layer, payload, mode, seedPoint, opts = {}) {
    const res = await fetch('/api/image/mask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: opts.signal,
        body: JSON.stringify({
          image: layer.canvas.toDataURL('image/png').split(',')[1],
          ...payload,
        }),
      });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.mask) {
      throw new Error(data.detail || data.error || `Mask failed (${res.status})`);
    }
    if (!data.bbox) {
      throw new Error(data.grounding ? `Found ${data.grounding.label || 'object'}, but SAM returned an empty mask` : 'SAM returned an empty mask');
    }

    const img = new Image();
    await new Promise((resolve, reject) => {
      img.onload = resolve;
      img.onerror = () => reject(new Error('Failed to decode mask'));
      img.src = 'data:image/png;base64,' + data.mask;
    });
    const mask = document.createElement('canvas');
    mask.width = layer.canvas.width;
    mask.height = layer.canvas.height;
    const mctx = mask.getContext('2d');
    mctx.drawImage(img, 0, 0, mask.width, mask.height);
    const maskData = mctx.getImageData(0, 0, mask.width, mask.height);
    const md = maskData.data;
    for (let i = 0; i < md.length; i += 4) {
      const alpha = md[i]; // server mask is white selected / black unselected
      md[i] = 255;
      md[i + 1] = 255;
      md[i + 2] = 255;
      md[i + 3] = alpha;
    }
    mctx.putImageData(maskData, 0, 0);

    _saveState();
    _commitSelectionMask(mask, layer, mode, 'sam');
    state.wandLastSeed = seedPoint
      ? { x: seedPoint.x, y: seedPoint.y, mode, source: 'sam' }
      : { x: 0, y: 0, mode, source: 'sam-text' };
    state.wandMaskVisible = true;
    composite();
    _syncToolClearIndicators();
    if (data.grounding && uiModule) {
      const pct = Math.round((data.grounding.score || 0) * 100);
      uiModule.showToast(`Selected ${data.grounding.label || 'object'}${pct ? ` (${pct}%)` : ''}`, 2500);
    }
  }

  // Text-grounded SAM is intermittently flaky (the grounding model can miss an
  // object on a given call); retry once before letting callers fall back.
  async function _samWithRetry(layer, payload, mode, seedPoint = null) {
    let lastError = null;
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        return await _requestAndApplySamMask(layer, payload, mode, seedPoint, {});
      } catch (e) {
        lastError = e;
      }
    }
    throw lastError || new Error('SAM selection failed');
  }

  return {
    cancelSamQuery: _cancelSamQuery,
    isSamQueryRunning,
    runSamSelection: _runSamSelection,
    runSamTextSelection: _runSamTextSelection,
    requestAndApplySamMask: _requestAndApplySamMask,
    samWithRetry: _samWithRetry,
  };
}
