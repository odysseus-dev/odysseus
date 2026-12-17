/**
 * Selection commands: color range, offline subject, Select and Mask, layer pixels
 * or a mask as selection, invert, and clear.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions this calls and the `ui.js` module instance used for
 * toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL).
 */
import { state } from './state.js';
import { activeLayer } from './layer-model.js';
import { openSelectAndMask } from './select-and-mask.js';
import { computeSubjectMask as _computeSubjectMask } from './select-subject.js';
import {
  refineSelectionMask as _refineSelectionMask,
  selectionMaskToDocument as _selectionMaskToDocument,
} from './selection-mask.js';
import { colorRangeMask as _colorRangeMask, hexToRgb as _hexToRgb } from './tools/color-range.js';
import {
  commitSelectionMask as _commitSelectionMask,
  getWandSource as _getWandSource,
} from './wand-selection.js';

export function createSelectionCommands({
  _filterSliderPrompt,
  _saveState,
  composite,
  _syncToolClearIndicators,
  _selectionMaskAsDocument,
  _wandToMask,
  _wandCopyToNewLayer,
  _deselectSelection,
  _renderLayerOutput,
  _activateSelectionCanvas,
  uiModule,
}) {
  // Color Range: select every pixel within a fuzziness of a sample color,
  // across the whole layer (not just the connected region). Committed to
  // the canonical selection so marching ants / combine modes / masks work.
  async function _colorRangeSelection() {
    const layer = activeLayer();
    if (!layer) return;
    const values = await _filterSliderPrompt('Color Range', [
      { key: 'color', type: 'color', value: state.color || '#000000', label: 'Sample color' },
      { key: 'fuzziness', label: 'Fuzziness', min: 0, max: 200, value: state.colorRangeFuzz ?? 40 },
    ]);
    if (!values) return;
    state.colorRangeFuzz = values.fuzziness;
    const src = _getWandSource(layer);
    const target = _hexToRgb(values.color);
    const mask = _colorRangeMask(src.data, src.w, src.h, target, values.fuzziness);
    _saveState('Color range selection');
    _commitSelectionMask(mask, layer, state.wandMode || 'replace', 'color-range');
    composite();
    _syncToolClearIndicators();
  }

  // Offline one-click subject selection: estimate the background from the
  // layer border, threshold saliency (Otsu), keep the largest blob and commit
  // it as the selection. Returns the mask size, or null when no distinct
  // subject is found (caller falls back to SAM or an approximate region).
  function _applyOfflineSubjectSelection(layer, mode = 'replace') {
    if (!layer || !layer.canvas || !layer.ctx) return null;
    const w = layer.canvas.width;
    const h = layer.canvas.height;
    let mask = null;
    try {
      const data = layer.ctx.getImageData(0, 0, w, h).data;
      mask = _computeSubjectMask(data, w, h, {});
    } catch (_) {
      mask = null;
    }
    if (!mask) return null;
    _saveState('Select subject');
    _commitSelectionMask(mask, layer, mode, 'subject');
    state.wandMaskVisible = true;
    composite();
    _syncToolClearIndicators();
    return { width: w, height: h };
  }

  // Full-area Select-and-Mask workspace: preview the active selection, refine
  // it with edge sliders, paint with an add/subtract brush, then output to a
  // selection, a layer mask, a new layer, or a new layer with a mask.
  function _selectAndMask() {
    const layer = activeLayer();
    if (!layer) return;
    const initial = _selectionMaskAsDocument({ materializeLasso: true });
    openSelectAndMask({
      mask: initial,
      width: state.imgWidth,
      height: state.imgHeight,
      refine: _refineSelectionMask,
      onCommit: ({ mask, output } = {}) => {
        if (!mask) return;
        state.wandMask = mask;
        state.wandMaskSpace = 'document';
        state.wandLayerId = layer.id;
        state.selectionSource = 'select-and-mask';
        if (output === 'mask') {
          _wandToMask();
        } else if (output === 'newLayer') {
          _wandCopyToNewLayer();
        } else if (output === 'newLayerWithMask') {
          _wandCopyToNewLayer();
          _wandToMask();
        } else {
          _saveState('Select and mask');
          composite();
        }
        _syncToolClearIndicators();
      },
    });
  }

  function _wandClear() { _deselectSelection(); }

  // Ctrl-click on a layer thumbnail uses that layer's opaque pixels as a
  // wand-style selection. Lifts pixel alpha > 0 into the wand mask so the
  // user can immediately Bg-Remove / Erase / Copy through the layer.
  function _loadLayerAlphaAsSelection(layer) {
    if (!layer || !layer.canvas) return;
    const rendered = _renderLayerOutput(layer) || layer.canvas;
    const w = rendered.width, h = rendered.height;
    const src = rendered.getContext('2d').getImageData(0, 0, w, h).data;
    const mask = document.createElement('canvas');
    mask.width = w; mask.height = h;
    const mctx = mask.getContext('2d');
    const mdata = mctx.createImageData(w, h);
    for (let i = 0; i < w * h; i++) {
      if (src[i * 4 + 3] > 0) {
        mdata.data[i * 4]     = 255;
        mdata.data[i * 4 + 1] = 255;
        mdata.data[i * 4 + 2] = 255;
        mdata.data[i * 4 + 3] = 255;
      }
    }
    mctx.putImageData(mdata, 0, 0);
    _saveState();
    _commitSelectionMask(mask, layer, 'replace', 'wand');
    _activateSelectionCanvas(state.wandMask, 'wand');
    if (uiModule) uiModule.showToast('Layer pixels selected');
  }

  function _loadMaskAsSelection(layer, mask) {
    if (!layer || !mask?.canvas) return;
    const layerOffset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const maskOffset = mask.offset || { x: 0, y: 0 };
    const offset = mask.mode === 'layer'
      ? {
          x: layerOffset.x + (Number(maskOffset.x) || 0),
          y: layerOffset.y + (Number(maskOffset.y) || 0),
        }
      : (mask.space === 'document' ? { x: 0, y: 0 } : layerOffset);
    const documentMask = _selectionMaskToDocument(
      mask.canvas,
      mask.space === 'document' ? 'document' : 'layer',
      offset,
      state.imgWidth,
      state.imgHeight,
    );
    _saveState(`Load mask "${mask.name || 'Mask'}" as selection`);
    _activateSelectionCanvas(documentMask, 'mask');
    uiModule?.showToast('Mask loaded as selection');
  }

  // Invert the active selection: lasso (point list — turn into a polygon
  // covering the canvas with the lasso polygon as a hole) or wand (flip
  // the mask alpha). Wired to Ctrl+Alt+I.
  function _invertSelection() {
    if (state.wandMask && state.wandLayerId) {
      _saveState();
      const w = state.wandMask.width, h = state.wandMask.height;
      const ctx = state.wandMask.getContext('2d');
      const data = ctx.getImageData(0, 0, w, h);
      const d = data.data;
      for (let i = 0; i < d.length; i += 4) {
        const a = d[i + 3] > 128 ? 0 : 255;
        d[i] = 255; d[i + 1] = 255; d[i + 2] = 255; d[i + 3] = a;
      }
      ctx.putImageData(data, 0, 0);
      composite();
      if (uiModule) uiModule.showToast('Selection inverted');
      return true;
    }
    if (state.lassoPoints.length >= 3 && !state.lassoActive) {
      // Build polygon covering the whole canvas, with the lasso as a hole.
      // Easiest: convert lasso to wand mask, then invert.
      _saveState();
      const w = state.imgWidth, h = state.imgHeight;
      const c = document.createElement('canvas');
      c.width = w; c.height = h;
      const cctx = c.getContext('2d');
      cctx.fillStyle = '#fff';
      cctx.fillRect(0, 0, w, h);
      cctx.globalCompositeOperation = 'destination-out';
      cctx.beginPath();
      cctx.moveTo(state.lassoPoints[0].x, state.lassoPoints[0].y);
      for (let i = 1; i < state.lassoPoints.length; i++) cctx.lineTo(state.lassoPoints[i].x, state.lassoPoints[i].y);
      cctx.closePath();
      cctx.fill();
      state.wandMask = c;
      state.wandLayerId = state.activeLayerId;
      state.wandMaskSpace = 'document';
      state.selectionSource = 'lasso';
      state.wandLastSeed = null;
      state.lassoPoints = [];
      state.lassoActive = false;
      composite();
      if (uiModule) uiModule.showToast('Selection inverted (converted to wand)');
      return true;
    }
    return false;
  }

  return {
    colorRangeSelection: _colorRangeSelection,
    applyOfflineSubjectSelection: _applyOfflineSubjectSelection,
    selectAndMask: _selectAndMask,
    wandClear: _wandClear,
    loadLayerAlphaAsSelection: _loadLayerAlphaAsSelection,
    loadMaskAsSelection: _loadMaskAsSelection,
    invertSelection: _invertSelection,
  };
}
