/**
 * Pixel clipboard and selection-to-layer commands of the image editor: resolve
 * the layer or mask that pixel commands act on, copy and cut, delete the
 * selected pixels, copy them to a new layer, and turn a lasso into a mask.
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions these commands call, and the `ui.js` module instance
 * used for toasts (passed in so this module does not import ui.js under a
 * second cache-busting URL).
 */
import { state } from './state.js';
import {
  groupAncestors as _groupAncestors,
  isLayerEffectivelyLocked as _isLayerEffectivelyLocked,
  isLayerPixelLocked as _isLayerPixelLocked,
  isLayerTransparencyLocked as _isLayerTransparencyLocked,
} from './layer-groups.js';
import { selectionMaskForLayer as _selectionMaskForLayer } from './selection-mask.js';

export function createPixelClipboard({
  _rasterizeLayerNow,
  _confirmRasterizeLayer,
  activeLayer,
  _getActiveMaskLayer,
  _selectionMaskAsDocument,
  _saveState,
  composite,
  _renderLayerPanel,
  _deselectSelection,
  createLayer,
  _revealLayerPanel,
  _ensureActiveMaskLayer,
  _buildLassoMask,
  uiModule,
}) {
  function _hasMaskPixels() {
    if (!state.maskCanvas || !state.maskCtx) return false;
    try {
      const d = state.maskCtx.getImageData(0, 0, state.maskCanvas.width, state.maskCanvas.height).data;
      for (let i = 3; i < d.length; i += 4) if (d[i] > 0) return true;
    } catch (_) {}
    return false;
  }

  async function _canMutateLayerPixels(layer, action = 'editing pixels') {
    if (!layer) return false;
    if (layer.kind === 'adjustment') {
      uiModule?.showToast(`Select a pixel layer or mask before ${action}`);
      return false;
    }
    if (!['placed', 'text', 'shape'].includes(layer.kind)) return true;
    if (action === 'cutting pixels') return _rasterizeLayerNow(layer);
    return _confirmRasterizeLayer(layer);
  }

  function _readPixelTarget() {
    const parent = activeLayer();
    const mask = _getActiveMaskLayer();
    const surface = mask || parent;
    if (!surface?.canvas) return null;
    const parentOffset = state.layerOffsets.get(parent?.id) || { x: 0, y: 0 };
    const offset = mask
      ? (mask.mode === 'layer' && mask.space !== 'document'
        ? { x: parentOffset.x + (mask.offset?.x || 0), y: parentOffset.y + (mask.offset?.y || 0) }
        : { x: 0, y: 0 })
      : parentOffset;
    return { parent, mask, canvas: surface.canvas, ctx: surface.ctx || surface.canvas.getContext('2d'), offset };
  }

  async function _preparePixelTarget(action, { erase = false } = {}) {
    const parent = activeLayer();
    const mask = _getActiveMaskLayer();
    const group = (state.layerGroups || []).find(item => item.id === state.activeGroupId);
    const ownerLocked = group && mask?.mode === 'group'
      ? group.locked || _groupAncestors(state, group).some(item => item.locked)
      : _isLayerEffectivelyLocked(state, parent);
    if (!parent && !mask) { uiModule?.showToast('Select a layer or mask first'); return null; }
    if (ownerLocked || mask?.locked || (!mask && _isLayerPixelLocked(state, parent))) {
      uiModule?.showToast('Unlock the selected layer or mask first'); return null;
    }
    if (!mask && erase && _isLayerTransparencyLocked(state, parent)) {
      uiModule?.showToast('Unlock transparent pixels before erasing'); return null;
    }
    if (!mask && !await _canMutateLayerPixels(parent, action)) return null;
    if (activeLayer() !== parent || _getActiveMaskLayer() !== mask) return null;
    return _readPixelTarget();
  }

  function _captureSelectedPixels(target) {
    const selection = _selectionMaskAsDocument({ materializeLasso: true });
    const canvas = document.createElement('canvas');
    canvas.width = target.canvas.width;
    canvas.height = target.canvas.height;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(target.canvas, 0, 0);
    if (selection) {
      ctx.globalCompositeOperation = 'destination-in';
      ctx.drawImage(_selectionMaskForLayer(selection, 'document', target.offset, canvas.width, canvas.height), 0, 0);
    }
    return canvas;
  }

  function _trimCanvasToAlpha(canvas) {
    const w = canvas.width, h = canvas.height;
    if (!w || !h) return { canvas, x: 0, y: 0 };
    let data;
    try { data = canvas.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, w, h).data; }
    catch (_) { return { canvas, x: 0, y: 0 }; }
    let minX = w, minY = h, maxX = -1, maxY = -1;
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        if (data[(y * w + x) * 4 + 3] > 0) {
          if (x < minX) minX = x;
          if (x > maxX) maxX = x;
          if (y < minY) minY = y;
          if (y > maxY) maxY = y;
        }
      }
    }
    if (maxX < 0) return { canvas, x: 0, y: 0 };
    const tw = maxX - minX + 1, th = maxY - minY + 1;
    if (tw === w && th === h) return { canvas, x: 0, y: 0 };
    const out = document.createElement('canvas');
    out.width = tw;
    out.height = th;
    out.getContext('2d').drawImage(canvas, -minX, -minY);
    return { canvas: out, x: minX, y: minY };
  }

  async function _copyPixelsToClipboard({ cut = false } = {}) {
    const target = cut ? await _preparePixelTarget('cutting pixels', { erase: true }) : _readPixelTarget();
    if (!target) return;
    // Snug copy: keep only the selected pixels' bounding box so pasting a
    // selection no longer produces a layer the size of the whole source layer.
    const trimmed = _trimCanvasToAlpha(_captureSelectedPixels(target));
    const canvas = trimmed.canvas;
    state.internalClipboard = canvas;
    state.internalClipboardOffset = { x: target.offset.x + trimmed.x, y: target.offset.y + trimmed.y };
    state.internalClipboardFresh = true;
    if (cut) {
      if (state.wandMask) await _wandDeleteSelection({ message: 'Selection cut' });
      else {
        _saveState('Cut pixels');
        target.ctx.clearRect(0, 0, target.canvas.width, target.canvas.height);
        composite();
        _renderLayerPanel();
      }
    }
    canvas.toBlob(blob => {
      if (blob && navigator.clipboard?.write && typeof ClipboardItem !== 'undefined') {
        navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })])
          .then(() => uiModule?.showToast(cut ? 'Cut to clipboard' : 'Copied to clipboard'))
          .catch(() => uiModule?.showToast(cut ? 'Cut (editor only)' : 'Copied (editor only)'));
      } else uiModule?.showToast(cut ? 'Cut (editor only)' : 'Copied (editor only)');
    }, 'image/png');
  }

  async function _wandDeleteSelection({ saveHistory = true, message = 'Selection deleted' } = {}) {
    if (!state.wandMask) return;
    const selection = _selectionMaskAsDocument({ materializeLasso: true });
    const layer = await _preparePixelTarget('erasing pixels', { erase: true });
    if (!layer || !selection) return;
    if (saveHistory) _saveState();
    const layerMask = _selectionMaskForLayer(
      selection,
      'document',
      layer.offset,
      layer.canvas.width,
      layer.canvas.height,
    );
    // Use destination-out with the mask to erase the selected pixels.
    layer.ctx.save();
    layer.ctx.globalCompositeOperation = 'destination-out';
    layer.ctx.drawImage(layerMask, 0, 0);
    layer.ctx.restore();
    _deselectSelection({ saveHistory: false, remember: false });
    _renderLayerPanel();
    uiModule?.showToast(message);
  }

  function _wandCopyToNewLayer({ saveHistory = true, activate = true, announce = true, name = 'Selection' } = {}) {
    if (!_selectionMaskAsDocument({ materializeLasso: true })) return;
    const src = _readPixelTarget();
    if (!src) return;
    if (saveHistory) _saveState();
    const trimmed = _trimCanvasToAlpha(_captureSelectedPixels(src));
    const newLayer = createLayer(name, trimmed.canvas.width, trimmed.canvas.height);
    newLayer.ctx.drawImage(trimmed.canvas, 0, 0);
    state.layerOffsets.set(newLayer.id, { x: src.offset.x + trimmed.x, y: src.offset.y + trimmed.y });
    const idx = state.layers.findIndex(l => l.id === src.parent?.id);
    state.layers.splice(idx + 1, 0, newLayer);
    if (activate) {
      state.activeLayerId = newLayer.id;
      state.selectedLayerIds = [newLayer.id];
      state.activeGroupId = null;
    }
    composite();
    _renderLayerPanel();
    _revealLayerPanel();
    if (announce && uiModule) uiModule.showToast('Copied to new layer');
    return newLayer;
  }

  async function _lassoDeleteSelection() {
    if (!_selectionMaskAsDocument({ materializeLasso: true })) return;
    return _wandDeleteSelection();
  }

  function _lassoCopyToLayer() {
    return _wandCopyToNewLayer({ name: 'Wand copy' });
  }

  function _lassoToMask() {
    if (state.lassoPoints.length < 3) return;
    // Get-or-create a mask sub-layer on the active parent layer and
    // repoint the global mask plumbing at it.
    const mask = _ensureActiveMaskLayer();
    if (!mask) return;
    state.maskCanvas = mask.canvas;
    state.maskCtx = mask.ctx;

    // Fill selection into the mask with feather + grow/shrink applied.
    const feather = parseInt(document.getElementById('ge-lasso-feather')?.value || '0');
    const grow = parseInt(document.getElementById('ge-lasso-grow')?.value || '0');
    const lassoFill = _buildLassoMask(state.maskCanvas.width, state.maskCanvas.height, 0, 0, feather, grow);
    const maskData = lassoFill.getContext('2d').getImageData(0, 0, state.maskCanvas.width, state.maskCanvas.height);
    const curData = state.maskCtx.getImageData(0, 0, state.maskCanvas.width, state.maskCanvas.height);
    // Merge: add the new selection to existing mask
    for (let i = 0; i < maskData.data.length; i += 4) {
      const val = maskData.data[i];
      if (val > curData.data[i]) {
        curData.data[i] = val;
        curData.data[i + 1] = val;
        curData.data[i + 2] = val;
        curData.data[i + 3] = val;
      }
    }
    state.maskCtx.putImageData(curData, 0, 0);

    // Stay on the Lasso tool — just bake the selection into the mask.
    // Keep the lasso points so the user can keep tweaking; clear the
    // active-shape state so the next click starts fresh if they want.
    state.lassoPoints = [];
    composite();
    _renderLayerPanel();
    uiModule.showToast('Selection added to mask');
  }

  return {
    canMutateLayerPixels: _canMutateLayerPixels,
    readPixelTarget: _readPixelTarget,
    preparePixelTarget: _preparePixelTarget,
    copyPixelsToClipboard: _copyPixelsToClipboard,
    wandDeleteSelection: _wandDeleteSelection,
    wandCopyToNewLayer: _wandCopyToNewLayer,
    lassoDeleteSelection: _lassoDeleteSelection,
    lassoCopyToLayer: _lassoCopyToLayer,
    lassoToMask: _lassoToMask,
  };
}
