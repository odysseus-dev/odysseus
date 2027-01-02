/**
 * Layers and masks of the open document: create a layer, resolve the active
 * layer, its parent and the active mask, get or create the mask tools write
 * to, merge the visible masks, and tell whether anything carries retained
 * effects. Reads and writes the shared `state` store and needs nothing from
 * the coordinator.
 */
import { state } from './state.js';
import { buildMergedMaskCanvas as _buildMergedMaskCanvasImpl } from './composite-helpers.js';

function createLayer(name, width, height) {
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const layer = {
    id: 'layer-' + (state.nextLayerId++),
    name,
    canvas,
    ctx: canvas.getContext('2d'),
    visible: true,
    opacity: 1,
    locked: false,
    locks: { pixels: false, transparency: false, position: false },
    clipped: false,
    blendMode: 'source-over',
    blendIf: null,
    kind: 'raster',
    text: null,
    shape: null,
    adjustment: null,
    effects: [],
    placed: null,
    // Mask sub-layers — same shape as adjLayers, parallel concept.
    // Each entry: {id, name, canvas, visible}. The "active" mask is the
    // one that paint / lasso / inpaint operations target; rendered as a
    // red overlay in composite().
    masks: [],
    activeMaskId: null,
    // Non-destructive adjustments. B/C/S/H are applied at composite()
    // via ctx.filter (fast, CSS). Levels + Color Balance need per-pixel
    // math and are baked into a cached canvas (layer._adjCache) that
    // gets re-rendered only when those values change.
    adjustments: {
      brightness: 1, // 0..2 (1 = neutral)
      contrast: 1,   // 0..2 (1 = neutral)
      saturation: 1, // 0..2 (0 = grayscale, 1 = neutral)
      hue: 0,        // degrees, -180..180
      // Levels — Photoshop-style three-stop adjust applied per channel.
      // input 0..255, gamma 0.1..9.9. Default is identity.
      levels: { inBlack: 0, inWhite: 255, gamma: 1.0, outBlack: 0, outWhite: 255 },
      // Color Balance — additive per-channel shifts weighted by tone.
      // Each value is -100..+100 mapping to roughly ±60 in 0..255 space.
      colorBalance: {
        shadows:    { r: 0, g: 0, b: 0 },
        midtones:   { r: 0, g: 0, b: 0 },
        highlights: { r: 0, g: 0, b: 0 },
      },
    },
  };
  state.layerOffsets.set(layer.id, { x: 0, y: 0 });
  return layer;
}

// ── Mask sub-layers ──
// Resolves to the parent layer that should own masks for the current
// edit. The "active" parent is whichever layer the user has selected,
// excluding mask-sublayer entries themselves.
function _activeParentLayer() {
  return state.layers.find(l => l.id === state.activeLayerId) || state.layers[state.layers.length - 1] || null;
}

// Find the active mask sub-layer (the one paint/lasso/inpaint ops
// target). Returns null if the parent has no masks OR if no mask is
// currently activated (i.e. the user explicitly selected the parent
// pixels as the paint target). Earlier code fell back to "last mask
// in the list" which meant clicking the parent row couldn't escape
// mask-paint mode — that surprised the user, so the fallback is
// gone.
function _getActiveMaskLayer() {
  const activeGroup = (state.layerGroups || []).find(group => group.id === state.activeGroupId);
  if (activeGroup?.activeMaskId) {
    const groupMask = (activeGroup.masks || []).find(mask => mask.id === activeGroup.activeMaskId);
    if (groupMask) return groupMask;
  }
  const parent = _activeParentLayer();
  if (!parent || !parent.masks || !parent.masks.length) return null;
  if (!parent.activeMaskId) return null;
  return parent.masks.find(m => m.id === parent.activeMaskId) || null;
}

function _getStrokeTargetMask() {
  const mask = _getActiveMaskLayer();
  return state.tool === 'inpaint' && mask?.mode !== 'selection' ? null : mask;
}

// Get-or-create a mask sub-layer on the active parent. Used by tools
// that need a mask to write into (Brush on mask, Inpaint stroke,
// lasso→mask, wand→mask).
function _ensureActiveMaskLayer() {
  const parent = _activeParentLayer();
  if (!parent) return null;
  if (!parent.masks) parent.masks = [];
  let mask = _getActiveMaskLayer();
  if (mask?.mode === 'layer') mask = null;
  if (!mask) {
    mask = parent.masks.find(m => m.mode !== 'layer') || null;
    if (mask) parent.activeMaskId = mask.id;
  }
  if (mask) return mask;
  const c = document.createElement('canvas');
  c.width = state.imgWidth;
  c.height = state.imgHeight;
  mask = {
    id: 'mask-' + (state.nextLayerId++),
    name: 'Mask ' + (parent.masks.length + 1),
    canvas: c,
    ctx: c.getContext('2d'),
    visible: true,
    mode: 'selection',
  };
  parent.masks.push(mask);
  parent.activeMaskId = mask.id;
  return mask;
}

// Union of every VISIBLE mask sub-layer across the whole document,
// returned as a fresh image-sized canvas with white = masked area.
// Used by inpaint Generate/Remove so the AI sees the combined region
// instead of just the active mask. Returns null when no masks exist
// (caller should fall back to the active mask plumbing in that case).
function _buildMergedMaskCanvas() {
  return _buildMergedMaskCanvasImpl(state.layers, state.imgWidth, state.imgHeight);
}

function activeLayer() {
  return state.layers.find(l => l.id === state.activeLayerId) || null;
}

function _hasRetainedEffects() {
  return state.layers.some(layer => (layer.effects && layer.effects.length) || layer._effectPreview)
    || (state.layerGroups || []).some(group => (group.effects && group.effects.length) || group._effectPreview);
}

export {
  createLayer,
  activeLayer,
  _activeParentLayer as activeParentLayer,
  _getActiveMaskLayer as getActiveMaskLayer,
  _getStrokeTargetMask as getStrokeTargetMask,
  _ensureActiveMaskLayer as ensureActiveMaskLayer,
  _buildMergedMaskCanvas as buildMergedMaskCanvas,
  _hasRetainedEffects as hasRetainedEffects,
};
