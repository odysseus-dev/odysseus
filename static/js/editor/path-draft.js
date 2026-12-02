/**
 * Path tool layer: the draft path layer while it is being drawn, its commit and
 * cancel, and the Finish and Cancel buttons of the Path options.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions this calls, the path tool, and the `ui.js` module instance used for
 * toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL).
 */
import { state } from './state.js';
import { createLayer } from './layer-model.js';
import {
  normalizeShapeData as _normalizeShapeData,
  renderShapeLayer as _renderShapeLayer,
} from './shape-layer.js';

export function createPathDraft({
  _renderLayerPanel,
  _schedulePersist,
  _pathTool,
  uiModule,
}) {
  // Vector pen / path tool — creates a shape layer of type 'path' via a
  // click-polyline. Distinct from the pen-SELECTION tool above.
  function _pathStyle() {
    const fill = document.getElementById('ge-path-fill');
    const stroke = document.getElementById('ge-path-stroke');
    const width = document.getElementById('ge-path-stroke-width');
    const closed = document.getElementById('ge-path-closed');
    const strokeWidth = Number(width?.value);
    return {
      fillColor: fill?.value || state.color || '#ffffff',
      strokeColor: stroke?.value || '#111111',
      strokeWidth: Number.isFinite(strokeWidth) ? strokeWidth : 2,
      closed: closed ? closed.checked : true,
    };
  }

  function _ensurePathLayer() {
    const layer = createLayer('Path', 1, 1);
    const style = _pathStyle();
    layer.kind = 'shape';
    layer.shape = _normalizeShapeData({
      type: 'path',
      pathPoints: [{ x: 0, y: 0 }],
      closed: style.closed,
      fillColor: style.fillColor,
      strokeColor: style.strokeColor,
      strokeWidth: style.strokeWidth,
    });
    state.layers.push(layer);
    state.layerOffsets.set(layer.id, { x: 0, y: 0 });
    state.activeLayerId = layer.id;
    state.selectedLayerIds = [layer.id];
    _renderLayerPanel();
    return layer;
  }

  function _drawPathDraft(layer, points) {
    if (!layer || !Array.isArray(points) || !points.length) return;
    const xs = points.map(point => point.x);
    const ys = points.map(point => point.y);
    const minX = Math.min(...xs);
    const minY = Math.min(...ys);
    const style = _pathStyle();
    layer.shape = _normalizeShapeData({
      ...layer.shape,
      type: 'path',
      pathPoints: points.map(point => ({ x: point.x - minX, y: point.y - minY })),
      width: Math.max(1, Math.max(...xs) - minX),
      height: Math.max(1, Math.max(...ys) - minY),
      closed: style.closed,
      fillColor: style.fillColor,
      strokeColor: style.strokeColor,
      strokeWidth: style.strokeWidth,
    });
    _renderShapeLayer(layer);
    state.layerOffsets.set(layer.id, { x: minX, y: minY });
    _renderLayerPanel();
  }

  function _commitPathDraft() {
    _renderLayerPanel();
    _schedulePersist();
    if (uiModule?.showToast) uiModule.showToast('Path created');
  }

  function _cancelPathDraft(layer) {
    if (!layer) return;
    const index = state.layers.indexOf(layer);
    if (index >= 0) state.layers.splice(index, 1);
    state.layerOffsets.delete(layer.id);
    state.selectedLayerIds = (state.selectedLayerIds || []).filter(id => id !== layer.id);
    if (state.activeLayerId === layer.id) {
      state.activeLayerId = state.layers.length ? state.layers[state.layers.length - 1].id : null;
    }
    _renderLayerPanel();
  }

  let _pathControlsWired = false;
  function _wirePathControls() {
    if (_pathControlsWired) return;
    _pathControlsWired = true;
    document.getElementById('ge-path-finish')?.addEventListener('click', () => _pathTool.finish());
    document.getElementById('ge-path-cancel')?.addEventListener('click', () => _pathTool.cancel());
  }

  return {
    ensurePathLayer: _ensurePathLayer,
    drawPathDraft: _drawPathDraft,
    commitPathDraft: _commitPathDraft,
    cancelPathDraft: _cancelPathDraft,
    wirePathControls: _wirePathControls,
  };
}
