/**
 * Perspective crop: opens the corner tool and replaces the document with the
 * warped result. Reads the shared `state` store directly; the factory takes the
 * coordinator functions it calls and the corner tool.
 */
import { state } from './state.js';
import { perspectiveCropSize as _perspectiveCropSize, perspectiveCropCanvas as _perspectiveCropCanvas } from './perspective-crop.js';

export function createPerspectiveCropCommands({
  _perspectiveCropTool,
  _saveState,
  _restoreDraft,
  _fitZoom,
  composite,
  _renderLayerPanel,
}) {
  async function _applyPerspectiveCrop(corners) {
    if (!Array.isArray(corners) || corners.length < 4 || !state.mainCanvas) return null;
    const src = document.createElement('canvas');
    src.width = state.imgWidth;
    src.height = state.imgHeight;
    src.getContext('2d').drawImage(state.mainCanvas, 0, 0);
    const size = _perspectiveCropSize(corners, state.imgWidth, state.imgHeight);
    const warped = _perspectiveCropCanvas(src, corners, size.width, size.height);
    _saveState('Perspective crop');
    const id = 'layer-pc-' + Date.now().toString(36);
    await _restoreDraft({
      imgWidth: size.width,
      imgHeight: size.height,
      colorMode: state.colorMode || 'rgb',
      bitDepth: 8,
      activeLayerId: id,
      layers: [{ id, name: 'Perspective Crop', canvasW: size.width, canvasH: size.height, offset: { x: 0, y: 0 }, dataUrl: warped.toDataURL('image/png'), visible: true, opacity: 1 }],
      groups: [],
      savedSelections: [],
    });
    try { _fitZoom(); } catch (_) {}
    composite();
    _renderLayerPanel();
    return { width: size.width, height: size.height };
  }

  function _openPerspectiveCrop() {
    _perspectiveCropTool.open();
  }

  return {
    applyPerspectiveCrop: _applyPerspectiveCrop,
    openPerspectiveCrop: _openPerspectiveCrop,
  };
}
