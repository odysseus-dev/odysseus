/**
 * Patch and Content-Aware Move: apply the selection offset to the pixels of the
 * active layer. The pixel work lives in patch-ops.js. Reads the shared `state`
 * store directly; the factory takes the two coordinator functions it calls.
 */
import { state } from './state.js';
import { activeLayer } from './layer-model.js';
import { isLayerPixelLocked as _isLayerPixelLocked } from './layer-groups.js';
import { patchRegion as _patchRegion, contentAwareMove as _contentAwareMove } from './patch-ops.js';

export function createPatchCommands({
  _saveState,
  composite,
}) {
  function _patchCreateCanvas(w, h) {
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(w));
    canvas.height = Math.max(1, Math.round(h));
    return canvas;
  }

  function _patchTargetLayer() {
    const layer = activeLayer();
    if (!layer) throw new Error('select a layer');
    if (layer.kind === 'placed') throw new Error('rasterize the placed layer before patching');
    if (layer.kind && layer.kind !== 'raster') throw new Error('rasterize the layer before patching');
    if (_isLayerPixelLocked(state, layer)) throw new Error('unlock image pixels before patching');
    return layer;
  }

  function _patchWriteLayer(layer, canvas) {
    if (layer.canvas.width !== canvas.width || layer.canvas.height !== canvas.height) {
      layer.canvas.width = canvas.width;
      layer.canvas.height = canvas.height;
    }
    layer.ctx.clearRect(0, 0, layer.canvas.width, layer.canvas.height);
    layer.ctx.drawImage(canvas, 0, 0);
    layer._adjFinal = null;
    layer._adjFinalKey = null;
    layer._stagedAdj = null;
    layer._editingAdjId = null;
    composite();
  }

  function _applyPatchOffset(dx, dy, { history = true } = {}) {
    const layer = _patchTargetLayer();
    if (!state.wandMask) throw new Error('no selection');
    if (history) _saveState('Patch');
    const offset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const result = _patchRegion(_patchCreateCanvas, layer.canvas, state.wandMask, offset, dx, dy, 4);
    _patchWriteLayer(layer, result);
    return { dx, dy };
  }

  function _applyContentAwareMove(dx, dy, { history = true } = {}) {
    const layer = _patchTargetLayer();
    if (!state.wandMask) throw new Error('no selection');
    if (history) _saveState('Content-Aware Move');
    const offset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const result = _contentAwareMove(_patchCreateCanvas, layer.canvas, state.wandMask, offset, dx, dy);
    _patchWriteLayer(layer, result);
    return { dx, dy };
  }

  return {
    applyPatchOffset: _applyPatchOffset,
    applyContentAwareMove: _applyContentAwareMove,
  };
}
