/**
 * Layered PSD and PSB export: collects the layer pixels, encodes them with psd.js
 * and downloads the file.
 *
 * Reads the shared `state` store directly. The factory takes the `ui.js` module
 * instance used for toasts (passed in so this module does not import ui.js under
 * a second cache-busting URL).
 */
import { state } from './state.js';
import { encodeLayeredPsd as _encodeLayeredPsd } from './psd.js';
import { renderTextLayer as _renderTextLayer } from './text-layer.js';
import { renderShapeLayer as _renderShapeLayer } from './shape-layer.js';

export function createPsdExport({ uiModule }) {
  function _blendKeyFor(blend) {
    const map = {
      'source-over': 'norm', multiply: 'mul ', screen: 'scrn', overlay: 'over',
      darken: 'dark', lighten: 'lite', 'color-dodge': 'div ', 'color-burn': 'idiv',
      'hard-light': 'hLit', 'soft-light': 'sLit', difference: 'diff', exclusion: 'smud',
      hue: 'hue ', saturation: 'sat ', color: 'colr', luminosity: 'lum ',
    };
    return map[blend] || 'norm';
  }

  function _layeredPsdPayload() {
    if (!state.layers?.length) return null;
    const descriptors = [];
    for (const layer of state.layers) {
      if (!layer.canvas) continue;
      if (layer.kind === 'text') _renderTextLayer(layer);
      else if (layer.kind === 'shape') _renderShapeLayer(layer);
      const ctx = layer.canvas.getContext('2d');
      const data = ctx.getImageData(0, 0, layer.canvas.width, layer.canvas.height).data;
      const offset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
      descriptors.push({
        name: layer.name || 'Layer',
        x: Math.round(offset.x),
        y: Math.round(offset.y),
        width: layer.canvas.width,
        height: layer.canvas.height,
        data,
        opacity: Number.isFinite(layer.opacity) ? layer.opacity : 1,
        visible: layer.visible !== false,
        blendKey: _blendKeyFor(layer.blendMode),
      });
    }
    const psb = state.imgWidth > 30000 || state.imgHeight > 30000;
    const bytes = _encodeLayeredPsd({ width: state.imgWidth, height: state.imgHeight, layers: descriptors, psb });
    const blob = new Blob([bytes], { type: 'image/vnd.adobe.photoshop' });
    const filename = psb ? 'edited-image.psb' : 'edited-image.psd';
    // Base64 (for callers that want the bytes back, e.g. the editor agent API).
    let dataUrl = null;
    try {
      if (bytes.length <= 16 * 1024 * 1024) {
        let bin = '';
        const chunk = 0x8000;
        for (let i = 0; i < bytes.length; i += chunk) {
          bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
        }
        dataUrl = 'data:image/vnd.adobe.photoshop;base64,' + btoa(bin);
      }
    } catch (_) { dataUrl = null; }
    return { bytes, blob, filename, psb, dataUrl, layerNames: descriptors.map((d) => d.name) };
  }

  function _exportLayeredPsd() {
    const payload = _layeredPsdPayload();
    if (!payload) return null;
    const url = URL.createObjectURL(payload.blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = payload.filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    if (uiModule?.showToast) uiModule.showToast(payload.psb ? 'Exported layered PSB' : 'Exported layered PSD');
    return payload;
  }

  return {
    exportLayeredPsd: _exportLayeredPsd,
  };
}
