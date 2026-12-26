/**
 * Adjustment layers of the image editor: the FX and adjustment popups, adding
 * an adjustment layer, and the canvas an adjustment layer reads (everything
 * drawn below it).
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions this code calls.
 */
import { state } from './state.js';
import { renderLayerPixelAdjustments as _renderLayerPixelAdjustmentsImpl } from './fx/pixel-pass.js';
import { createAdjPopupSystem } from './fx/adj-popup.js';
import {
  adjustmentsKey as _adjustmentsKey,
  adjLayerLabel as _adjLayerLabel,
  defaultAdjParams as _defaultAdjParams,
} from './layer-helpers.js';
import { drawAdjustmentLayer as _drawAdjustmentLayer } from './adjustment-layer.js';
import { drawGroupedLayers as _drawGroupedLayers } from './layer-groups.js';
import { createLayer } from './layer-model.js';

// Per-pixel Levels + Color Balance. Renders the layer.canvas into a
// cached canvas (layer._adjCache) with the LUT-style transforms applied.
// CSS-filter adjustments (B/C/S/H) are still applied at composite() on
// top of this cache.
// Pixel-pass adjustment math lives in editor/fx/pixel-pass.js. This
// wrapper forwards the layer + a fresh adjustments-cache key so
// existing callers stay unchanged.
function _renderLayerPixelAdjustments(layer) {
  return _renderLayerPixelAdjustmentsImpl(layer, _adjustmentsKey(layer.adjustments));
}

export { _renderLayerPixelAdjustments as renderLayerPixelAdjustments };

export function createAdjustmentLayers({
  composite,
  _saveState,
  _renderLayerPanel,
  _renderLayerOutput,
  _schedulePersist,
}) {
  // Layer FX popup — floating window bound to a specific layer. Sliders
  // edit that layer's adjustments and live-update composite(). The popup
  // stays open across clicks elsewhere unless dismissed via its × button.

  // FX / adjustment-popup machinery — full implementation in
  // editor/fx/adj-popup.js. Wrappers preserve the legacy names that
  // every layer-row FX button, panel-row click, and undo/redo path
  // already references.
  const _adjPopupSystem = createAdjPopupSystem({
    composite,
    saveState: _saveState,
    renderLayerPanel: () => _renderLayerPanel(),
    getAdjustmentSource: layer => _adjustmentSourceCanvas(layer),
    schedulePersist: () => _schedulePersist(),
  });
  const _closeFxPopup                     = _adjPopupSystem.closeFxPopup;
  const _ensureAdjustments                = _adjPopupSystem.ensureAdjustments;
  const _ensureFxDock                     = _adjPopupSystem.ensureFxDock;
  const _closeFxMenu                      = _adjPopupSystem.closeFxMenu;
  const _openFxPopup                      = _adjPopupSystem.openFxPopup;
  const _openAdjPopup                     = _adjPopupSystem.openAdjPopup;
  const _editAdjLayer                     = _adjPopupSystem.editAdjLayer;
  const _closeAdjPopup                    = _adjPopupSystem.closeAdjPopup;
  const _minimiseAdjPopup                 = _adjPopupSystem.minimiseAdjPopup;
  const _syncFxPanelToActiveLayerIfPresent = _adjPopupSystem.syncFxPanelToActiveLayerIfPresent;

  function _addAdjustmentLayer(type, anchorEl) {
    const undoLength = state.undoStack.length;
    _saveState(`Add ${_adjLayerLabel(type)} adjustment layer`);
    const layer = createLayer(_adjLayerLabel(type), state.imgWidth, state.imgHeight);
    layer.kind = 'adjustment';
    layer.adjustment = { type, params: _defaultAdjParams(type) };
    layer.locks = { pixels: true, transparency: true, position: true };
    layer._newAdjustmentLayer = true;
    layer._newAdjustmentUndoLength = undoLength;
    const activeIndex = state.layers.findIndex(item => item.id === state.activeLayerId);
    const insertIndex = activeIndex >= 0 ? activeIndex + 1 : state.layers.length;
    state.layers.splice(insertIndex, 0, layer);
    const activeGroup = (state.layerGroups || []).find(group => (group.layerIds || []).includes(state.activeLayerId));
    if (activeGroup) activeGroup.layerIds.push(layer.id);
    state.activeLayerId = layer.id;
    state.selectedLayerIds = [layer.id];
    _renderLayerPanel();
    composite();
    const row = document.querySelector(`.ge-layer-item[data-layer-id="${CSS.escape(layer.id)}"]`);
    _openAdjPopup(layer, type, anchorEl || row, layer.adjustment);
  }

  function _adjustmentSourceCanvas(layer) {
    const canvas = document.createElement('canvas');
    canvas.width = state.imgWidth;
    canvas.height = state.imgHeight;
    const index = state.layers.findIndex(item => item.id === layer?.id);
    if (index <= 0) return canvas;
    const layers = state.layers.slice(0, index);
    const validIds = new Set(layers.map(item => item.id));
    const view = {
      ...state,
      layers,
      layerGroups: (state.layerGroups || []).map(group => ({
        ...group,
        layerIds: (group.layerIds || []).filter(id => validIds.has(id)),
        masks: [...(group.masks || [])],
      })),
      clippingCompositeCanvas: null,
      groupCompositeCanvases: new Map(),
    };
    const renderLayer = item => _renderLayerOutput(item);
    _drawGroupedLayers(
      canvas.getContext('2d'),
      view,
      renderLayer,
      (target, item, base) => _drawAdjustmentLayer(target, view, item, base, renderLayer),
    );
    return canvas;
  }

  return {
    closeFxPopup: _closeFxPopup,
    ensureAdjustments: _ensureAdjustments,
    ensureFxDock: _ensureFxDock,
    closeFxMenu: _closeFxMenu,
    openFxPopup: _openFxPopup,
    openAdjPopup: _openAdjPopup,
    editAdjLayer: _editAdjLayer,
    closeAdjPopup: _closeAdjPopup,
    minimiseAdjPopup: _minimiseAdjPopup,
    syncFxPanelToActiveLayerIfPresent: _syncFxPanelToActiveLayerIfPresent,
    addAdjustmentLayer: _addAdjustmentLayer,
  };
}
