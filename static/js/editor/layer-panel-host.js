/**
 * Layer panel glue of the image editor: the layer panel renderer and the
 * `_renderLayerPanel` every edit calls, the coalesced side panel refresh, the
 * reveal used by tools that add a layer, and the replace source / rasterize
 * commands of a placed layer.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions these call, `dragSort.js`, and the `ui.js` module instance used
 * for toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL). The side panels live per editor instance: _buildEditor
 * hands their refresh over through `setSidePanelRefresh` and closeEditor
 * clears it.
 */
import { state } from './state.js';
import { createLayerPanelRenderer } from './layer-panel.js';
import { openLayerStyleMenu } from './layer-style-menu.js';
import {
  rasterizePlacedLayer as _rasterizePlacedLayer,
  replacePlacedSource as _replacePlacedSource,
} from './placed-layer.js';

export function createLayerPanelHost({
  _saveState,
  composite,
  _schedulePersist,
  _addRetainedEffect,
  _showLayerThumb,
  _hideLayerThumb,
  _loadLayerAlphaAsSelection,
  _loadMaskAsSelection,
  _selectionMaskAsDocument,
  _openFxPopup,
  _editAdjLayer,
  _editRetainedEffect,
  _addEffectMask,
  _rasterizeEffects,
  createLayer,
  _renderLayerOutput,
  _lassoToMask,
  _wandToMask,
  _getActiveMaskLayer,
  _syncTextControls,
  _syncShapeControls,
  _layerGeometry,
  _syncFxPanelToActiveLayerIfPresent,
  dragSortModule,
  uiModule,
}) {
  function _replacePlacedLayerFromFile(layer) {
    if (layer?.kind !== 'placed') return;
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = 'image/*';
    input.addEventListener('change', () => {
      const file = input.files?.[0];
      if (!file) return;
      const url = URL.createObjectURL(file);
      const image = new Image();
      image.onload = () => {
        try {
          const source = document.createElement('canvas');
          source.width = image.naturalWidth || image.width;
          source.height = image.naturalHeight || image.height;
          source.getContext('2d').drawImage(image, 0, 0);
          _saveState(`Replace source for "${layer.name}"`);
          const rendered = _replacePlacedSource(layer, source, file.name || 'Placed image');
          if (!rendered) throw new Error('The selected layer is no longer a placed image.');
          state.layerOffsets.set(layer.id, rendered.offset);
          composite();
          _renderLayerPanel();
          _schedulePersist();
          uiModule?.showToast('Placed image replaced');
        } catch (error) {
          uiModule?.showToast(error?.message || 'Could not replace placed image');
        } finally {
          URL.revokeObjectURL(url);
        }
      };
      image.onerror = () => {
        URL.revokeObjectURL(url);
        uiModule?.showToast('Could not read replacement image');
      };
      image.src = url;
    }, { once: true });
    input.click();
  }

  function _rasterizePlacedLayerCommand(layer) {
    if (layer?.kind !== 'placed') return;
    _saveState(`Rasterize "${layer.name}"`);
    if (!_rasterizePlacedLayer(layer)) return;
    composite();
    _renderLayerPanel();
    _schedulePersist();
    uiModule?.showToast('Placed layer rasterized');
  }

  // Side-panel refresh hook. Set inside openEditor (after createColorPanels);
  // _renderLayerPanel is module-level but the panels live per-editor-instance,
  // so we stash the refresh callback here. Refreshes are coalesced to one per
  // frame and skipped while the rail is hidden so drags stay smooth.
  let _refreshSidePanels = null;
  let _sidePanelsRaf = 0;
  function _scheduleSidePanelRefresh() {
    if (!_refreshSidePanels || _sidePanelsRaf) return;
    const rail = state.container?.querySelector?.('.ge-right-panel') || document.querySelector('.ge-right-panel');
    if (rail && rail.offsetWidth === 0) return;
    _sidePanelsRaf = requestAnimationFrame(() => {
      _sidePanelsRaf = 0;
      try { _refreshSidePanels?.(); } catch (_) { /* panel not ready */ }
    });
  }

  // Layer-panel renderer — implementation in editor/layer-panel.js.
  // Wrap to the legacy name so the dozens of `_renderLayerPanel()` call
  // sites scattered across the file keep working unchanged.
  const _layerPanelRenderer = createLayerPanelRenderer({
    openLayerStyles: (layer, anchor) => openLayerStyleMenu(anchor, type => {
      state.activeGroupId = null;
      state.activeLayerId = layer.id;
      void _addRetainedEffect(type);
    }),
    composite,
    saveState: _saveState,
    showLayerThumb: (row, layer) => _showLayerThumb(row, layer),
    hideLayerThumb: () => _hideLayerThumb(),
    loadLayerAlphaAsSelection: (layer) => _loadLayerAlphaAsSelection(layer),
    loadMaskAsSelection: (layer, mask) => _loadMaskAsSelection(layer, mask),
    getDocumentSelection: () => _selectionMaskAsDocument({ materializeLasso: true }),
    openFxPopup: (layer, anchor) => _openFxPopup(layer, anchor),
    editAdjLayer: (layer, adj, anchor) => _editAdjLayer(layer, adj, anchor),
    editRetainedEffect: (layer, effect, anchor) => _editRetainedEffect(layer, effect, anchor),
    addEffectMask: (layer, effect) => _addEffectMask(layer, effect),
    rasterizeEffects: (layer) => _rasterizeEffects(layer),
    createLayer,
    renderLayer: (layer) => _renderLayerOutput(layer),
    replacePlacedLayer: (layer) => _replacePlacedLayerFromFile(layer),
    rasterizePlacedLayer: (layer) => _rasterizePlacedLayerCommand(layer),
    lassoToMask: () => _lassoToMask(),
    wandToMask: () => _wandToMask(),
    getActiveMaskLayer: () => _getActiveMaskLayer(),
    onSelectLayer: () => { _syncTextControls(); _syncShapeControls(); _layerGeometry.sync(); _scheduleSidePanelRefresh(); },
    syncFxPanelToActiveLayerIfPresent: () => _syncFxPanelToActiveLayerIfPresent(),
    dragSortModule,
    uiModule,
  });
  function _renderLayerPanel() {
    const result = _layerPanelRenderer.render();
    _layerPanelRenderer.refreshPreviews();
    _syncTextControls();
    _syncShapeControls();
    _layerGeometry.sync();
    // Keep the dock side panels (histogram/info/navigator/channels) in sync with
    // the active layer after every edit — they are otherwise only drawn once at
    // build time and would stay blank.
    _scheduleSidePanelRefresh();
    return result;
  }

  function _revealLayerPanel() {
    requestAnimationFrame(() => {
      const panel = state.container?.querySelector?.('.ge-right-panel') ||
        document.querySelector('.ge-right-panel');
      if (!panel) return;
      panel.classList.remove('minimized');
      panel.classList.add('expanded');
    });
  }

  function _setSidePanelRefresh(refresh) {
    _refreshSidePanels = refresh;
  }

  return {
    layerPanelRenderer: _layerPanelRenderer,
    renderLayerPanel: _renderLayerPanel,
    revealLayerPanel: _revealLayerPanel,
    setSidePanelRefresh: _setSidePanelRefresh,
  };
}
