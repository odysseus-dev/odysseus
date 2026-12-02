/**
 * Pixel measurements of the open document, for Quick Edit and the AI tools:
 * the bounds of the real content, the average colour along its edge, named
 * colour lookup, and the harmonize masks. Reads the shared `state` store and
 * needs nothing from the coordinator.
 */
import { state } from './state.js';
import {
  layerUnionAlpha as _layerUnionAlphaImpl,
  seamMask as _seamMaskImpl,
  layerBodyMask as _layerBodyMaskImpl,
} from './harmonize-masks.js';

// True when a layer's canvas is a single flat colour (e.g. the white blank-canvas
// Background fill or an empty transparent layer) — i.e. padding, not content.
function _layerIsUniform(canvas) {
  const w = canvas.width;
  const h = canvas.height;
  if (!w || !h) return true;
  const d = canvas.getContext('2d').getImageData(0, 0, w, h).data;
  const r0 = d[0], g0 = d[1], b0 = d[2], a0 = d[3];
  const step = Math.max(1, Math.floor(Math.min(w, h) / 32));
  for (let y = 0; y < h; y += step) {
    for (let x = 0; x < w; x += step) {
      const i = (y * w + x) * 4;
      if (d[i] !== r0 || d[i + 1] !== g0 || d[i + 2] !== b0 || d[i + 3] !== a0) return false;
    }
  }
  return true;
}

// RGB lookup for the deterministic fill fast path.
const _NAMED_RGB = {
  red: [255, 0, 0], blue: [0, 0, 255], green: [0, 160, 0], yellow: [255, 255, 0],
  orange: [255, 128, 0], purple: [128, 0, 255], pink: [255, 105, 180], black: [0, 0, 0],
  white: [255, 255, 255], grey: [128, 128, 128], gray: [128, 128, 128], cyan: [0, 255, 255],
  magenta: [255, 0, 255], brown: [139, 69, 19], teal: [0, 128, 128],
};
function _namedRgb(name) {
  const k = String(name || '').toLowerCase();
  return _NAMED_RGB[k] || null;
}
// First sampled pixel of `layer` closest to `rgb`, on a coarse grid so a fill
// can anchor inside a colour region (e.g. the white area) without a full scan.
function _findColorPoint(layer, rgb, tol = 60) {
  try {
    const w = layer.canvas.width, h = layer.canvas.height;
    const data = layer.ctx.getImageData(0, 0, w, h).data;
    const step = Math.max(1, Math.round(Math.min(w, h) / 120));
    let best = null, bestD = Infinity;
    for (let y = (step >> 1); y < h; y += step) {
      for (let x = (step >> 1); x < w; x += step) {
        const i = (y * w + x) * 4;
        if (data[i + 3] < 32) continue;
        const d = Math.abs(data[i] - rgb[0]) + Math.abs(data[i + 1] - rgb[1]) + Math.abs(data[i + 2] - rgb[2]);
        if (d < bestD) { bestD = d; best = { x, y }; if (d <= tol) return best; }
      }
    }
    return bestD <= tol * 3 ? best : null;
  } catch (_) {
    return null;
  }
}

// Bounding box (document space) of the real image content — the union of all
// visible, non-uniform layers. Uniform (white/empty) padding is ignored so
// Generative Expand extends the photo, not the blank-canvas margins.
function _contentBounds() {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, found = false;
  for (const l of state.layers) {
    if (!l.visible || !l.canvas) continue;
    if (_layerIsUniform(l.canvas)) continue;
    const off = state.layerOffsets.get(l.id) || { x: 0, y: 0 };
    x0 = Math.min(x0, off.x);
    y0 = Math.min(y0, off.y);
    x1 = Math.max(x1, off.x + l.canvas.width);
    y1 = Math.max(y1, off.y + l.canvas.height);
    found = true;
  }
  if (!found) return null;
  x0 = Math.max(0, Math.floor(x0));
  y0 = Math.max(0, Math.floor(y0));
  x1 = Math.min(state.imgWidth, Math.ceil(x1));
  y1 = Math.min(state.imgHeight, Math.ceil(y1));
  if (x1 - x0 < 2 || y1 - y0 < 2) return null;
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
}

// Average colour of a thin band just INSIDE the content bbox, used to tint a
// generated expand border toward the original edge so the seam is less visible.
function _edgeBandAverage(canvas, b) {
  try {
    const ctx = canvas.getContext('2d');
    const t = 2;
    const x = Math.max(0, b.x);
    const y = Math.max(0, b.y);
    const w = Math.max(1, Math.min(canvas.width - x, b.w));
    const h = Math.max(1, Math.min(canvas.height - y, b.h));
    const rects = [
      [x, y, w, Math.min(t, h)],
      [x, y + h - Math.min(t, h), w, Math.min(t, h)],
      [x, y, Math.min(t, w), h],
      [x + w - Math.min(t, w), y, Math.min(t, w), h],
    ];
    let r = 0, g = 0, bl = 0, n = 0;
    for (const [rx, ry, rw, rh] of rects) {
      if (rw < 1 || rh < 1) continue;
      const d = ctx.getImageData(rx, ry, rw, rh).data;
      for (let i = 0; i < d.length; i += 4) { r += d[i]; g += d[i + 1]; bl += d[i + 2]; n++; }
    }
    if (!n) return null;
    return [Math.round(r / n), Math.round(g / n), Math.round(bl / n)];
  } catch (_) {
    return null;
  }
}

// Build the union of all "foreground" visible-layer alphas (binary).
// "Background" = the BOTTOMMOST visible layer (Harmonize's colour-match
// reference). Everything visible ABOVE it = foreground that goes into
// the body mask. Independent of the `isBase` flag, so reordering layers
// (or hiding the original photo after a bg-remove) doesn't break the
// semantics.
// Harmonize-pipeline mask builders live in editor/harmonize-masks.js.
// Thin wrappers translate module state into the pure helpers.
function _harmonizeLayerList() {
  return state.layers.map(l => ({
    visible: l.visible,
    id: l.id,
    canvas: l.canvas,
    offset: state.layerOffsets.get(l.id) || { x: 0, y: 0 },
  }));
}
function _buildLayerUnionAlpha() { return _layerUnionAlphaImpl(state.imgWidth, state.imgHeight, _harmonizeLayerList()); }
function _buildSeamMask(featherPx = 12) { return _seamMaskImpl(state.imgWidth, state.imgHeight, _harmonizeLayerList(), featherPx); }
function _buildLayerBodyMask(featherPx = 12) { return _layerBodyMaskImpl(state.imgWidth, state.imgHeight, _harmonizeLayerList(), featherPx); }

export {
  _namedRgb as namedRgb,
  _findColorPoint as findColorPoint,
  _contentBounds as contentBounds,
  _edgeBandAverage as edgeBandAverage,
  _buildLayerUnionAlpha as buildLayerUnionAlpha,
  _buildSeamMask as buildSeamMask,
  _buildLayerBodyMask as buildLayerBodyMask,
};
