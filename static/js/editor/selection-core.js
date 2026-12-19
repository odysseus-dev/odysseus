/**
 * Selection core for the image editor: the current selection as a document
 * mask, select all, deselect, reselect, saved selections, refine, and the
 * selection overlay with its marching ants animation.
 *
 * Reads and writes the shared `state` store directly; the marquee, lasso and
 * wand tools share the same selection keys. The factory takes the coordinator
 * functions these commands still call. `_renderSavedSelectionsMenu` belongs
 * to _buildEditor, so it comes in as a callback that reads the current value.
 * The animation frame and the boundary cache are private;
 * `resetSelectionBoundaryCache` is what openEditor calls between documents.
 *
 * @param {{
 *   _buildLassoMask: (w: number, h: number, offX: number, offY: number, feather: number, grow: number) => HTMLCanvasElement | null,
 *   composite:                  () => void,
 *   _syncToolClearIndicators:   () => void,
 *   _saveState:                 (label: string) => void,
 *   _invalidateWandCache:       () => void,
 *   _filterSliderPrompt: (title: string, params: object[], onPreview: (values: object) => void) => Promise<object | null>,
 *   _schedulePersist:           () => void,
 *   _renderSavedSelectionsMenu: () => void,
 * }} deps
 */
import { state } from './state.js';
import {
  createMarqueeMask as _createMarqueeMask,
  paintSelectionBoundary as _paintSelectionBoundary,
  refineSelectionMask as _refineSelectionMask,
  selectionBoundary as _selectionBoundary,
  selectionMaskToDocument as _selectionMaskToDocument,
} from './selection-mask.js';

export function createSelectionCore({
  _buildLassoMask,
  composite,
  _syncToolClearIndicators,
  _saveState,
  _invalidateWandCache,
  _filterSliderPrompt,
  _schedulePersist,
  _renderSavedSelectionsMenu,
}) {
  let _selectionAnimationFrame = null;
  let _selectionAnimationLast = 0;
  let _selectionAnimationPhase = 0;
  let _selectionBoundaryCache = null;

  function _selectionMaskAsDocument({ materializeLasso = false } = {}) {
    if (state.wandMask) {
      const layer = state.layers.find(item => item.id === state.wandLayerId);
      const offset = layer ? (state.layerOffsets.get(layer.id) || { x: 0, y: 0 }) : { x: 0, y: 0 };
      const documentMask = _selectionMaskToDocument(
        state.wandMask,
        state.wandMaskSpace || 'layer',
        offset,
        state.imgWidth,
        state.imgHeight,
      );
      if (materializeLasso && documentMask !== state.wandMask) {
        state.wandMask = documentMask;
        state.wandMaskSpace = 'document';
      }
      return documentMask;
    }
    if (!state.lassoActive && state.lassoPoints.length >= 3) {
      const feather = parseInt(document.getElementById('ge-lasso-feather')?.value || '0', 10);
      const grow = parseInt(document.getElementById('ge-lasso-grow')?.value || '0', 10);
      const documentMask = _buildLassoMask(state.imgWidth, state.imgHeight, 0, 0, feather, grow);
      if (materializeLasso) {
        state.wandMask = documentMask;
        state.wandLayerId = state.activeLayerId;
        state.wandMaskSpace = 'document';
        state.selectionSource = 'lasso';
        state.wandLastSeed = null;
        state.lassoPoints = [];
        state.lassoActive = false;
      }
      return documentMask;
    }
    return null;
  }

  function _cloneSelectionCanvas(source) {
    if (!source) return null;
    const canvas = document.createElement('canvas');
    canvas.width = source.width;
    canvas.height = source.height;
    canvas.getContext('2d').drawImage(source, 0, 0);
    return canvas;
  }

  function _selectionBounds(mask, docW = 0, docH = 0) {
    if (!mask || !mask.width || !mask.height) return null;
    let ctx;
    try { ctx = mask.getContext('2d'); } catch (_) { return null; }
    let data;
    try { data = ctx.getImageData(0, 0, mask.width, mask.height).data; } catch (_) { return null; }
    let minX = mask.width, minY = mask.height, maxX = -1, maxY = -1;
    for (let y = 0; y < mask.height; y++) {
      const row = y * mask.width;
      for (let x = 0; x < mask.width; x++) {
        if (data[(row + x) * 4 + 3] > 8) {
          if (x < minX) minX = x;
          if (x > maxX) maxX = x;
          if (y < minY) minY = y;
          if (y > maxY) maxY = y;
        }
      }
    }
    if (maxX < minX || maxY < minY) return null;
    const sx = docW > 0 ? docW / mask.width : 1;
    const sy = docH > 0 ? docH / mask.height : 1;
    return {
      x: Math.round(minX * sx),
      y: Math.round(minY * sy),
      width: Math.max(1, Math.round((maxX - minX + 1) * sx)),
      height: Math.max(1, Math.round((maxY - minY + 1) * sy)),
    };
  }

  function _activateSelectionCanvas(source, selectionSource = 'saved') {
    if (!source) return false;
    state.wandMask = _cloneSelectionCanvas(source);
    state.wandLayerId = state.activeLayerId;
    state.wandMaskSpace = 'document';
    state.selectionSource = selectionSource;
    state.wandLastSeed = null;
    state.wandMaskVisible = true;
    state.lassoPoints = [];
    state.lassoActive = false;
    composite();
    _syncToolClearIndicators();
    return true;
  }

  function _deselectSelection({ saveHistory = true, remember = true } = {}) {
    const selection = _selectionMaskAsDocument({ materializeLasso: true });
    if (!selection) return false;
    if (saveHistory) _saveState('Deselect');
    if (remember) state.lastSelection = { canvas: _cloneSelectionCanvas(selection) };
    state.wandMask = null;
    state.wandLayerId = null;
    state.wandMaskSpace = 'layer';
    state.selectionSource = null;
    state.wandLastSeed = null;
    state.lassoPoints = [];
    state.lassoActive = false;
    _invalidateWandCache();
    composite();
    _syncToolClearIndicators();
    return true;
  }

  function _reselectSelection() {
    if (!state.lastSelection?.canvas) return false;
    _saveState('Reselect');
    return _activateSelectionCanvas(state.lastSelection.canvas, 'reselect');
  }

  function _selectAllSelection() {
    if (!state.imgWidth || !state.imgHeight) return false;
    _saveState('Select all');
    return _activateSelectionCanvas(_createMarqueeMask(
      state.imgWidth,
      state.imgHeight,
      { x: 0, y: 0, w: state.imgWidth, h: state.imgHeight },
      'rectangle',
    ), 'marquee');
  }

  function _saveNamedSelection(name) {
    const mask = _selectionMaskAsDocument({ materializeLasso: true });
    if (!mask) return false;
    const cleanName = String(name || '').trim().slice(0, 100) || `Selection ${(state.savedSelections || []).length + 1}`;
    _saveState(`Save selection "${cleanName}"`);
    const existing = (state.savedSelections || []).find(item => item.name.toLowerCase() === cleanName.toLowerCase());
    if (existing) {
      existing.name = cleanName;
      existing.canvas = _cloneSelectionCanvas(mask);
    } else {
      state.savedSelections.push({
        id: `selection-${state.nextSavedSelectionId++}`,
        name: cleanName,
        canvas: _cloneSelectionCanvas(mask),
      });
    }
    _schedulePersist();
    _renderSavedSelectionsMenu?.();
    return true;
  }

  function _loadNamedSelection(id) {
    const saved = (state.savedSelections || []).find(item => item.id === id);
    if (!saved) return false;
    _saveState(`Load selection "${saved.name}"`);
    return _activateSelectionCanvas(saved.canvas, 'saved');
  }

  function _deleteNamedSelection(id) {
    const index = (state.savedSelections || []).findIndex(item => item.id === id);
    if (index < 0) return false;
    const saved = state.savedSelections[index];
    _saveState(`Delete selection "${saved.name}"`);
    state.savedSelections.splice(index, 1);
    _schedulePersist();
    _renderSavedSelectionsMenu?.();
    return true;
  }

  async function _refineSelection() {
    const current = _selectionMaskAsDocument({ materializeLasso: true });
    if (!current) return false;
    const original = _cloneSelectionCanvas(current);
    let preview = original;
    const renderPreview = values => {
      preview = _refineSelectionMask(original, values);
      state.wandMask = preview;
      state.wandMaskSpace = 'document';
      state.wandMaskVisible = true;
      composite();
    };
    const values = await _filterSliderPrompt('Refine Selection', [
      { key: 'feather', label: 'Feather', min: 0, max: 100, step: 1, value: 0, suffix: 'px' },
      { key: 'expand', label: 'Expand / Contract', min: -100, max: 100, step: 1, value: 0, suffix: 'px' },
      { key: 'smooth', label: 'Smooth', min: 0, max: 50, step: 1, value: 0, suffix: 'px' },
      { key: 'border', label: 'Border', min: 0, max: 100, step: 1, value: 0, suffix: 'px' },
    ], renderPreview);
    state.wandMask = original;
    state.wandMaskSpace = 'document';
    if (values === null) {
      composite();
      return false;
    }
    _saveState('Refine selection');
    state.wandMask = _refineSelectionMask(original, values);
    state.wandMaskSpace = 'document';
    state.wandLastSeed = null;
    composite();
    _syncToolClearIndicators();
    return true;
  }

  function _syncSelectionOverlay() {
    const overlay = state.selectionOverlay;
    if (!overlay || !state.mainCanvas) return;
    const dispW = Math.max(1, Math.round(state.imgWidth * state.zoom));
    const dispH = Math.max(1, Math.round(state.imgHeight * state.zoom));
    if (overlay.width !== dispW) overlay.width = dispW;
    if (overlay.height !== dispH) overlay.height = dispH;
    overlay.style.width = `${dispW}px`;
    overlay.style.height = `${dispH}px`;
    overlay.style.left = `${state.mainCanvas.offsetLeft}px`;
    overlay.style.top = `${state.mainCanvas.offsetTop}px`;
    overlay.style.transform = state.mainCanvas.style.transform || 'none';
  }

  function _stopSelectionAnimation() {
    if (_selectionAnimationFrame) cancelAnimationFrame(_selectionAnimationFrame);
    _selectionAnimationFrame = null;
    _selectionAnimationLast = 0;
  }

  function _paintSelectionOverlay() {
    const overlay = state.selectionOverlay;
    const ctx = state.selectionOverlayCtx;
    if (!overlay || !ctx) return;
    _syncSelectionOverlay();
    ctx.clearRect(0, 0, overlay.width, overlay.height);
    const mask = _selectionMaskAsDocument();
    if (!mask || !state.wandMaskVisible) {
      overlay.style.display = 'none';
      return;
    }
    overlay.style.display = '';
    if (state.quickMaskActive) {
      ctx.save();
      ctx.fillStyle = 'rgba(224, 58, 72, 0.48)';
      ctx.fillRect(0, 0, overlay.width, overlay.height);
      ctx.globalCompositeOperation = 'destination-out';
      ctx.drawImage(mask, 0, 0, overlay.width, overlay.height);
      ctx.restore();
      return;
    }
    const cache = _selectionBoundaryCache;
    if (!cache || cache.mask !== mask || cache.width !== mask.width || cache.height !== mask.height) return;
    _paintSelectionBoundary(ctx, cache.pixels, cache.width, cache.height, _selectionAnimationPhase, state.zoom, cache.flags);
  }

  function _ensureSelectionAnimation() {
    if (_selectionAnimationFrame || state.quickMaskActive || !state.wandMaskVisible || !_selectionMaskAsDocument()) return;
    const tick = timestamp => {
      _selectionAnimationFrame = null;
      if (!state.editorOpen || state.quickMaskActive || !state.wandMaskVisible || !_selectionMaskAsDocument()) {
        _stopSelectionAnimation();
        return;
      }
      if (!_selectionAnimationLast || timestamp - _selectionAnimationLast >= 110) {
        _selectionAnimationLast = timestamp;
        _selectionAnimationPhase = (_selectionAnimationPhase + 1) % 8;
        _paintSelectionOverlay();
      }
      _selectionAnimationFrame = requestAnimationFrame(tick);
    };
    _selectionAnimationFrame = requestAnimationFrame(tick);
  }

  function _refreshSelectionOverlay() {
    const mask = _selectionMaskAsDocument();
    if (!mask || !state.wandMaskVisible) {
      _selectionBoundaryCache = null;
      _stopSelectionAnimation();
      if (state.selectionOverlayCtx && state.selectionOverlay) {
        state.selectionOverlayCtx.clearRect(0, 0, state.selectionOverlay.width, state.selectionOverlay.height);
        state.selectionOverlay.style.display = 'none';
      }
      return;
    }
    _selectionBoundaryCache = {
      mask,
      ..._selectionBoundary(mask),
    };
    _paintSelectionOverlay();
    if (state.quickMaskActive) _stopSelectionAnimation();
    else _ensureSelectionAnimation();
  }

  function _resetSelectionBoundaryCache() {
    _selectionBoundaryCache = null;
  }

  return {
    selectionMaskAsDocument: _selectionMaskAsDocument,
    selectionBounds: _selectionBounds,
    activateSelectionCanvas: _activateSelectionCanvas,
    deselectSelection: _deselectSelection,
    reselectSelection: _reselectSelection,
    selectAllSelection: _selectAllSelection,
    saveNamedSelection: _saveNamedSelection,
    loadNamedSelection: _loadNamedSelection,
    deleteNamedSelection: _deleteNamedSelection,
    refineSelection: _refineSelection,
    syncSelectionOverlay: _syncSelectionOverlay,
    stopSelectionAnimation: _stopSelectionAnimation,
    refreshSelectionOverlay: _refreshSelectionOverlay,
    resetSelectionBoundaryCache: _resetSelectionBoundaryCache,
  };
}
