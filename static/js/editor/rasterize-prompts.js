/**
 * Rasterize prompts of the image editor: which tools paint pixels, the confirm
 * dialog shown before such a tool edits a text, shape or placed layer, and the
 * in-place rasterize the bucket uses.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions this code calls, and the `ui.js` module instance used for the
 * dialog (passed in so this module does not import ui.js under a second
 * cache-busting URL). Whether the dialog is open is private here; the window
 * key guard reads it through `isRasterizePromptPending`.
 */
import { state } from './state.js';
import { isLayerPixelLocked as _isLayerPixelLocked } from './layer-groups.js';
import { rasterizeTextLayer as _rasterizeTextLayer } from './text-layer.js';
import { rasterizeShapeLayer as _rasterizeShapeLayer } from './shape-layer.js';
import { rasterizePlacedLayer as _rasterizePlacedLayer } from './placed-layer.js';

export function createRasterizePrompts({
  activeLayer,
  _activeParentLayer,
  _getActiveMaskLayer,
  _saveState,
  composite,
  _renderLayerPanel,
  _schedulePersist,
  uiModule,
}) {
  let _rasterizePromptPending = false;
  const _pixelPaintTools = new Set(['brush', 'pixel', 'eraser', 'clone', 'heal', 'historybrush', 'smudge', 'dodge', 'burn', 'gradient', 'bucket', 'magiceraser', 'liquify']);

  async function _offerRasterizeForTool(tool = state.tool) {
    const layer = activeLayer() || _activeParentLayer();
    if (!_pixelPaintTools.has(tool) || _getActiveMaskLayer() || state.quickMaskActive ||
        !['text', 'shape', 'placed'].includes(layer?.kind)) return false;
    return _confirmRasterizeLayer(layer);
  }

  // Rasterize a text/shape/placed layer in place without prompting. The change is
  // recorded in history, so it stays undoable. Used by tools (the bucket) that
  // should paint in a single click instead of bouncing the user through a dialog.
  function _rasterizeLayerNow(layer) {
    if (!layer || _isLayerPixelLocked(state, layer)) return false;
    if (!state.layers.includes(layer) || (activeLayer() || _activeParentLayer()) !== layer) return false;
    _saveState(`Rasterize "${layer.name}"`);
    _rasterizeTextLayer(layer);
    _rasterizeShapeLayer(layer);
    _rasterizePlacedLayer(layer);
    composite();
    _renderLayerPanel();
    _schedulePersist();
    return true;
  }

  async function _confirmRasterizeLayer(layer) {
    if (_rasterizePromptPending || _isLayerPixelLocked(state, layer)) return false;
    _rasterizePromptPending = true;
    try {
      const accepted = await uiModule.styledConfirm(
        `Rasterize "${layer.name || layer.kind}" to edit its pixels? You can undo this change.`,
        { title: 'Rasterize layer', confirmText: 'Rasterize', cancelText: 'Cancel' },
      );
      // The document or active target may have changed while the dialog was open.
      if (!accepted || !state.editorOpen || !state.layers.includes(layer) ||
          (activeLayer() || _activeParentLayer()) !== layer || _getActiveMaskLayer() ||
          _isLayerPixelLocked(state, layer)) return false;
      _saveState(`Rasterize "${layer.name}"`);
      _rasterizeTextLayer(layer);
      _rasterizeShapeLayer(layer);
      _rasterizePlacedLayer(layer);
      composite();
      _renderLayerPanel();
      _schedulePersist();
    } finally {
      _rasterizePromptPending = false;
    }
    return true;
  }

  return {
    pixelPaintTools: _pixelPaintTools,
    offerRasterizeForTool: _offerRasterizeForTool,
    rasterizeLayerNow: _rasterizeLayerNow,
    confirmRasterizeLayer: _confirmRasterizeLayer,
    isRasterizePromptPending: () => _rasterizePromptPending,
  };
}
