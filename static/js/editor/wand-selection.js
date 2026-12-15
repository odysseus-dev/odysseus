/**
 * Magic wand selection: the flood fill, its cached layer pixels, the hit test,
 * the loading overlay, and `commitSelectionMask`, which every selection tool uses
 * to merge a mask into the document selection.
 *
 * All but the flood fill only touch the shared `state` store and the DOM. The
 * factory takes the coordinator functions the flood fill calls.
 */
import { state } from './state.js';
import spinnerModule from '../spinner.js';
import { activeLayer, getActiveMaskLayer as _getActiveMaskLayer } from './layer-model.js';
import {
  mergeSelectionMasks as _mergeSelectionMasks,
  selectionMaskToDocument as _selectionMaskToDocument,
} from './selection-mask.js';
import { floodFillMask as _floodFillMask } from './tools/flood-fill.js';

// Click-fill from (cx, cy) on the active layer. Builds a binary mask of
// all pixels reachable from the seed whose RGB distance is within
// state.wandTolerance × 4.42 (4.42 ≈ scale factor so tolerance=100 ≈ max).
//
// `mode`:
//   'replace'  (default) — replaces any previous selection
//   'add'      — unions the new region with the existing selection
//   'subtract' — removes the new region from the existing selection
// Cached layer pixel data + dimensions for the wand. `getImageData` is
// the dominant cost when live-retuning tolerance (millions of pixels →
// 50–200 ms per call on a 4K canvas). Invalidated by _invalidateWandCache
// whenever the active layer changes or the editor closes.
// Pristine snapshot of the last Bg-Removed cutout so the Edge cleanup
// sliders can live-rebuild the alpha without re-running the model.
function _invalidateWandCache() { state.wandSrcCache = null; }

function _commitSelectionMask(mask, layer, mode = 'replace', source = 'wand', sourceOffset = null) {
  if (!mask || !layer) return;
  const incomingOffset = sourceOffset || state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
  const documentSized = mask.width === state.imgWidth && mask.height === state.imgHeight;
  // A document-sized mask is already in document space; shifting it by the
  // active layer's offset would move the selection (and every copy/paste made
  // from it) off the area the user actually drew.
  const incoming = documentSized
    ? mask
    : _selectionMaskToDocument(mask, 'layer', incomingOffset, state.imgWidth, state.imgHeight);
  let result = incoming;
  // Replace mode throws the previous selection away, so converting its mask
  // into a full-image canvas first was pure waste on every new selection.
  if (mode !== 'replace' && state.wandMask) {
    const previousLayer = state.layers.find(candidate => candidate.id === state.wandLayerId);
    const previousOffset = previousLayer
      ? (state.layerOffsets.get(previousLayer.id) || { x: 0, y: 0 })
      : { x: 0, y: 0 };
    const current = _selectionMaskToDocument(
      state.wandMask,
      state.wandMaskSpace || 'layer',
      previousOffset,
      state.imgWidth,
      state.imgHeight,
    );
    result = _mergeSelectionMasks(current, incoming, mode);
  }
  state.wandMask = result;
  state.wandLayerId = layer.id;
  state.wandMaskSpace = 'document';
  state.selectionSource = source;
}

function _getWandSource(layer) {
  if (state.wandSrcCache && state.wandSrcCache.layerId === layer.id
      && state.wandSrcCache.w === layer.canvas.width
      && state.wandSrcCache.h === layer.canvas.height) {
    return state.wandSrcCache;
  }
  const w = layer.canvas.width, h = layer.canvas.height;
  state.wandSrcCache = {
    layerId: layer.id, w, h,
    data: layer.ctx.getImageData(0, 0, w, h).data,
  };
  return state.wandSrcCache;
}

// Click-deselect helper: returns true if (cx, cy) lands inside the
// existing wand selection on the same layer. Used by the mousedown
// handler to make a second click "in the selection" toggle it off.
function _wandHits(cx, cy) {
  if (!state.wandMask || !state.wandLayerId) return false;
  const layer = state.layers.find(l => l.id === state.wandLayerId);
  if (!layer) return false;
  const off = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
  const documentSpace = state.wandMaskSpace === 'document';
  const lx = Math.floor(documentSpace ? cx : cx - off.x);
  const ly = Math.floor(documentSpace ? cy : cy - off.y);
  if (lx < 0 || ly < 0 || lx >= state.wandMask.width || ly >= state.wandMask.height) return false;
  try {
    const px = state.wandMask.getContext('2d').getImageData(lx, ly, 1, 1).data;
    return px[3] > 128;
  } catch { return false; }
}

function _showWandLoading() {
  const area = state.container?.querySelector('.ge-canvas-area');
  if (!area) return () => {};
  const overlay = document.createElement('div');
  overlay.className = 'ge-wand-loading';
  let spinner = null;
  try {
    spinner = spinnerModule.createWhirlpool(30);
    spinner.element.style.cssText = 'width:30px;height:30px;margin:0;';
    overlay.appendChild(spinner.element);
  } catch (_) {
    overlay.textContent = 'Selecting...';
  }
  area.appendChild(overlay);
  return () => {
    try { spinner?.destroy?.(); } catch {}
    overlay.remove();
  };
}

// Draw the wand selection as a translucent red overlay, mirroring the
// inpaint-mask visual so users know what's selected.
function _drawWandOverlay() {
  if (!state.wandMask || !state.mainCtx) return;
  const layer = state.layers.find(l => l.id === state.wandLayerId);
  if (!layer) return;
  const off = state.wandMaskSpace === 'document'
    ? { x: 0, y: 0 }
    : (state.layerOffsets.get(layer.id) || { x: 0, y: 0 });
  // Tint the white mask red, draw at the layer's offset on the main canvas.
  const tint = document.createElement('canvas');
  tint.width = state.wandMask.width;
  tint.height = state.wandMask.height;
  const tc = tint.getContext('2d');
  tc.drawImage(state.wandMask, 0, 0);
  tc.globalCompositeOperation = 'source-in';
  tc.fillStyle = 'rgba(255, 60, 60, 1)';
  tc.fillRect(0, 0, tint.width, tint.height);
  state.mainCtx.save();
  state.mainCtx.globalAlpha = 0.4;
  state.mainCtx.drawImage(tint, off.x, off.y);
  state.mainCtx.globalAlpha = 1;
  state.mainCtx.restore();
}

export function createWandSelection({
  _saveState,
  composite,
  _syncToolClearIndicators,
}) {
  function _runMagicWand(cx, cy, mode = 'replace', opts = {}) {
    if (!opts.retune && !opts.deferred) {
      const cleanup = _showWandLoading();
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          try {
            _runMagicWand(cx, cy, mode, { ...opts, deferred: true });
          } finally {
            cleanup();
          }
        });
      });
      return;
    }
    const layer = activeLayer();
    if (!layer) return;
    // If an active mask sub-layer is selected, the wand operates on the
    // MASK pixels rather than the parent layer's pixels — lets the user
    // click inside / outside an existing mask to select that region for
    // further editing. Document-space masks use the document origin; true
    // layer masks use the parent layer origin plus their relative offset.
    const activeMask = _getActiveMaskLayer();
    const sourceCanvas = activeMask ? activeMask.canvas : layer.canvas;
    const sourceCtx = activeMask ? activeMask.ctx : layer.ctx;
    // Snapshot current state to undo BEFORE mutating the selection, but
    // skip when called via the tolerance slider (`opts.retune`) so dragging
    // the slider doesn't fill the undo stack with intermediate states.
    if (!opts.retune) _saveState();
    // Remember the seed so the tolerance slider can re-run the wand live.
    state.wandLastSeed = { x: cx, y: cy, mode };
    const layerOffset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const off = !activeMask || activeMask.mode === 'layer'
      ? {
          x: layerOffset.x + (activeMask?.offset?.x || 0),
          y: layerOffset.y + (activeMask?.offset?.y || 0),
        }
      : { x: 0, y: 0 };
    const lx = Math.floor(cx - off.x);
    const ly = Math.floor(cy - off.y);
    const w = sourceCanvas.width, h = sourceCanvas.height;
    if (lx < 0 || ly < 0 || lx >= w || ly >= h) return;
    // Read pixels from the chosen source. Bypass the cache when sourcing
    // from a mask — masks change frequently and the cache is keyed by
    // parent layer id, not by mask id.
    const src = activeMask
      ? sourceCtx.getImageData(0, 0, w, h).data
      : _getWandSource(layer).data;
    // Pixel-level flood fill lives in editor/tools/flood-fill.js.
    // Returns a mask canvas at (w × h) with white where the fill landed.
    const mask = _floodFillMask(src, w, h, lx, ly, state.wandTolerance);
    if (!mask) return;
    // Merge with existing selection per `mode`. If the existing mask is
    // for a different layer or has different dimensions, treat as replace
    // since merging doesn't make sense across canvases.
    _commitSelectionMask(mask, layer, mode, 'wand', off);
    composite();
    _syncToolClearIndicators();
  }

  return {
    runMagicWand: _runMagicWand,
  };
}

export {
  _invalidateWandCache as invalidateWandCache,
  _commitSelectionMask as commitSelectionMask,
  _getWandSource as getWandSource,
  _wandHits as wandHits,
  _showWandLoading as showWandLoading,
  _drawWandOverlay as drawWandOverlay,
};
