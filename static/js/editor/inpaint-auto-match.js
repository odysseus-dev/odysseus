/**
 * Matches the colour and light of the last inpaint result to the pixels around
 * its mask, as two adjustment layers.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions this calls and the `ui.js` module instance used for
 * toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL).
 */
import { state } from './state.js';

export function createInpaintAutoMatch({
  _saveState,
  composite,
  _renderLayerPanel,
  uiModule,
}) {
  function _autoMatchLastInpaintLayer() {
    const layer = state.layers.find(l => l.id === state.lastInpaintLayerId);
    const src = layer?.inpaintSource;
    if (!layer || !src?.base || !src?.mask) {
      if (uiModule) uiModule.showToast('Run inpaint first');
      return;
    }
    const w = state.imgWidth;
    const h = state.imgHeight;
    let baseData, resultData, maskData;
    try {
      baseData = src.base.getContext('2d').getImageData(0, 0, w, h).data;
      resultData = layer.canvas.getContext('2d').getImageData(0, 0, w, h).data;
      maskData = src.mask.getContext('2d').getImageData(0, 0, w, h).data;
    } catch (err) {
      if (uiModule) uiModule.showToast('Auto match failed: cannot read pixels');
      return;
    }

    const inside = { r: 0, g: 0, b: 0, y: 0, n: 0 };
    const outside = { r: 0, g: 0, b: 0, y: 0, n: 0 };
    const step = Math.max(1, Math.round(Math.max(w, h) / 900));
    const radius = Math.max(2, Math.round(Math.min(w, h) * 0.006));
    const sample = (bucket, data, idx) => {
      const r = data[idx], g = data[idx + 1], b = data[idx + 2];
      bucket.r += r; bucket.g += g; bucket.b += b;
      bucket.y += 0.2126 * r + 0.7152 * g + 0.0722 * b;
      bucket.n++;
    };
    const isMasked = (x, y) => {
      if (x < 0 || y < 0 || x >= w || y >= h) return false;
      return maskData[(y * w + x) * 4 + 3] > 24;
    };
    for (let y = radius; y < h - radius; y += step) {
      for (let x = radius; x < w - radius; x += step) {
        const idx = (y * w + x) * 4;
        const m = maskData[idx + 3] > 24;
        let touchesOther = false;
        for (let dy = -radius; dy <= radius && !touchesOther; dy += radius) {
          for (let dx = -radius; dx <= radius; dx += radius) {
            if (!dx && !dy) continue;
            if (isMasked(x + dx, y + dy) !== m) {
              touchesOther = true;
              break;
            }
          }
        }
        if (!touchesOther) continue;
        if (m && resultData[idx + 3] > 24) sample(inside, resultData, idx);
        else if (!m && baseData[idx + 3] > 24) sample(outside, baseData, idx);
      }
    }
    if (inside.n < 20 || outside.n < 20) {
      if (uiModule) uiModule.showToast('Auto match needs a larger mask edge');
      return;
    }
    for (const b of [inside, outside]) {
      b.r /= b.n; b.g /= b.n; b.b /= b.n; b.y /= b.n;
    }
    const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    const dr = clamp((outside.r - inside.r) * 0.55, -55, 55);
    const dg = clamp((outside.g - inside.g) * 0.55, -55, 55);
    const db = clamp((outside.b - inside.b) * 0.55, -55, 55);
    const dy = clamp((outside.y - inside.y) * 0.35, -35, 35);
    if (!layer.adjLayers) layer.adjLayers = [];
    layer.adjLayers = layer.adjLayers.filter(a => a.id !== 'auto-match-color' && a.id !== 'auto-match-light');
    layer.adjLayers.push({
      id: 'auto-match-light',
      type: 'brightness-contrast',
      params: {
        brightness: clamp(1 + (dy / 255), 0.75, 1.25),
        contrast: 1,
      },
      opacity: 0.7,
      visible: true,
    });
    layer.adjLayers.push({
      id: 'auto-match-color',
      type: 'color-balance',
      params: {
        shadows: { r: dr * 0.45, g: dg * 0.45, b: db * 0.45 },
        midtones: { r: dr, g: dg, b: db },
        highlights: { r: dr * 0.35, g: dg * 0.35, b: db * 0.35 },
      },
      opacity: 0.75,
      visible: true,
    });
    _saveState('Auto match inpaint color');
    composite();
    _renderLayerPanel();
    if (uiModule) uiModule.showToast('Auto matched color');
  }

  return {
    autoMatchLastInpaintLayer: _autoMatchLastInpaintLayer,
  };
}
