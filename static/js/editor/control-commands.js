/**
 * Programmatic control surface of the image editor: the command handlers behind
 * `window.geEditorControl`, the masked adjustment and AI canvas helpers they
 * use, and the snapshot of the active document.
 *
 * Reads and writes the shared `state` store directly. `ops` is the set of
 * coordinator operations the commands dispatch to. The factory installs
 * `window.geEditorControl` and `window.geEditorAI` before it returns. The
 * document id counter lives here at module level so it runs across sessions.
 */
import { defaultAdjParams as _defaultAdjParams } from './layer-helpers.js';
import { gaussianBlur as _gaussianBlur } from './filters/blur.js';
import { dehazeImageData as _dehazeImageData } from './filters/dehaze.js';
import { sharpen as _sharpen, unsharpMask as _unsharpMask } from './filters/effects.js';
import { state } from './state.js';
import { commitSelectionMask as _commitSelectionMask, getWandSource as _getWandSource } from './wand-selection.js';
import { serializeEditorDocument as _serializeEditorDocument } from './document-codec.js';
import { decodeLayeredPsd as _decodeLayeredPsd, parsePsd as _parsePsd } from './psd.js';
import {
  resizeCanvasDocument as _resizeCanvasDocument,
  cropDocument as _cropDocument,
  resizeImageDocument as _resizeImageDocument,
} from './document-geometry.js';
import { aspectFitCropRect as _aspectFitCropRect } from './aspect-fit.js';
import { decodeAIImage as _decodeAIImage } from './ai-operation.js';
import { rasterizeTextLayer as _rasterizeTextLayer, renderTextLayer as _renderTextLayer } from './text-layer.js';
import {
  textDataFromControls as _textDataFromControls,
  attachTextToPath as _attachTextToPath,
  detachTextFromPath as _detachTextFromPath,
} from './text-controls.js';
import { normalizeShapeData as _normalizeShapeData, renderShapeLayer as _renderShapeLayer } from './shape-layer.js';
import { rasterizePlacedLayer as _rasterizePlacedLayer } from './placed-layer.js';
import {
  distributeSelectedLayers as _distributeSelectedLayers,
  alignSelectedLayers as _alignSelectedLayers,
} from './layer-geometry.js';
import { hexToRgb as _hexToRgb, colorRangeMask as _colorRangeMask } from './tools/color-range.js';
import {
  ellipsePoints as _ellipsePoints,
  cubicBezierPoints as _cubicBezierPoints,
  quadraticBezierPoints as _quadraticBezierPoints,
  smoothPathPoints as _smoothPathPoints,
} from './path-geometry.js';
import { createMarqueeMask as _createMarqueeMask } from './selection-mask.js';
import {
  activeLayer,
  activeParentLayer as _activeParentLayer,
  createLayer,
  ensureActiveMaskLayer as _ensureActiveMaskLayer,
  getActiveMaskLayer as _getActiveMaskLayer,
} from './layer-model.js';
import { contentBounds as _contentBounds, edgeBandAverage as _edgeBandAverage } from './canvas-analysis.js';
import { parseCubeLut as _parseCubeLut, generateCubeLut as _generateCubeLut } from './fx/cube-lut.js';
import * as panelVisibility from './panel-visibility.js';
import { ACTION_COMMANDS } from './actions-panel.js';
import { runBatchOverDocuments } from './batch-runner.js';
import { createEditorControl as _createEditorControl } from './editor-control.js';
import { createNaturalLanguageEditor as _createNaturalLanguageEditor } from './nl-edit.js';
import {
  featherMaskCanvas as _featherMaskCanvas,
  alphaBounds as _maskAlphaBounds,
  bakeMaskIntoLayer as _bakeMaskIntoLayer,
} from './mask-ops.js';
import {
  analyzeAutoTone as _analyzeAutoTone,
  applyAutoTone as _applyAutoTone,
  skinMaskFromData as _skinMaskFromData,
  featureExclusionMask as _featureExclusionMask,
  dilateAlpha as _dilateAlpha,
  subtractMask as _subtractMask,
  frequencySeparationSmooth as _frequencySeparationSmooth,
  blemishRemoval as _blemishRemoval,
  teethWhitening as _teethWhitening,
  guidedClarity as _guidedClarity,
} from './retouch.js';
import { waitForImagePreferences } from '../settings/imagePreferences.js';
import { createImageGenerationAction } from './image-generation.js';
import { imageResultGeometry } from './image-result-geometry.js';
import { mergeLayersByIds as _mergeLayersByIds } from './wire-merge-buttons.js';

let _activeDocumentSeq = 0;

export function installControlCommands({ ops, _handleImportedImage, _addEmptyLayer }) {
  const {
    flatten,
    _getSelectedQuickEditModel,
    _startAiProgress,
    _setAiEditAbort,
    _generationErrorMessage,
    _getAiEditAbort,
    _stopAiProgress,
    _saveState,
    composite,
    _renderLayerPanel,
    _getQuickEditActiveJob,
    _setAiCommandStatus,
    _renderLayerOutput,
    _syncToolClearIndicators,
    _openDocuments,
    _addAdjustmentLayer,
    _layerPanelRenderer,
    _flipActiveLayer,
    _rotateActiveLayer,
    _rotateAllLayers,
    _rotateAllLayersArbitrary,
    _flipAllLayers,
    _applyPerspectiveCrop,
    _bucketTool,
    _wandDeleteSelection,
    _copyPixelsToClipboard,
    _doFillSelection,
    uiModule,
    _rerenderTextLayer,
    _schedulePersist,
    _fitZoom,
    _exportLayeredPsd,
    _applyLayerStyleNonInteractive,
    _samWithRetry,
    _selectAllSelection,
    _deselectSelection,
    _invertSelection,
    _selectionMaskAsDocument,
    _applyOfflineSubjectSelection,
    _startTransform,
    _confirmTransform,
    _cancelTransform,
    _ensurePathLayer,
    _drawPathDraft,
    _commitPathDraft,
    undo,
    redo,
    _refreshHistoryPanelIfOpen,
    _takeHistorySnapshot,
    _listHistorySnapshots,
    _restoreHistorySnapshot,
    _deleteHistorySnapshot,
    _applyPatchOffset,
    _applyContentAwareMove,
    _restoreDraft,
    openEditor,
    exportPNG,
    exportToGallery,
  } = ops;

  // Programmatic control surface (Goal 4). A single dispatcher every UI
  // action and every agent/MCP command can go through. Handlers wrap the
  // in-scope editor operations and return JSON-friendly results.
  // Masked pixel helpers: apply a filter/adjustment only within the
  // document-space selection (state.wandMask), so "blur the background"
  // and "dramatic sky" edit regionally instead of the whole layer.
  const _maskCanvasForLayer = (layer, invert, featherPx = 0) => {
    const w = layer.canvas.width, h = layer.canvas.height;
    const mask = document.createElement('canvas');
    mask.width = w; mask.height = h;
    const mctx = mask.getContext('2d');
    const docMask = state.wandMask;
    if (docMask) {
      const off = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
      if (featherPx > 0) mctx.filter = `blur(${featherPx}px)`;
      mctx.drawImage(docMask, -off.x, -off.y);
      mctx.filter = 'none';
    } else {
      mctx.fillStyle = '#ffffff';
      mctx.fillRect(0, 0, w, h);
    }
    if (invert) {
      const id = mctx.getImageData(0, 0, w, h);
      const d = id.data;
      for (let i = 3; i < d.length; i += 4) d[i] = 255 - d[i];
      mctx.putImageData(id, 0, 0);
    }
    return mask;
  };
  const _snapshotLayer = (layer) => {
    const snap = document.createElement('canvas');
    snap.width = layer.canvas.width; snap.height = layer.canvas.height;
    snap.getContext('2d').drawImage(layer.canvas, 0, 0);
    return snap;
  };
  const _commitMaskedEffect = (layer, snap, effectCanvas, invert, featherPx = 0) => {
    const w = layer.canvas.width, h = layer.canvas.height;
    if (featherPx <= 0 && state.wandMask) featherPx = 2;
    const mask = _maskCanvasForLayer(layer, invert, featherPx);
    const ectx = effectCanvas.getContext('2d');
    ectx.globalCompositeOperation = 'destination-in';
    ectx.drawImage(mask, 0, 0);
    ectx.globalCompositeOperation = 'source-over';
    layer.ctx.clearRect(0, 0, w, h);
    layer.ctx.drawImage(snap, 0, 0);
    layer.ctx.drawImage(effectCanvas, 0, 0);
  };
  // Halo-free background blur via normalized masked blur (edge extension).
  // Mask the subject OUT (alpha 0) so it contributes nothing, then blur the
  // background-only image. Because canvas pixels are premultiplied, the
  // browser's blur already performs the normalized convolution
  // blur(I*W)/blur(W): every output colour is the weighted average of the
  // neighbouring BACKGROUND pixels, which propagates real background colours
  // inward across the subject edge (no flat fill colour, so no bright halo).
  // The sharp subject is redrawn on top by _commitMaskedEffect.
  const _backgroundBlurPlate = (layer, snap, radius) => {
    const w = layer.canvas.width, h = layer.canvas.height;
    const bgW = _maskCanvasForLayer(layer, true, 0);
    const iw = document.createElement('canvas');
    iw.width = w; iw.height = h;
    const ictx = iw.getContext('2d');
    ictx.drawImage(snap, 0, 0);
    ictx.globalCompositeOperation = 'destination-in';
    ictx.drawImage(bgW, 0, 0);
    const plate = document.createElement('canvas');
    plate.width = w; plate.height = h;
    const pctx = plate.getContext('2d');
    _gaussianBlur(iw, { radius }, pctx);
    // Opaque plate; the subject region is masked out by _commitMaskedEffect.
    const img = pctx.getImageData(0, 0, w, h);
    const d = img.data;
    for (let i = 3; i < d.length; i += 4) d[i] = 255;
    pctx.putImageData(img, 0, 0);
    return plate;
  };
  const _applyMaskedAdjust = (layer, opts = {}) => {
    const w = layer.canvas.width, h = layer.canvas.height;
    const snap = _snapshotLayer(layer);
    const out = document.createElement('canvas');
    out.width = w; out.height = h;
    const octx = out.getContext('2d');
    octx.drawImage(snap, 0, 0);
    const img = octx.getImageData(0, 0, w, h);
    const d = img.data;
    const brightness = Number(opts.brightness) || 0;
    const contrast = Number(opts.contrast) || 0;
    let saturation = opts.saturation == null ? 1 : Number(opts.saturation);
    if (!Number.isFinite(saturation)) saturation = 1;
    // Photoshop-style "hue-saturation" adjustments pass saturation as a DELTA
    // percentage (0 = leave saturation alone, -100 = grey, +100 = double). The
    // legacy masked-adjust callers instead pass a FACTOR (>1 treated as a
    // percentage). Disambiguate with the mode so a hue-only recolour (hue delta
    // + saturation:0) keeps its colour instead of flattening to grey.
    if (opts.mode === 'hue-saturation') saturation = 1 + saturation / 100;
    else if (saturation > 3) saturation = 1 + saturation / 100;
    saturation = Math.max(0, Math.min(3, saturation));
    const warmth = Number(opts.warmth) || 0;
    const hue = Number(opts.hue) || 0;
    // Source-hue-limited rotation: only rotate pixels whose hue is near the
    // object's source hue (with a soft falloff and a saturation gate), so a
    // recolour keeps windows, tyres and chrome their own colour.
    let maskAlpha = null;
    if (hue) {
      try {
        const mc = _maskCanvasForLayer(layer, state.wandMask ? !!opts.invert : false, 2);
        if (mc && mc.width === w && mc.height === h) {
          maskAlpha = mc.getContext('2d').getImageData(0, 0, w, h).data;
        }
      } catch (_) { maskAlpha = null; }
    }
    let hueCenter = null; // 0..1
    if (hue) {
      if (opts.sourceHue != null && Number.isFinite(Number(opts.sourceHue))) {
        hueCenter = (((Number(opts.sourceHue) % 360) + 360) % 360) / 360;
      } else if (maskAlpha) {
        const bins = new Array(36).fill(0);
        for (let i = 0; i < d.length; i += 4) {
          if (maskAlpha[i + 3] < 128) continue;
          const rr0 = d[i] / 255, gg0 = d[i + 1] / 255, bb0 = d[i + 2] / 255;
          const max0 = Math.max(rr0, gg0, bb0), min0 = Math.min(rr0, gg0, bb0);
          if (max0 === min0) continue;
          const dd0 = max0 - min0;
          const l0 = (max0 + min0) / 2;
          const s0 = l0 > 0.5 ? dd0 / (2 - max0 - min0) : dd0 / (max0 + min0);
          if (s0 < 0.18) continue;
          let hh0;
          if (max0 === rr0) hh0 = (gg0 - bb0) / dd0 + (gg0 < bb0 ? 6 : 0);
          else if (max0 === gg0) hh0 = (bb0 - rr0) / dd0 + 2;
          else hh0 = (rr0 - gg0) / dd0 + 4;
          bins[Math.min(35, Math.floor((hh0 / 6) * 36))] += 1;
        }
        let best = -1, bestN = 0;
        for (let k = 0; k < 36; k++) if (bins[k] > bestN) { bestN = bins[k]; best = k; }
        if (best >= 0) hueCenter = (best + 0.5) / 36;
      }
    }
    const cFactor = (259 * (contrast + 255)) / (255 * (259 - contrast));
    const hue2rgb = (p2, q2, t2) => {
      if (t2 < 0) t2 += 1; if (t2 > 1) t2 -= 1;
      if (t2 < 1 / 6) return p2 + (q2 - p2) * 6 * t2;
      if (t2 < 1 / 2) return q2;
      if (t2 < 2 / 3) return p2 + (q2 - p2) * (2 / 3 - t2) * 6;
      return p2;
    };
    for (let i = 0; i < d.length; i += 4) {
      let r = d[i], g = d[i + 1], b = d[i + 2];
      if (brightness) { r += brightness; g += brightness; b += brightness; }
      if (contrast) { r = cFactor * (r - 128) + 128; g = cFactor * (g - 128) + 128; b = cFactor * (b - 128) + 128; }
      if (warmth) { r += warmth; b -= warmth; }
      if (saturation !== 1) {
        const gray = 0.299 * r + 0.587 * g + 0.114 * b;
        r = gray + (r - gray) * saturation;
        g = gray + (g - gray) * saturation;
        b = gray + (b - gray) * saturation;
      }
      if (hue) {
        // Rotate hue in HSL, preserving lightness and saturation — this is
        // what turns a shaded red object blue without flattening it to a fill.
        const rr = Math.max(0, Math.min(255, r)) / 255;
        const gg = Math.max(0, Math.min(255, g)) / 255;
        const bb = Math.max(0, Math.min(255, b)) / 255;
        const max = Math.max(rr, gg, bb), min = Math.min(rr, gg, bb);
        const l = (max + min) / 2;
        let hh = 0;
        let s = 0;
        if (max !== min) {
          const dd = max - min;
          s = l > 0.5 ? dd / (2 - max - min) : dd / (max + min);
          if (max === rr) hh = (gg - bb) / dd + (gg < bb ? 6 : 0);
          else if (max === gg) hh = (bb - rr) / dd + 2;
          else hh = (rr - gg) / dd + 4;
          hh /= 6;
        }
        // Weight the rotation by closeness to the source hue and by
        // saturation, so low-sat pixels (chrome/tyres) and off-hue pixels
        // (light-blue windows) are left alone.
        let rotWeight = 1;
        if (hueCenter != null) {
          const satW = Math.max(0, Math.min(1, (s - 0.12) / 0.18));
          let dh = Math.abs(hh - hueCenter);
          if (dh > 0.5) dh = 1 - dh;
          const inner = 0.06, outer = 0.17;
          const hueW = dh <= inner ? 1
            : (dh >= outer ? 0 : 0.5 + 0.5 * Math.cos(Math.PI * (dh - inner) / (outer - inner)));
          rotWeight = satW * hueW;
        }
        hh = (hh + (hue * rotWeight) / 360) % 1;
        if (hh < 0) hh += 1;
        let ro, go, bo;
        if (s === 0) { ro = go = bo = l; }
        else {
          const q2 = l < 0.5 ? l * (1 + s) : l + s - l * s;
          const p2 = 2 * l - q2;
          ro = hue2rgb(p2, q2, hh + 1 / 3);
          go = hue2rgb(p2, q2, hh);
          bo = hue2rgb(p2, q2, hh - 1 / 3);
        }
        r = ro * 255; g = go * 255; b = bo * 255;
      }
      d[i] = r; d[i + 1] = g; d[i + 2] = b;
    }
    octx.putImageData(img, 0, 0);
    _commitMaskedEffect(layer, snap, out, state.wandMask ? !!opts.invert : false);
  };
  const _ADJUSTMENT_TYPE_ALIASES = {
    blackandwhite: 'black-white', black_white: 'black-white', grayscale: 'black-white', greyscale: 'black-white', monochrome: 'black-white',
    brightnesscontrast: 'brightness-contrast', brightness_contrast: 'brightness-contrast',
    huesaturation: 'hue-saturation', hue_saturation: 'hue-saturation',
    colorbalance: 'color-balance', color_balance: 'color-balance',
    photofilter: 'photo-filter', photo_filter: 'photo-filter',
    whitebalance: 'white-balance', white_balance: 'white-balance',
    shadowshighlights: 'shadows-highlights', shadows_highlights: 'shadows-highlights',
    selectivecolor: 'selective-color', selective_color: 'selective-color',
    gradientmap: 'gradient-map', gradient_map: 'gradient-map',
    channelmixer: 'channel-mixer', channel_mixer: 'channel-mixer',
    colorlookup: 'color-lookup', color_lookup: 'color-lookup',
  };
  // Synonyms the model often emits for a single adjustment (with a generic
  // {value} amount): map each to its adjustment type + the target param key.
  const _ADJ_SHORTHAND = {
    exposure: { type: 'exposure', key: 'exposure' },
    brightness: { type: 'brightness-contrast', key: 'brightness' },
    contrast: { type: 'brightness-contrast', key: 'contrast' },
    saturation: { type: 'hue-saturation', key: 'saturation' },
    hue: { type: 'hue-saturation', key: 'hue' },
    shadows: { type: 'shadows-highlights', key: 'shadows' },
    highlights: { type: 'shadows-highlights', key: 'highlights' },
    temperature: { type: 'white-balance', key: 'temperature' },
    warmth: { type: 'white-balance', key: 'temperature' },
    warm: { type: 'white-balance', key: 'temperature' },
    tint: { type: 'white-balance', key: 'tint' },
    vibrance: { type: 'vibrance', key: 'vibrance' },
    levels: { type: 'levels', key: 'level' },
  };
  // Preferred keys used to pick an adjustment type when the model sends a flat
  // bag of numeric fields with no type (e.g. {temperature:12, vibrance:18, contrast:14}).
  const _ADJ_BAG_PRIORITY = [
    'brightness', 'contrast', 'vibrance', 'saturation', 'hue',
    'exposure', 'temperature', 'warmth', 'warm', 'tint', 'shadows', 'highlights',
  ];
  // Accept the model's camelCase / snake_case adjustment names (the live route's
  // catalog advertises camelCase) and map them to the editor's hyphenated types.
  const _normalizeAdjustmentType = (type) => {
    if (!type) return type;
    const key = String(type).toLowerCase().replace(/[^a-z]/g, '');
    return _ADJUSTMENT_TYPE_ALIASES[key] || type;
  };
  const _normalizeAdjustmentParams = (type, params = {}) => {
    const out = { ...(params || {}) };
    // brightness-contrast adjustment layers use CSS multipliers (1 = neutral),
    // but the planner contract is -100..100 percentages (0 = neutral).
    if (type === 'brightness-contrast') {
      if (typeof out.brightness === 'number') out.brightness = 1 + out.brightness / 100;
      if (typeof out.contrast === 'number') out.contrast = 1 + out.contrast / 100;
    }
    return out;
  };
  // Accept both the canonical {type, params} and the shorthand the model often
  // emits ({adjustment|type, value} / flat numeric fields) so a semantic request
  // is not silently lost to a schema mismatch. Canonical form is unchanged.
  const _normalizeAdjustmentArgs = (p = {}) => {
    const rawType = p.type || p.adjustment || p.adjustmentType || p.adjust_type || p.name || null;
    const key = rawType ? String(rawType).toLowerCase().replace(/[^a-z]/g, '') : '';
    const sh = _ADJ_SHORTHAND[key] || null;
    let adjType = sh ? sh.type : _normalizeAdjustmentType(rawType);
    let params;
    if (p.params && typeof p.params === 'object') {
      params = { ...p.params };
    } else {
      const nested = (p.adjustments && typeof p.adjustments === 'object') ? p.adjustments
        : ((p.adjust && typeof p.adjust === 'object') ? p.adjust : null);
      params = nested ? { ...nested } : {};
      for (const k of ['brightness', 'contrast', 'exposure', 'shadows', 'highlights', 'saturation', 'vibrance', 'hue', 'temperature', 'warmth', 'warm', 'tint', 'clarity', 'strength', 'amount', 'level', 'radius', 'balance']) {
        if (p[k] != null && p[k] !== '' && Number.isFinite(Number(p[k]))) params[k] = Number(p[k]);
      }
      if (p.value != null && Number.isFinite(Number(p.value))) {
        const def = _defaultAdjParams(adjType) || {};
        const primary = (sh && sh.key) || Object.keys(def).find((k) => typeof def[k] === 'number') || 'value';
        params[primary] = Number(p.value);
      }
    }
    // Flat numeric bag with no type key: derive the best-matching adjustment type
    // from the present fields so the intent is not silently lost.
    if (!adjType) {
      const found = _ADJ_BAG_PRIORITY.find((k) => params[k] != null && Number.isFinite(Number(params[k])));
      if (found) adjType = _ADJ_SHORTHAND[found].type;
    }
    // Last resort: a flat bag whose keys match no priority synonym — pick the
    // adjustment type whose default params overlap the bag the most, so the edit
    // still lands instead of being dropped with 'type required'.
    if (!adjType && Object.keys(params).length) {
      let best = null, bestScore = 0;
      for (const t of ['brightness-contrast', 'exposure', 'white-balance', 'hue-saturation', 'vibrance', 'black-white', 'shadows-highlights', 'photo-filter', 'levels', 'curves', 'color-balance', 'selective-color', 'gradient-map', 'posterize', 'threshold', 'channel-mixer', 'color-lookup']) {
        const def = _defaultAdjParams(t) || {};
        let score = 0;
        for (const k of Object.keys(params)) if (def[k] != null) score++;
        if (score > bestScore) { bestScore = score; best = t; }
      }
      if (best) adjType = best;
    }
    if (adjType) {
      const def = _defaultAdjParams(adjType) || null;
      if (def) {
        if (adjType === 'white-balance') {
          if (params.temperature == null && params.warmth != null) params.temperature = params.warmth;
          if (params.temperature == null && params.warm != null) params.temperature = params.warm;
        }
        const allowed = new Set(Object.keys(def));
        const filtered = {};
        for (const k of Object.keys(params)) if (allowed.has(k)) filtered[k] = params[k];
        if (Object.keys(filtered).length) params = filtered;
      }
    }
    return { adjType, params };
  };
  const _aiSignal = (typeof AbortController !== 'undefined') ? new AbortController().signal : undefined;
  // The image the edit model sees: the flattened document by default, or just
  // the selected layer (drawn at its offset on a document-size canvas) when
  // the Quick Edit scope control is set to "This layer".
  const _aiEditSourceCanvas = () => {
    let scope = 'all';
    try { scope = localStorage.getItem('ge-ai-command-edit-scope') || 'all'; } catch (_) {}
    if (scope !== 'layer') return flatten();
    const layer = activeLayer() || _activeParentLayer();
    if (!layer || !layer.canvas) return flatten();
    const out = document.createElement('canvas');
    out.width = state.imgWidth;
    out.height = state.imgHeight;
    const off = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    out.getContext('2d').drawImage(layer.canvas, off.x, off.y);
    return out;
  };
  const _aiEditCanvas = async (endpoint, payload = {}, { keepNaturalSize = true } = {}) => {
    await waitForImagePreferences();
    if (endpoint === '/api/image/inpaint') payload = { ...payload, _use_image_settings: true };
    const flat = _aiEditSourceCanvas();
    const image = flat.toDataURL('image/png').split(',')[1];
    const requestId = 'qe-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 8);
    const qeModel = _getSelectedQuickEditModel();
    const endpointId = payload._endpoint || qeModel.endpoint || '';
    if (endpointId) {
      _startAiProgress(requestId, endpointId);
    } else {
      _startAiProgress(requestId);
    }
    const body = JSON.stringify({ image, width: flat.width, height: flat.height, request_id: requestId, ...payload });
    // The image servers occasionally reject a request transiently (503 while a
    // model swaps, 502/504 gateways, dropped connections). Retry those a couple
    // of times with backoff so a hiccup doesn't silently leave the canvas
    // unchanged; surface a clear error only if they keep failing.
    const _retryable = new Set([429, 500, 502, 503, 504]);
    const maxAttempts = 3;
    // Never leave the card spinning: give up after 3 minutes and report "offline".
    const _ctl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    const _timer = _ctl ? setTimeout(() => { try { _ctl.abort(); } catch (_) {} }, 180000) : null;
    _setAiEditAbort(_ctl);
    try {
      let res = null;
      let lastErr = 'Image edit failed';
      let lastStatus = 0;
      let netFail = false;
      let aborted = false;
      for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        if (aborted) break;
        try {
          res = await fetch(endpoint, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body, signal: _ctl ? _ctl.signal : undefined });
        } catch (e) {
          res = null;
          if (e && e.name === 'AbortError') { aborted = true; lastErr = 'timed out'; }
          else { lastErr = (e && e.message) || 'network error'; }
          netFail = true;
          lastStatus = 0;
          if (aborted) break;
        }
        if (res && res.ok) break;
        if (res) {
          netFail = false;
          lastStatus = res.status;
          let detail = res.statusText || '';
          try { const e = await res.json(); detail = e.detail || e.error || detail; } catch (_) {}
          lastErr = detail || ('HTTP ' + res.status);
          if (!_retryable.has(res.status)) break;
        }
        if (attempt < maxAttempts) await new Promise((r) => setTimeout(r, 700 * attempt));
      }
      if (!res || !res.ok) {
        throw new Error(_generationErrorMessage({ status: lastStatus, detail: lastErr, network: netFail, timedOut: /timed out/i.test(lastErr) }));
      }
      const data = await res.json();
      if (data.error) {
        const error = new Error(data.error);
        error.code = data.error_code;
        throw error;
      }
      if (!data.image) throw new Error('No image returned');
      const img = await _decodeAIImage(data.image, _ctl ? _ctl.signal : _aiSignal);
      const c = document.createElement('canvas');
      if (keepNaturalSize) {
        // Outpaint/extend returns a LARGER frame; keep its real dimensions so the
        // caller can grow the document instead of squashing the result.
        c.width = img.width;
        c.height = img.height;
      } else {
        c.width = state.imgWidth;
        c.height = state.imgHeight;
      }
      c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
      return { canvas: c, dataUrl: c.toDataURL('image/png'), fullFrame: data.full_frame === true };
    } finally {
      if (_timer) clearTimeout(_timer);
      if (_getAiEditAbort() === _ctl) _setAiEditAbort(null);
      _stopAiProgress();
    }
  };
  const _placeResultLayer = (canvas, name, maskCanvas) => {
    _saveState(`AI: ${name}`);
    const geometry = imageResultGeometry(canvas.width, canvas.height, state.imgWidth, state.imgHeight);
    const layer = createLayer(name, geometry.width, geometry.height);
    const offset = { x: geometry.offsetX, y: geometry.offsetY };
    state.layerOffsets.set(layer.id, offset);
    layer.ctx.imageSmoothingEnabled = true;
    layer.ctx.imageSmoothingQuality = 'high';
    layer.ctx.drawImage(canvas, geometry.drawX, geometry.drawY, geometry.drawWidth, geometry.drawHeight);
    if (maskCanvas) {
      layer.ctx.save();
      layer.ctx.globalCompositeOperation = 'destination-in';
      layer.ctx.drawImage(maskCanvas, -offset.x, -offset.y);
      layer.ctx.restore();
    }
    state.layers.push(layer);
    state.activeLayerId = layer.id;
    state.selectedLayerIds = [layer.id];
    composite();
    _renderLayerPanel();
    return layer.id;
  };
  const _generateImage = createImageGenerationAction({
    formatError: _generationErrorMessage,
    getDocument: () => ({
      key: state.editorOpen ? `${state.editorSessionToken}:${state.documentId}` : null,
      width: state.imgWidth, height: state.imgHeight, mask: state.wandMask,
    }),
    getSignal: () => _getQuickEditActiveJob()?.controller?.signal,
    onProgress: seconds => _setAiCommandStatus(`Generating an image… ${seconds}s`, 'running'),
    placeResult: _placeResultLayer,
  });
  const _aiInpaintSelection = async (prompt) => {
    if (!state.wandMask) throw new Error('make a selection first');
    const layer = activeLayer() || _activeParentLayer();
    if (!layer) throw new Error('no layer');
    const mask = state.wandMask.toDataURL('image/png').split(',')[1];
    const selection = state.wandMask;
    const { canvas, fullFrame } = await _aiEditCanvas('/api/image/inpaint', { mask, prompt: prompt || '', steps: 4 });
    return _placeResultLayer(canvas, 'Generative fill', fullFrame ? null : selection);
  };
  // Replace the background/scene while keeping the subject: the server derives
  // the subject mask, repaints the inverse (new background), harmonises colour
  // and adds a contact shadow, then pastes the subject back. Full-frame result.
  const _aiReplaceBackground = async (prompt) => {
    const { canvas } = await _aiEditCanvas('/api/image/replace-background', {
      prompt: prompt || '',
      steps: 4,
      harmonise: true,
      shadow: true,
    });
    return _placeResultLayer(canvas, 'Background replaced');
  };
  // Extend / outpaint the canvas to a ratio (16:9, 9:16) or size via the
  // dedicated server pipeline (pad + strip-by-strip inpaint with tone match,
  // original pixels preserved). Server endpoint: /api/image/outpaint.
  const _aiOutpaint = async (prompt, opts = {}) => {
    const payload = { prompt: prompt || '', steps: Math.max(1, Math.round(Number(opts.steps) || 4)) };
    if (opts.ratio) payload.ratio = opts.ratio;
    if (opts.size) payload.size = opts.size;
    if (opts.context != null) payload.context = opts.context;
    const { canvas } = await _aiEditCanvas('/api/image/outpaint', payload, { keepNaturalSize: true });
    const tw = canvas.width;
    const th = canvas.height;
    if (tw === state.imgWidth && th === state.imgHeight) {
      return _placeResultLayer(canvas, 'Canvas extended');
    }
    // The server returns the whole extended frame; grow the document to match
    // and lay the result down full-size (one undo step with the resize).
    _saveState('Canvas extended');
    _resizeCanvasDocument(state, tw, th, { anchorX: 0, anchorY: 0 });
    const layer = createLayer('Canvas extended', tw, th);
    layer.ctx.imageSmoothingEnabled = true;
    layer.ctx.imageSmoothingQuality = 'high';
    layer.ctx.drawImage(canvas, 0, 0);
    state.layers.push(layer);
    state.activeLayerId = layer.id;
    state.selectedLayerIds = [layer.id];
    composite();
    _renderLayerPanel();
    return { width: tw, height: th, layerId: layer.id };
  };
  // AI-fill the EMPTY (transparent) parts of the canvas: build a selection from
  // the transparent pixels, then run the generative inpaint inside it so the
  // model continues the surrounding content into the gaps.
  const _aiFillEmpty = async (prompt) => {
    const doc = flatten();
    const w = doc.width, h = doc.height;
    const data = doc.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, w, h).data;
    const out = document.createElement('canvas'); out.width = w; out.height = h;
    const octx = out.getContext('2d'); const id = octx.createImageData(w, h);
    let empty = 0;
    for (let i = 0; i < data.length; i += 4) {
      const on = data[i + 3] < 16 ? 255 : 0;
      if (on) empty++;
      id.data[i] = 255; id.data[i + 1] = 255; id.data[i + 2] = 255; id.data[i + 3] = on;
    }
    if (empty < Math.max(64, 0.003 * w * h)) throw new Error('the canvas has no empty areas to fill');
    let mask = out;
    try { mask = _growMaskCanvas(out, 6, true); } catch (_) {}
    state.wandMask = mask;
    const filled = await _aiInpaintSelection(prompt || 'continue the surrounding scene and lighting naturally into the empty area');
    return { empty, layerId: filled && filled.id };
  };
  // Grow (expand) or shrink (contract) a document-space selection mask by a
  // pixel radius using a separable max filter. grow=true expands, false shrinks.
  const _growMaskCanvas = (canvas, radius, grow) => {
    const w = canvas.width, h = canvas.height;
    const src = canvas.getContext('2d').getImageData(0, 0, w, h);
    const on = new Uint8ClampedArray(w * h);
    for (let i = 0, p = 0; i < src.data.length; i += 4, p++) on[p] = src.data[i + 3] >= 128 ? 1 : 0;
    const r = Math.max(0, Math.min(64, Math.round(radius) || 0));
    // Separable box dilation (grow) / erosion (contract). Off-canvas neighbours
    // count as unselected so a selection touching the canvas edge also shrinks
    // inward when contracted.
    const horiz = new Uint8ClampedArray(w * h);
    for (let y = 0; y < h; y++) { for (let x = 0; x < w; x++) { let v = grow ? 0 : 1; for (let xx = x - r; xx <= x + r; xx++) { const nn = (xx >= 0 && xx < w) ? on[y * w + xx] : 0; if (grow ? nn : !nn) { v = grow ? 1 : 0; break; } } horiz[y * w + x] = v; } }
    const grown = new Uint8ClampedArray(w * h);
    for (let y = 0; y < h; y++) { for (let x = 0; x < w; x++) { let v = grow ? 0 : 1; for (let yy = y - r; yy <= y + r; yy++) { const nn = (yy >= 0 && yy < h) ? horiz[yy * w + x] : 0; if (grow ? nn : !nn) { v = grow ? 1 : 0; break; } } grown[y * w + x] = v; } }
    const out = document.createElement('canvas'); out.width = w; out.height = h;
    const octx = out.getContext('2d'); const id = octx.createImageData(w, h);
    for (let p = 0; p < grown.length; p++) { const a = grown[p]; id.data[p * 4] = 255; id.data[p * 4 + 1] = 255; id.data[p * 4 + 2] = 255; id.data[p * 4 + 3] = a * 255; }
    octx.putImageData(id, 0, 0);
    return out;
  };
  // Build a soft alpha mask that is opaque only where `after` differs from
  // `before`. Used for INSTRUCTION-mode edits (whole-image) so untouched areas
  // stay pixel-identical to the original. Returns {mask, changedFraction}.
  const _differenceMaskCanvas = (before, after, { threshold = 14, grow = 3, feather = 4, edgeExcludePx = 0 } = {}) => {
    const w = before.width, h = before.height;
    const bd = before.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, w, h).data;
    const ad = after.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, w, h).data;
    const bin = document.createElement('canvas'); bin.width = w; bin.height = h;
    const bctx = bin.getContext('2d'); const out = bctx.createImageData(w, h);
    let changed = 0;
    const thr = Math.max(0, Number(threshold) || 0);
    for (let i = 0; i < bd.length; i += 4) {
      const d = Math.max(Math.abs(bd[i] - ad[i]), Math.abs(bd[i + 1] - ad[i + 1]), Math.abs(bd[i + 2] - ad[i + 2]));
      const on = d > thr ? 255 : 0;
      if (on) changed++;
      out.data[i] = 255; out.data[i + 1] = 255; out.data[i + 2] = 255; out.data[i + 3] = on;
    }
    bctx.putImageData(out, 0, 0);
    let mask = bin;
    const g = Math.max(0, Number(grow) || 0);
    const f = Math.max(0, Number(feather) || 0);
    if (g > 0) mask = _growMaskCanvas(mask, g, true);
    if (f > 0) mask = _featherMaskCanvas((cw, ch) => { const c = document.createElement('canvas'); c.width = cw; c.height = ch; return c; }, mask, f);
    // Drop a thin band along the canvas edge. The provider's resampling often
    // shifts the outermost pixels, so a 2-3px border otherwise reads as a
    // spurious "change" and leaves a visible frame around the placed result.
    const edge = Math.max(0, Math.round(Number(edgeExcludePx) || 0));
    if (edge > 0) {
      const ectx = mask.getContext('2d');
      ectx.save();
      ectx.globalCompositeOperation = 'destination-out';
      ectx.fillStyle = '#000';
      ectx.fillRect(0, 0, w, edge);
      ectx.fillRect(0, h - edge, w, edge);
      ectx.fillRect(0, 0, edge, h);
      ectx.fillRect(w - edge, 0, edge, h);
      ectx.restore();
    }
    return { mask, changedFraction: changed / (w * h) };
  };
  // Clear a thin band along all four canvas edges from a mask (destination-out).
  const _clearMaskEdgeBand = (mask, edgePx) => {
    const e = Math.max(0, Math.round(Number(edgePx) || 0));
    if (!(e > 0)) return;
    const w = mask.width, h = mask.height;
    const ectx = mask.getContext('2d');
    ectx.save();
    ectx.globalCompositeOperation = 'destination-out';
    ectx.fillStyle = '#000';
    ectx.fillRect(0, 0, w, e);
    ectx.fillRect(0, h - e, w, e);
    ectx.fillRect(0, 0, e, h);
    ectx.fillRect(w - e, 0, e, h);
    ectx.restore();
  };
  // Extend a layer's interior pixels out to the canvas edges (nearest-pixel
  // stretch) so the outermost band is generated content, never the original.
  const _edgeFillFromInterior = (ctx, w, h, bandPx) => {
    const b = Math.max(1, Math.round(Number(bandPx) || 1));
    if (w <= b + 1 || h <= b + 1) return;
    const snap = document.createElement('canvas');
    snap.width = w; snap.height = h;
    snap.getContext('2d').drawImage(ctx.canvas, 0, 0);
    ctx.save();
    ctx.globalCompositeOperation = 'source-over';
    ctx.globalAlpha = 1;
    ctx.drawImage(snap, b, 0, 1, h, 0, 0, b, h);
    ctx.drawImage(snap, w - b - 1, 0, 1, h, w - b, 0, b, h);
    ctx.drawImage(snap, 0, b, w, 1, 0, 0, w, b);
    ctx.drawImage(snap, 0, h - b - 1, w, 1, 0, h - b, w, b);
    ctx.restore();
  };
  const _retouchTargetLayer = () => {
    const cur = activeLayer();
    if (cur && cur.canvas && cur.kind !== 'adjustment') return cur;
    return state.layers.slice().reverse().find((l) => l && l.canvas && l.kind !== 'adjustment') || null;
  };
  const _selectionMaskDataForLayer = (layer) => {
    if (!state.wandMask) return null;
    const mc = _maskCanvasForLayer(layer, false, 0);
    if (!mc) return null;
    return mc.getContext('2d').getImageData(0, 0, mc.width, mc.height).data;
  };
  const _writeLayerData = (layer, data) => {
    layer.ctx.putImageData(new ImageData(data, layer.canvas.width, layer.canvas.height), 0, 0);
  };
  const _controlFindLayer = (params = {}) => {
    if (!params) return activeLayer();
    if (params.id) return state.layers.find((l) => l.id === params.id) || null;
    if (typeof params.index === 'number') {
      const idx = Math.max(0, Math.min(state.layers.length - 1, params.index));
      return state.layers[state.layers.length - 1 - idx] || null;
    }
    if (params.name) return state.layers.find((l) => l.name === params.name) || null;
    return activeLayer();
  };
  const _layerDocBounds = (layer) => {
    if (!layer) return null;
    const c = _renderLayerOutput(layer) || layer.canvas;
    if (!c || !c.getContext) return null;
    const data = c.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, c.width, c.height).data;
    const b = _maskAlphaBounds(data, c.width, c.height, 8);
    if (!b) return null;
    const off = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    return { x: b.x + (off.x || 0), y: b.y + (off.y || 0), w: b.w, h: b.h };
  };
  // The placed photo/content layer bounds (top-most non-adjustment, non-text
  // raster layer with real content). Used to place titles inside the photo and
  // to centre a crop-to-aspect on the actual image rather than the canvas.
  const _imageLayerBounds = () => {
    for (let i = state.layers.length - 1; i >= 0; i--) {
      const l = state.layers[i];
      if (!l || l.kind === 'adjustment' || l.kind === 'text' || !l.canvas) continue;
      const b = _layerDocBounds(l);
      if (b && b.w > 16 && b.h > 16) return b;
    }
    return null;
  };
  // Focus centre for a crop-to-aspect: the face/subject selection if one is
  // present, else the image layer centre, else the canvas centre.
  const _contentFocusCenter = () => {
    if (state.wandMask) {
      try {
        const d = state.wandMask.getContext('2d').getImageData(0, 0, state.imgWidth, state.imgHeight).data;
        const b = _maskAlphaBounds(d, state.imgWidth, state.imgHeight, 8);
        if (b) return { x: b.x + b.w / 2, y: b.y + b.h / 2 };
      } catch (_) {}
    }
    const ib = _imageLayerBounds();
    if (ib) return { x: ib.x + ib.w / 2, y: ib.y + ib.h / 2 };
    return { x: state.imgWidth / 2, y: state.imgHeight / 2 };
  };
  const _controlSelect = (layer) => {
    if (!layer) return null;
    state.activeLayerId = layer.id;
    state.activeGroupId = null;
    state.selectedLayerIds = [layer.id];
    _renderLayerPanel();
    _syncToolClearIndicators();
    return layer.id;
  };
  const _controlLayerSummary = (l) => {
    let coverage = null;
    try {
      if (l && l.canvas && l.canvas.width) {
        const c = document.createElement('canvas'); c.width = 48; c.height = 48;
        const cx = c.getContext('2d'); cx.drawImage(l.canvas, 0, 0, 48, 48);
        const d = cx.getImageData(0, 0, 48, 48).data;
        let on = 0;
        for (let i = 3; i < d.length; i += 4) if (d[i] > 8) on++;
        coverage = on / (48 * 48);
      }
    } catch (_) {}
    return {
      id: l.id, name: l.name, kind: l.kind || 'raster', coverage,
      maskCount: (l.masks || []).length,
      visible: l.visible !== false, opacity: typeof l.opacity === 'number' ? l.opacity : 1,
      blendMode: l.blendMode || 'source-over', locked: !!l.locked, clipped: !!l.clipped,
      adjustment: l.adjustment ? l.adjustment.type : null,
    };
  };
  const _activeDocEntry = () => {
    if (!state.documentId) state.documentId = 'doc-' + (++_activeDocumentSeq);
    let entry = _openDocuments.find((d) => d.id === state.documentId);
    if (!entry) {
      entry = { id: state.documentId, name: state.draftName || 'Untitled', width: state.imgWidth, height: state.imgHeight, doc: null };
      _openDocuments.push(entry);
    }
    return entry;
  };
  // Set while closing the active tab: the switch op's snapshot step would
  // otherwise re-add the just-closed id (and copy its pixels onto the
  // survivor), so it is skipped for that one transition.
  let _suppressDocSync = false;
  const _syncActiveDocument = () => {
    try {
      if (_suppressDocSync || !state.editorOpen) return null;
      const entry = _activeDocEntry();
      entry.doc = _serializeEditorDocument(state);
      entry.name = state.draftName || entry.name;
      entry.width = state.imgWidth; entry.height = state.imgHeight;
      return entry;
    } catch (_) { return null; }
  };
  const _controlState = {
    installEditorControl() {
      const control = _createEditorControl({
        getState: () => ({
          editorOpen: !!state.editorOpen, width: state.imgWidth, height: state.imgHeight,
          layerCount: state.layers.length, activeLayerId: state.activeLayerId,
          selectedLayerIds: state.selectedLayerIds.slice(), tool: state.tool, zoom: state.zoom,
        }),
        handlers: {
          'document.info': { description: 'Current document + selection summary.', run: () => ({
            width: state.imgWidth, height: state.imgHeight, layerCount: state.layers.length,
            activeLayerId: state.activeLayerId, selectedLayerIds: state.selectedLayerIds.slice(),
            tool: state.tool, zoom: state.zoom, draftName: state.draftName || null,
          }) },
          'document.importImage': { description: 'Import an image from a data URL as a new (rasterized) layer {dataUrl,name,raster}.', run: (p) => new Promise((resolve, reject) => { if (!p || !p.dataUrl) { reject(new Error('dataUrl required')); return; } const img = new Image(); img.onload = () => { try { _handleImportedImage(img, p.name || 'Imported image'); if (p.raster !== false) { const l = activeLayer(); if (l && l.kind === 'placed') _rasterizePlacedLayer(l); } resolve(state.activeLayerId); } catch (e) { reject(e); } }; img.onerror = () => reject(new Error('image load failed')); img.src = p.dataUrl; }) },
          'layers.list': { description: 'List layers, top-most first.', run: () => state.layers.slice().reverse().map(_controlLayerSummary) },
          'layers.select': { description: 'Activate a layer by id/index/name.', run: (p) => _controlSelect(_controlFindLayer(p)) },
          'layers.addRaster': { description: 'Add an empty raster layer.', run: () => { _addEmptyLayer(); return state.activeLayerId; } },
          'layers.addAdjustment': { description: 'Add an adjustment layer by type.', run: (p) => { const rawType = p && (p.type || p.adjustment); if (!rawType) throw new Error('type required'); _addAdjustmentLayer(_normalizeAdjustmentArgs({ type: rawType }).adjType); return state.activeLayerId; } },
          'layers.duplicate': { description: 'Duplicate a layer.', run: (p) => { _controlSelect(_controlFindLayer(p)); _layerPanelRenderer.duplicateActiveLayer?.(); return state.activeLayerId; } },
          'layers.delete': { description: 'Delete layers (defaults to selection).', run: (p) => { if (p && (p.id || p.index || p.name)) _controlSelect(_controlFindLayer(p)); _layerPanelRenderer.deleteSelectedLayers?.(); return true; } },
          'layers.setOpacity': { description: 'Set a layer opacity (0-1).', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); _saveState(`Change opacity of ${l.name}`); l.opacity = Math.max(0, Math.min(1, Number(p.opacity))); composite(); _renderLayerPanel(); return l.id; } },
          'layers.setBlend': { description: 'Set a layer blend mode.', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); _saveState(`Change blend mode of ${l.name}`); l.blendMode = p.blendMode || p.mode || 'source-over'; composite(); _renderLayerPanel(); return l.id; } },
          'layers.placeImage': { description: 'Place an image (data URL) as a NEW layer, masked to the current selection when one exists; never overwrites the original. Instruction mode (mode:"instruction" or differenceMask:true) keeps untouched areas pixel-identical via a difference map. {dataUrl,name,masked,blend,opacity,x,y,w,h,mode,differenceMask,diffThreshold,diffGrow,diffFeather}.', run: (p) => new Promise((resolve, reject) => { if (!p || !p.dataUrl) { reject(new Error('dataUrl required')); return; } const img = new Image(); img.onload = () => { try { _saveState(`Place ${p.name || 'image'}`); const dw = state.imgWidth, dh = state.imgHeight; const useDiff = p.nativeSize !== true && ((p.differenceMask === true) || String(p.mode || '').toLowerCase() === 'instruction'); const beforeSnap = useDiff ? flatten() : null; const nativeSize = p.nativeSize === true && !useDiff; const geometry = imageResultGeometry(img.naturalWidth, img.naturalHeight, dw, dh); const layer = createLayer(p.name || 'Placed image', nativeSize ? geometry.width : dw, nativeSize ? geometry.height : dh); const nativeOffset = { x: geometry.offsetX, y: geometry.offsetY }; if (nativeSize) state.layerOffsets.set(layer.id, nativeOffset); let tw = Number(p.w), th = Number(p.h); if (!(tw > 0) || !(th > 0)) { if (nativeSize) { tw = geometry.drawWidth; th = geometry.drawHeight; } else if (useDiff) { tw = dw; th = dh; } else { const scale = Math.min(dw / img.naturalWidth, dh / img.naturalHeight); tw = Math.max(1, Math.round(img.naturalWidth * scale)); th = Math.max(1, Math.round(img.naturalHeight * scale)); } } let tx = Number(p.x), ty = Number(p.y); if (!Number.isFinite(tx)) tx = nativeSize ? geometry.drawX : useDiff ? 0 : Math.round((dw - tw) / 2); if (!Number.isFinite(ty)) ty = nativeSize ? geometry.drawY : useDiff ? 0 : Math.round((dh - th) / 2); layer.ctx.imageSmoothingEnabled = true; layer.ctx.imageSmoothingQuality = 'high'; layer.ctx.drawImage(img, tx, ty, tw, th); if (p.masked !== false && state.wandMask) { layer.ctx.save(); layer.ctx.globalCompositeOperation = 'destination-in'; layer.ctx.drawImage(state.wandMask, nativeSize ? -nativeOffset.x : 0, nativeSize ? -nativeOffset.y : 0); layer.ctx.restore(); } else if (useDiff && beforeSnap) { const diff = _differenceMaskCanvas(beforeSnap, layer.canvas, { threshold: p.diffThreshold, grow: p.diffGrow, feather: p.diffFeather, edgeExcludePx: 0 }); const explicitEdge = p.edgeExcludePx != null ? Number(p.edgeExcludePx) : null; const sceneReplace = diff.changedFraction > 0.5; const edgeExclude = sceneReplace ? 0 : (explicitEdge != null ? explicitEdge : 3); if (edgeExclude > 0) _clearMaskEdgeBand(diff.mask, edgeExclude); layer.ctx.save(); layer.ctx.globalCompositeOperation = 'destination-in'; layer.ctx.drawImage(diff.mask, 0, 0); layer.ctx.restore(); if (sceneReplace) _edgeFillFromInterior(layer.ctx, dw, dh, 3); } if (p.blend) layer.blendMode = p.blend; if (p.opacity != null) layer.opacity = Math.max(0, Math.min(1, Number(p.opacity))); state.layers.push(layer); state.activeLayerId = layer.id; state.selectedLayerIds = [layer.id]; _renderLayerPanel(); composite(); resolve(layer.id); } catch (e) { reject(e); } }; img.onerror = () => reject(new Error('image load failed')); img.src = p.dataUrl; }) },
          'layers.addMaskFromSelection': { description: 'Add a layer mask from the current selection (reveals the selection). {invert}.', run: (p) => { const parent = _activeParentLayer(); if (!parent) throw new Error('no layer'); _saveState('Add layer mask'); const mask = _ensureActiveMaskLayer(); if (!mask) throw new Error('could not create mask'); const w = mask.canvas.width, h = mask.canvas.height; const mctx = mask.ctx; const off = state.layerOffsets.get(parent.id) || { x: 0, y: 0 }; const ox = -(off.x || 0), oy = -(off.y || 0); mctx.globalCompositeOperation = 'source-over'; mctx.clearRect(0, 0, w, h); if (state.wandMask) { if (p && p.invert) { mctx.fillStyle = '#fff'; mctx.fillRect(0, 0, w, h); mctx.globalCompositeOperation = 'destination-out'; mctx.drawImage(state.wandMask, ox, oy); mctx.globalCompositeOperation = 'source-over'; } else { mctx.drawImage(state.wandMask, ox, oy); } } else { mctx.fillStyle = (p && p.invert) ? '#000' : '#fff'; mctx.fillRect(0, 0, w, h); } composite(); _renderLayerPanel(); return mask.id; } },
          'layers.removeMask': { description: 'Remove the active layer mask (does not affect pixels).', run: () => { const parent = _activeParentLayer(); if (!parent || !parent.masks || !parent.masks.length) throw new Error('no mask'); _saveState('Remove layer mask'); parent.masks = parent.masks.filter((m) => m.id !== parent.activeMaskId); parent.activeMaskId = parent.masks[0]?.id || null; composite(); _renderLayerPanel(); return true; } },
          'layers.applyMask': { description: 'Bake the active layer mask into the layer alpha and remove the mask.', run: () => { const parent = _activeParentLayer(); const mask = _getActiveMaskLayer(); if (!parent || !parent.ctx || !mask) throw new Error('no mask to apply'); _saveState('Apply layer mask'); _bakeMaskIntoLayer(parent.ctx, mask.canvas, 0, 0); parent.masks = parent.masks.filter((m) => m.id !== mask.id); parent.activeMaskId = parent.masks[0]?.id || null; composite(); _renderLayerPanel(); return true; } },
          'mask.invert': { description: 'Invert the active layer mask.', run: () => { const mask = _getActiveMaskLayer(); if (!mask) throw new Error('no mask'); _saveState('Invert mask'); const w = mask.canvas.width, h = mask.canvas.height; const tmp = document.createElement('canvas'); tmp.width = w; tmp.height = h; tmp.getContext('2d').drawImage(mask.canvas, 0, 0); const mctx = mask.ctx; mctx.globalCompositeOperation = 'source-over'; mctx.clearRect(0, 0, w, h); mctx.fillStyle = '#fff'; mctx.fillRect(0, 0, w, h); mctx.globalCompositeOperation = 'destination-out'; mctx.drawImage(tmp, 0, 0); mctx.globalCompositeOperation = 'source-over'; composite(); _renderLayerPanel(); return true; } },
          'mask.feather': { description: 'Feather the active layer mask edge {radius}.', run: (p) => { const mask = _getActiveMaskLayer(); if (!mask) throw new Error('no mask'); const radius = Math.max(0, Number(p && p.radius) || 4); _saveState('Feather mask'); const out = _featherMaskCanvas((w, h) => { const c = document.createElement('canvas'); c.width = w; c.height = h; return c; }, mask.canvas, radius); mask.ctx.globalCompositeOperation = 'source-over'; mask.ctx.clearRect(0, 0, mask.canvas.width, mask.canvas.height); mask.ctx.drawImage(out, 0, 0); composite(); _renderLayerPanel(); return { radius }; } },
          'layers.getImage': { description: 'Return a layer as a PNG data URL (id/index/name).', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); const c = _renderLayerOutput(l) || l.canvas; if (!c || !c.toDataURL) throw new Error('layer has no raster content'); return { id: l.id, name: l.name, kind: l.kind || 'raster', width: c.width, height: c.height, dataUrl: c.toDataURL('image/png') }; } },
          'layers.getBounds': { description: 'Return the non-transparent bounds of a layer in document space (id/index/name).', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l || !l.canvas) throw new Error('layer not found'); const c = _renderLayerOutput(l) || l.canvas; const data = c.getContext('2d', { willReadFrequently: true }).getImageData(0, 0, c.width, c.height).data; const b = _maskAlphaBounds(data, c.width, c.height, 8); const off = state.layerOffsets.get(l.id) || { x: 0, y: 0 }; return { id: l.id, name: l.name, bounds: b, x: (b ? b.x : 0) + (off.x || 0), y: (b ? b.y : 0) + (off.y || 0), width: b ? b.w : 0, height: b ? b.h : 0 }; } },
          'ai.removeBackground': { description: 'Remove a layer background and store it as a NON-destructive layer mask {id/index/name}.', run: async (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l || !l.canvas) throw new Error('layer not found'); const image = l.canvas.toDataURL('image/png').split(',')[1]; const res = await fetch('/api/image/remove-bg', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ image }) }); if (!res.ok) { let err = res.statusText; try { const e = await res.json(); err = e.detail || e.error || err; } catch (_) {} throw new Error(err); } const data = await res.json(); if (data.error) throw new Error(data.error); if (!data.image) throw new Error('No image returned'); const img = await _decodeAIImage(data.image, _aiSignal); const cut = document.createElement('canvas'); cut.width = l.canvas.width; cut.height = l.canvas.height; const cctx = cut.getContext('2d'); cctx.drawImage(img, 0, 0, cut.width, cut.height); cctx.globalCompositeOperation = 'source-in'; cctx.fillStyle = '#ffffff'; cctx.fillRect(0, 0, cut.width, cut.height); _saveState('Remove background (mask)'); if (!l.masks) l.masks = []; const mask = { id: 'mask-' + (state.nextLayerId++), name: 'Background removed', canvas: cut, ctx: cctx, visible: true, mode: 'layer', space: 'layer', linked: true, offset: { x: 0, y: 0 } }; l.masks.push(mask); l.activeMaskId = mask.id; composite(); _renderLayerPanel(); return { layerId: l.id, maskId: mask.id }; } },
          'ai.generativeFill': { description: 'Generative fill: inpaint the current selection with a prompt; result is a NEW layer masked to the selection. {prompt}.', run: (p) => _aiInpaintSelection((p && p.prompt) || '') },
          'ai.replaceBackground': { description: 'Replace the background/scene with new content while keeping the subject (server-side subject mask + harmonise + contact shadow). {prompt}.', run: (p) => _aiReplaceBackground((p && p.prompt) || '') },
          'ai.outpaint': { description: 'Extend/outpaint the canvas to a ratio (16:9, 9:16) or size WxH via the server outpaint pipeline (pad + strip inpaint with tone match, original pixels preserved). {prompt,ratio,size,context,steps}.', run: (p) => _aiOutpaint((p && p.prompt) || '', { ratio: p && p.ratio, size: p && p.size, context: p && p.context, steps: p && p.steps }) },
          'ai.fillEmpty': { description: 'AI-fill the empty/transparent parts of the canvas with generated content that continues the scene. {prompt}.', run: (p) => _aiFillEmpty((p && p.prompt) || '') },
          'ai.removeObject': { description: 'Remove the selected object and fill naturally. {prompt}.', run: (p) => _aiInpaintSelection((p && p.prompt) || 'remove the object, fill the area naturally') },
          'ai.harmonize': { description: 'Harmonize the layer/selection lighting with the rest of the image; result is a NEW layer. {strength}.', run: async (p) => { const { canvas } = await _aiEditCanvas('/api/image/harmonize', { strength: Number(p && p.strength) || 0.4 }); return _placeResultLayer(canvas, 'Harmonized', state.wandMask || null); } },
          'ai.generativeUpscale': { description: 'Upscale the image 2x/4x; result is a NEW layer. Falls back to a high-quality canvas upscale labelled "basic upscale" when no Real-ESRGAN model is served. {scale}.', run: async (p) => { const scale = Number(p && p.scale) === 4 ? 4 : 2; try { const { canvas } = await _aiEditCanvas('/api/image/upscale-local', { scale }); return _placeResultLayer(canvas, `Upscaled ${scale}x`, null); } catch (e) { if (!['checkpoint_unavailable', 'dependency_unavailable'].includes(e?.code)) throw e; const src = flatten(); const c = document.createElement('canvas'); c.width = Math.max(1, Math.round(src.width * scale)); c.height = Math.max(1, Math.round(src.height * scale)); const cx = c.getContext('2d'); cx.imageSmoothingEnabled = true; cx.imageSmoothingQuality = 'high'; cx.drawImage(src, 0, 0, c.width, c.height); _saveState('Upscale (basic)'); _resizeCanvasDocument(state, c.width, c.height, { anchorX: 0, anchorY: 0 }); const layerId = _placeResultLayer(c, `Upscaled ${scale}x (basic upscale)`, null); return { layerId, scale, method: 'basic', reason: String(e && e.message || e) }; } } },
          'ai.generateImage': { description: 'Generate an image with the saved generation model and fit it proportionally as a new layer. {prompt,width,height}.', run: (p) => _generateImage(p || {}) },
          'ai.generativeExpand': { description: 'Generatively expand the canvas to width×height; only the new border is inpainted, the original pixels are kept pixel-identical, and the seam is feathered. {width,height,anchor,prompt}.', run: async (p) => { const tw = Math.max(1, Math.round(Number(p && p.width) || state.imgWidth)); const th = Math.max(1, Math.round(Number(p && p.height) || state.imgHeight)); if (tw <= state.imgWidth && th <= state.imgHeight) throw new Error('target must be larger than the current canvas'); const anchor = (p && p.anchor) || 'center'; const anchorX = anchor === 'left' ? 0 : anchor === 'right' ? 1 : 0.5; const anchorY = anchor === 'top' ? 0 : anchor === 'bottom' ? 1 : 0.5; _saveState('Generative expand'); const steps = Math.max(1, Math.round(Number(p && p.steps) || 4)); const sw = state.imgWidth; const sh = state.imgHeight; _resizeCanvasDocument(state, tw, th, { anchorX, anchorY }); const flat = flatten(); const b = _contentBounds(); const mask = document.createElement('canvas'); mask.width = tw; mask.height = th; const mctx = mask.getContext('2d'); mctx.fillStyle = '#ffffff'; mctx.fillRect(0, 0, tw, th); const prefill = document.createElement('canvas'); prefill.width = tw; prefill.height = th; const pctx = prefill.getContext('2d'); pctx.imageSmoothingEnabled = true; pctx.drawImage(flat, 0, 0, tw, th); if (b) { mctx.clearRect(b.x, b.y, b.w, b.h); const bx = b.x, by = b.y, bw = b.w, bh = b.h, rx = bx + bw, by2 = by + bh; if (bx > 0) pctx.drawImage(flat, bx, by, 1, bh, 0, by, bx, bh); if (rx < tw) pctx.drawImage(flat, rx - 1, by, 1, bh, rx, by, tw - rx, bh); if (by > 0) pctx.drawImage(flat, bx, by, bw, 1, bx, 0, bw, by); if (by2 < th) pctx.drawImage(flat, bx, by2 - 1, bw, 1, bx, by2, bw, th - by2); if (bx > 0 && by > 0) pctx.drawImage(flat, bx, by, 1, 1, 0, 0, bx, by); if (rx < tw && by > 0) pctx.drawImage(flat, rx - 1, by, 1, 1, rx, 0, tw - rx, by); if (bx > 0 && by2 < th) pctx.drawImage(flat, bx, by2 - 1, 1, 1, 0, by2, bx, th - by2); if (rx < tw && by2 < th) pctx.drawImage(flat, rx - 1, by2 - 1, 1, 1, rx, by2, tw - rx, th - by2); } else { const tx = Math.round((tw - sw) * anchorX); const ty = Math.round((th - sh) * anchorY); mctx.clearRect(tx, ty, sw, sh); } const image = prefill.toDataURL('image/png').split(',')[1]; const maskB64 = mask.toDataURL('image/png').split(',')[1]; const res = await fetch('/api/image/inpaint', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ image, mask: maskB64, prompt: (p && p.prompt) || 'extend the scene seamlessly, continuing the surrounding content and lighting naturally', steps }) }); if (!res.ok) { let err = res.statusText; try { const e = await res.json(); err = e.detail || e.error || err; } catch (_) {} throw new Error(err); } const data = await res.json(); if (data.error) throw new Error(data.error); if (!data.image) throw new Error('No image returned'); const img = await _decodeAIImage(data.image, _aiSignal); const seam = Math.max(12, Math.round(Math.min(tw, th) * 0.02)); let blendMask = _growMaskCanvas(mask, seam, true); blendMask = _featherMaskCanvas((cw, ch) => { const c = document.createElement('canvas'); c.width = cw; c.height = ch; return c; }, blendMask, Math.round(seam * 1.4)); const layer = createLayer('Generative expand', tw, th); layer.ctx.imageSmoothingEnabled = true; layer.ctx.imageSmoothingQuality = 'high'; layer.ctx.drawImage(img, 0, 0, tw, th); if (b) { const edge = _edgeBandAverage(flat, b); if (edge) { layer.ctx.save(); layer.ctx.globalAlpha = 0.14; layer.ctx.fillStyle = `rgb(${edge[0]}, ${edge[1]}, ${edge[2]})`; layer.ctx.fillRect(0, 0, tw, th); layer.ctx.restore(); } } _bakeMaskIntoLayer(layer.ctx, blendMask); state.layers.push(layer); state.activeLayerId = layer.id; state.selectedLayerIds = [layer.id]; composite(); _renderLayerPanel(); return { width: tw, height: th, layerId: layer.id, seam, steps }; } },
          'layers.rename': { description: 'Rename a layer {id|index|name, name|newName}.', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); const next = String(p.name || p.newName || '').trim(); if (!next) throw new Error('name required'); _saveState('Rename layer'); l.name = next; _renderLayerPanel(); return l.id; } },
          'layers.setVisibility': { description: 'Show/hide a layer {id|index|name, visible}.', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); _saveState('Toggle layer visibility'); l.visible = (p.visible === undefined) ? !l.visible : !!p.visible; composite(); _renderLayerPanel(); return l.visible; } },
          'layers.reorder': { description: 'Move a layer in z-order {id|index|name, direction:up|down|top|bottom}.', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); const i = state.layers.indexOf(l); if (i < 0) throw new Error('layer not in stack'); const dir = p.direction || 'up'; let j = i; if (dir === 'up') j = Math.min(state.layers.length - 1, i + 1); else if (dir === 'down') j = Math.max(0, i - 1); else if (dir === 'top') j = state.layers.length - 1; else if (dir === 'bottom') j = 0; if (j === i) return l.id; _saveState('Reorder layer'); state.layers.splice(i, 1); state.layers.splice(j, 0, l); composite(); _renderLayerPanel(); return l.id; } },
          'layers.rasterize': { description: 'Rasterize a placed or text layer into pixels {id|index|name}.', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); _saveState('Rasterize layer'); if (l.kind === 'placed' && _rasterizePlacedLayer) _rasterizePlacedLayer(l); else if (l.kind === 'text' && _rasterizeTextLayer) _rasterizeTextLayer(l); composite(); _renderLayerPanel(); return l.id; } },
          'layers.mergeDown': { description: 'Merge the active layer down into the layer below.', run: () => { const b = document.getElementById('ge-merge-down'); if (!b) throw new Error('merge down unavailable'); b.click(); return true; } },
          'layers.mergeLayers': { description: 'Merge all selected layers into the lowest one (Photoshop Layer > Merge Layers).', run: () => { let ids = (Array.isArray(state.selectedLayerIds) ? state.selectedLayerIds : []).filter((id) => state.layers.some((l) => l.id === id)); if (ids.length < 2) { const i = state.layers.findIndex((l) => l.id === state.activeLayerId); if (i > 0) ids = [state.layers[i - 1].id, state.layers[i].id]; } if (ids.length < 2) throw new Error('select at least two layers'); _saveState('Merge layers'); const merged = _mergeLayersByIds(ids, _renderLayerOutput); if (!merged) throw new Error('these layers cannot be merged'); composite(); _renderLayerPanel(); return merged.id; } },
          'layers.flatten': { description: 'Flatten all layers into a single layer.', run: () => { const layers = state.layers || []; if (layers.length < 2) return state.activeLayerId || null; const visible = layers.filter(l => l.visible); if (visible.length >= 2) { document.getElementById('ge-merge-all')?.click(); return state.activeLayerId; } const base = visible[0] || layers[0]; _saveState('Flatten image'); for (const l of layers) if (l !== base) state.layerOffsets.delete(l.id); base.visible = true; state.layers = [base]; state.layerGroups = []; state.activeLayerId = base.id; state.selectedLayerIds = [base.id]; _renderLayerPanel(); composite(); return base.id; } },
          'layers.align': { description: 'Align/distribute the selected layers {mode:left|center|right|top|middle|bottom|distribute-h|distribute-v}.', run: (p) => { const sel = state.layers.filter((l) => state.selectedLayerIds.includes(l.id)); if (sel.length < 2) throw new Error('select at least two layers'); const mode = p.mode || 'left'; _saveState('Align layers'); if (mode === 'distribute-h' || mode === 'distribute-v') _distributeSelectedLayers(state, sel, mode === 'distribute-h' ? 'horizontal' : 'vertical'); else _alignSelectedLayers(state, sel, mode); composite(); _renderLayerPanel(); return mode; } },
          'layer.flip': { description: 'Flip one layer in place {axis:h|v, id|index|name}.', run: (p = {}) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); state.activeLayerId = l.id; _flipActiveLayer(p.axis === 'v' ? 'v' : 'h'); return l.id; } },
          'layer.rotate': { description: 'Rotate one layer by 90/180/270 degrees {degrees, id|index|name}.', run: (p = {}) => { const l = _controlFindLayer(p) || activeLayer(); if (!l) throw new Error('layer not found'); const deg = Number(p.degrees) || 90; if (![90, 180, 270].includes(((deg % 360) + 360) % 360)) throw new Error('degrees must be 90, 180 or 270'); state.activeLayerId = l.id; _rotateActiveLayer(deg); return l.id; } },
          'document.rotate': { description: 'Rotate the whole document (all layers + canvas) by 90/180/270 {degrees}.', run: (p = {}) => { const deg = Number(p.degrees) || 90; if (![90, 180, 270].includes(((deg % 360) + 360) % 360)) throw new Error('degrees must be 90, 180 or 270'); _rotateAllLayers(deg); return { degrees: deg }; } },
          'document.rotateArbitrary': { description: 'Rotate the whole image by an arbitrary angle {degrees} (clockwise; negative = counter-clockwise), expanding the canvas to fit.', run: (p = {}) => { const deg = Number(p.degrees); if (!Number.isFinite(deg)) throw new Error('degrees required'); _rotateAllLayersArbitrary(deg); return { degrees: deg }; } },
          'document.flip': { description: 'Flip the whole document (all layers + canvas) {axis:h|v}.', run: (p = {}) => { const axis = p.axis === 'v' ? 'v' : 'h'; _flipAllLayers(axis); return { axis }; } },
          'document.perspectiveCrop': { description: 'Straighten an arbitrary quadrilateral {corners:[{x,y},{x,y},{x,y},{x,y}]} (TL,TR,BR,BL in document coords) to a resized rectangle (Perspective Crop); flattens to a single raster layer.', run: (p = {}) => { const corners = Array.isArray(p.corners) ? p.corners : null; if (!corners || corners.length < 4) throw new Error('corners required (4 points)'); return _applyPerspectiveCrop(corners); } },
          'selection.polygon': { description: 'Polygon selection {points:[[x,y],...]} (>=3).', run: (p) => { const pts = Array.isArray(p.points) ? p.points : null; if (!pts || pts.length < 3) throw new Error('points[] required (>=3)'); const w = state.imgWidth, h = state.imgHeight; const c = document.createElement('canvas'); c.width = w; c.height = h; const cx = c.getContext('2d'); cx.fillStyle = '#fff'; cx.beginPath(); pts.forEach((pt, i) => { const x = Number(Array.isArray(pt) ? pt[0] : pt.x) || 0; const y = Number(Array.isArray(pt) ? pt[1] : pt.y) || 0; if (i === 0) cx.moveTo(x, y); else cx.lineTo(x, y); }); cx.closePath(); cx.fill(); _saveState('Polygon selection'); _commitSelectionMask(c, activeLayer(), p.mode || 'replace', 'polygon'); composite(); _syncToolClearIndicators(); return { points: pts.length }; } },
          'selection.fill': { description: 'Fill the current selection with a color on the active pixel layer {color}.', run: (p) => { const layer = activeLayer(); if (!layer || !layer.canvas || layer.kind === 'adjustment') throw new Error('select a pixel layer'); if (!state.wandMask) throw new Error('no selection'); _saveState('Fill selection'); const tmp = document.createElement('canvas'); tmp.width = layer.canvas.width; tmp.height = layer.canvas.height; const tctx = tmp.getContext('2d'); tctx.fillStyle = p.color || state.color || '#000000'; tctx.fillRect(0, 0, tmp.width, tmp.height); const mask = _maskCanvasForLayer(layer, false, 0); const eff = document.createElement('canvas'); eff.width = tmp.width; eff.height = tmp.height; const ectx = eff.getContext('2d'); ectx.drawImage(tmp, 0, 0); ectx.globalCompositeOperation = 'destination-in'; ectx.drawImage(mask, 0, 0); layer.ctx.drawImage(eff, 0, 0); composite(); _renderLayerPanel(); return true; } },
          'selection.fillPrompt': { description: 'Open the Fill dialog for the current selection or active layer.', run: () => { _doFillSelection(); return true; } },
          'fill.flood': { description: 'Paint-bucket flood-fill a pixel layer {x, y, color, tolerance, id|index|name}.', run: (p = {}) => { const l = _controlFindLayer(p) || activeLayer(); if (!l || !l.canvas) throw new Error('layer not found'); const off = state.layerOffsets.get(l.id) || { x: 0, y: 0 }; const count = _bucketTool.fillAtPoint(l, Number(p.x) - off.x, Number(p.y) - off.y, { color: p.color, tolerance: p.tolerance }); if (!count) throw new Error('nothing to fill at that point'); return { layerId: l.id, count }; } },
          'selection.delete': { description: 'Delete the pixels inside the current selection.', run: async () => { if (!state.wandMask) throw new Error('no selection'); await _wandDeleteSelection({ saveHistory: true, message: 'Selection deleted' }); return true; } },
          'selection.copy': { description: 'Copy (or cut with cut:true) the selection pixels to the internal clipboard.', run: async (p) => { if (!state.wandMask) throw new Error('no selection'); await _copyPixelsToClipboard({ cut: !!(p && p.cut) }); return true; } },
          'selection.paste': { description: 'Paste the internal clipboard as a new layer.', run: (p = {}) => { if (!state.internalClipboard) throw new Error('clipboard empty'); return _placeResultLayer(state.internalClipboard, p.name || 'Pasted', null); } },
          'edit.copyMerged': { description: 'Copy the flattened composite of all visible layers to the clipboard (Photoshop Edit > Copy Merged).', run: () => { const flat = flatten(); state.internalClipboard = flat; state.internalClipboardOffset = { x: 0, y: 0 }; flat.toBlob((blob) => { if (blob && navigator.clipboard?.write && typeof ClipboardItem !== 'undefined') { navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]).then(() => uiModule?.showToast?.('Copied merged')).catch(() => uiModule?.showToast?.('Copied merged (editor only)')); } else uiModule?.showToast?.('Copied merged (editor only)'); }, 'image/png'); return { width: flat.width, height: flat.height }; } },
          'selection.feather': { description: 'Feather (soften) the current selection edge {radius}.', run: (p) => { if (!state.wandMask) throw new Error('no selection'); const r = Math.max(0, Math.min(100, Number(p.radius) || 8)); _saveState('Feather selection'); state.wandMask = _featherMaskCanvas(() => document.createElement('canvas'), state.wandMask, r); composite(); return { radius: r }; } },
          'selection.expand': { description: 'Expand the current selection by {amount} pixels.', run: (p) => { if (!state.wandMask) throw new Error('no selection'); const amt = Math.max(0, Math.min(64, Number(p.amount) || 4)); _saveState('Expand selection'); state.wandMask = _growMaskCanvas(state.wandMask, amt, true); composite(); return { amount: amt }; } },
          'selection.contract': { description: 'Contract the current selection by {amount} pixels.', run: (p) => { if (!state.wandMask) throw new Error('no selection'); const amt = Math.max(0, Math.min(64, Number(p.amount) || 4)); _saveState('Contract selection'); state.wandMask = _growMaskCanvas(state.wandMask, amt, false); composite(); return { amount: amt }; } },
          'selection.border': { description: 'Replace the selection with a {width}-pixel band hugging its edge, growing outward and inward from it (Photoshop Select > Modify > Border).', run: (p) => { if (!state.wandMask) throw new Error('no selection'); const wdt = Math.max(1, Math.min(64, Number(p.width) || 4)); const outer = _growMaskCanvas(state.wandMask, wdt, true); const inner = _growMaskCanvas(state.wandMask, wdt, false); const out = document.createElement('canvas'); out.width = outer.width; out.height = outer.height; const octx = out.getContext('2d'); octx.drawImage(outer, 0, 0); octx.globalCompositeOperation = 'destination-out'; octx.drawImage(inner, 0, 0); _saveState('Border selection'); state.wandMask = out; composite(); _syncToolClearIndicators(); return { width: wdt }; } },
          'selection.smooth': { description: 'Round the corners and soften jagged edges of the current selection by {radius} pixels (Photoshop Select > Modify > Smooth).', run: (p) => { if (!state.wandMask) throw new Error('no selection'); const r = Math.max(1, Math.min(64, Number(p.radius) || 4)); const sm = _featherMaskCanvas((cw, ch) => { const c = document.createElement('canvas'); c.width = cw || state.imgWidth; c.height = ch || state.imgHeight; return c; }, state.wandMask, r); const sctx = sm.getContext('2d'); const id = sctx.getImageData(0, 0, sm.width, sm.height); for (let i = 3; i < id.data.length; i += 4) id.data[i] = id.data[i] >= 128 ? 255 : 0; sctx.putImageData(id, 0, 0); _saveState('Smooth selection'); state.wandMask = sm; composite(); _syncToolClearIndicators(); return { radius: r }; } },
          'selection.grow': { description: 'Grow the current selection by {amount} pixels, extending it into nearby pixels (Photoshop Select > Grow).', run: (p) => { if (!state.wandMask) throw new Error('no selection'); const amt = Math.max(1, Math.min(64, Number(p.amount) || 1)); _saveState('Grow selection'); state.wandMask = _growMaskCanvas(state.wandMask, amt, true); composite(); _syncToolClearIndicators(); return { amount: amt }; } },
          'selection.similar': { description: 'Extend the selection to every similar-coloured pixel across the layer (Photoshop Select > Similar) {fuzziness,mode}.', run: (p = {}) => { const layer = activeLayer(); if (!layer || !layer.canvas) throw new Error('no pixel layer'); const src = _getWandSource(layer); const fuzz = Number.isFinite(Number(p.fuzziness)) ? Number(p.fuzziness) : (state.colorRangeFuzz ?? 40); let target = null; if (state.wandMask) { try { const md = _maskCanvasForLayer(layer, false, 0); const dd = md.getContext('2d').getImageData(0, 0, src.w, src.h).data; let r = 0, g = 0, b = 0, n = 0; for (let i = 0; i < src.data.length; i += 4) { if (dd[i + 3] < 128) continue; r += src.data[i]; g += src.data[i + 1]; b += src.data[i + 2]; n += 1; } if (n) target = { r: Math.round(r / n), g: Math.round(g / n), b: Math.round(b / n) }; } catch (_) { target = null; } } if (!target) target = _hexToRgb(state.color || '#000000'); const mask = _colorRangeMask(src.data, src.w, src.h, target, fuzz); const mode = state.wandMask ? (p.mode || 'add') : (p.mode || 'replace'); _saveState('Select similar'); _commitSelectionMask(mask, layer, mode, 'color-range'); composite(); _syncToolClearIndicators(); return { color: target, fuzziness: fuzz, mode }; } },
          'text.edit': { description: 'Edit an existing text layer {id|index|name, content, font, size, color, align, tracking, lineHeight}.', run: (p) => { const l = _controlFindLayer(p) || activeLayer(); if (!l || l.kind !== 'text' || !l.text) throw new Error('text layer not found'); _saveState('Edit text'); if (p.content != null) l.text.content = String(p.content); if (p.font) l.text.font = p.font; if (p.size != null) l.text.size = Number(p.size); if (p.color) l.text.color = p.color; if (p.align) l.text.align = p.align; if (p.tracking != null) l.text.tracking = Number(p.tracking); if (p.lineHeight != null) l.text.lineHeight = Number(p.lineHeight); _rerenderTextLayer(l, l.text.content); composite(); _renderLayerPanel(); return l.id; } },
          'document.crop': { description: 'Crop the document {x,y,width,height} (or use the current selection bounds when omitted).', run: (p) => { let rect = null; if (p && (p.width || p.w) && (p.height || p.h)) rect = { x: Number(p.x) || 0, y: Number(p.y) || 0, width: Number(p.width || p.w), height: Number(p.height || p.h) }; else if (state.wandMask) { const b = _maskAlphaBounds(state.wandMask.getContext('2d').getImageData(0, 0, state.imgWidth, state.imgHeight).data, state.imgWidth, state.imgHeight, 8); if (b) rect = { x: b.x, y: b.y, width: b.w, height: b.h }; } if (!rect) throw new Error('crop rect or selection required'); _saveState('Crop'); _cropDocument(state, rect); composite(); _renderLayerPanel(); _schedulePersist(); try { _fitZoom(); } catch (_) {} return rect; } },
          'document.trim': { description: 'Trim the document to the non-transparent bounds of the active pixel layer (Photo > Trim).', run: () => { const cur = activeLayer(); const target = (cur && cur.kind !== 'adjustment' && cur.canvas) ? cur : state.layers.slice().reverse().find((l) => l && l.canvas && l.kind !== 'adjustment'); if (!target) throw new Error('no pixel layer to trim'); const w = target.canvas.width, h = target.canvas.height; const b = _maskAlphaBounds(target.ctx.getImageData(0, 0, w, h).data, w, h, 8); if (!b) throw new Error('nothing to trim'); const off = state.layerOffsets.get(target.id) || { x: 0, y: 0 }; const rect = { x: Math.round(off.x + b.x), y: Math.round(off.y + b.y), width: b.w, height: b.h }; if (rect.x <= 0 && rect.y <= 0 && rect.width >= state.imgWidth && rect.height >= state.imgHeight) return { trimmed: false, rect }; _saveState('Trim'); _cropDocument(state, rect); composite(); _renderLayerPanel(); _schedulePersist(); try { _fitZoom(); } catch (_) {} return { trimmed: true, rect }; } },
          'document.savePsd': { description: 'Export the layered document as a PSD (also triggers a browser download). Returns {filename,size,dataUrl,layerNames}.', run: () => { const payload = _exportLayeredPsd(); if (!payload) throw new Error('no layers to export'); return { filename: payload.filename, size: payload.bytes.length, dataUrl: payload.dataUrl, layerNames: payload.layerNames }; } },
          'document.extend': { description: 'Extend the canvas to a new size without cropping the image {width,height,anchor:top-left|top|top-right|left|center|right|bottom-left|bottom|bottom-right}.', run: (p) => { const nw = Math.max(1, Math.round(Number(p && (p.width || p.w)) || 0)); const nh = Math.max(1, Math.round(Number(p && (p.height || p.h)) || 0)); if (!nw || !nh) throw new Error('width and height required'); const a = String((p && p.anchor) || 'center').toLowerCase(); const ax = /left/.test(a) ? 0 : /right/.test(a) ? 1 : 0.5; const ay = /top/.test(a) ? 0 : /bottom/.test(a) ? 1 : 0.5; _saveState('Extend canvas'); _resizeCanvasDocument(state, nw, nh, { anchorX: ax, anchorY: ay }); composite(); _renderLayerPanel(); _schedulePersist(); try { _fitZoom(); } catch (_) {} return { width: nw, height: nh, anchor: a }; } },
          'document.resizeCanvas': { description: 'Resample the whole image to a new pixel size {width,height}. Aspect-preserving by default: if the target aspect differs from the current image it first crops to that aspect (centred on the subject/selection when present) and then scales UNIFORMLY, so content is never stretched. Pass {allowDistort:true} for an intentional non-uniform resize.', run: (p = {}) => { const nw = Math.max(1, Math.round(Number(p && (p.width || p.w)) || 0)); const nh = Math.max(1, Math.round(Number(p && (p.height || p.h)) || 0)); if (!nw || !nh) throw new Error('width and height required'); const tgtAspect = nw / nh; if (!p.allowDistort) { const focus = _contentFocusCenter(); const rect = _aspectFitCropRect({ width: state.imgWidth, height: state.imgHeight, focusX: focus.x, focusY: focus.y, targetAspect: tgtAspect }); if (rect && (Math.abs(rect.width - state.imgWidth) > 1 || Math.abs(rect.height - state.imgHeight) > 1)) { _saveState('Crop to aspect'); _cropDocument(state, { x: rect.x, y: rect.y, width: rect.width, height: rect.height }); } } _saveState('Resize image'); _resizeImageDocument(state, nw, nh, {}); composite(); _renderLayerPanel(); _schedulePersist(); try { _fitZoom(); } catch (_) {} return { width: nw, height: nh }; } },
          'document.exportLayers': { description: 'Return each visible layer as a PNG data URL.', run: () => state.layers.filter((l) => l.visible !== false).map((l) => { try { const c = _renderLayerOutput(l); return { id: l.id, name: l.name, dataUrl: c.toDataURL('image/png') }; } catch (_) { return { id: l.id, name: l.name, dataUrl: null }; } }) },
          'layers.addStyle': { description: 'Add a non-destructive layer style (drop-shadow, stroke, outer-glow, gradient-overlay, ...) to the active layer/group. {type,params}.', run: (p) => { const type = (p && p.type) || 'drop-shadow'; const layer = state.activeGroupId ? (state.layerGroups || []).find(g => g.id === state.activeGroupId) : activeLayer(); if (!layer) throw new Error('no layer'); _saveState(`Add ${type}`); _applyLayerStyleNonInteractive(layer, type, (p && p.params) || {}); composite(); _renderLayerPanel(); return { type }; } },
          'photo.autoTone': { description: 'Camera-Raw-style auto tone/colour: per-channel levels, auto white balance, exposure + contrast. Applies to the active pixel layer.', run: () => { const layer = _retouchTargetLayer(); if (!layer) throw new Error('no pixel layer'); const img = layer.ctx.getImageData(0, 0, layer.canvas.width, layer.canvas.height); const params = _analyzeAutoTone(img.data, img.width, img.height); const out = _applyAutoTone(img.data, img.width, img.height, params); _saveState('Auto tone'); _writeLayerData(layer, out); composite(); _renderLayerPanel(); return { brightness: params.brightness, contrast: params.contrast, layerId: layer.id }; } },
          'adjustments.equalize': { description: 'Histogram-equalise the active pixel layer for a balanced tonal range (Photoshop Image > Adjustments > Equalize).', run: () => { const layer = _retouchTargetLayer(); if (!layer) throw new Error('no pixel layer'); const w = layer.canvas.width, h = layer.canvas.height; const img = layer.ctx.getImageData(0, 0, w, h); const d = img.data; if (!d.length) return { changed: false }; const lut = new Uint8ClampedArray(256 * 3); let any = false; for (let c = 0; c < 3; c += 1) { const hist = new Uint32Array(256); let count = 0; for (let i = c; i < d.length; i += 4) { if (d[i + 3] === 0) continue; hist[d[i]] += 1; count += 1; } if (!count) continue; let cdfMin = 0; for (let v = 0; v < 256 && !cdfMin; v += 1) cdfMin = hist[v]; const denom = Math.max(1, count - cdfMin); let cum = 0; for (let v = 0; v < 256; v += 1) { cum += hist[v]; lut[c * 256 + v] = Math.round(((cum - cdfMin) / denom) * 255); } any = true; } if (!any) return { changed: false }; const out = new Uint8ClampedArray(d.length); for (let i = 0; i < d.length; i += 4) { out[i] = lut[d[i]]; out[i + 1] = lut[256 + d[i + 1]]; out[i + 2] = lut[512 + d[i + 2]]; out[i + 3] = d[i + 3]; } _saveState('Equalize'); _writeLayerData(layer, out); composite(); _renderLayerPanel(); return { changed: true, layerId: layer.id }; } },
          'retouch.skin': { description: 'Skin smoothing (frequency separation, keeps texture, preserves luminance) over skin tones, excluding eyes/brows/lips. {smooth,opacity,blemish,radius,threshold,dilate,feather}.', run: (p = {}) => { const layer = _retouchTargetLayer(); if (!layer) throw new Error('no pixel layer'); const w = layer.canvas.width, h = layer.canvas.height; const smoothR = Math.min(14, Math.max(2, Number(p.smooth) || 8)); const opac = Math.min(0.45, Math.max(0.2, Number.isFinite(Number(p.opacity)) ? Number(p.opacity) : 0.35)); const img = layer.ctx.getImageData(0, 0, w, h); const sel = _selectionMaskDataForLayer(layer); const skin = _skinMaskFromData(img.data, w, h, null); const feat = _featureExclusionMask(img.data, w, h, null); const featD = _dilateAlpha(feat, w, h, Number.isFinite(Number(p.dilate)) ? Number(p.dilate) : 3); let mask = _subtractMask(skin, featD); const featherPx = Number.isFinite(Number(p.feather)) ? Math.max(0, Number(p.feather)) : 4; if (featherPx > 0) { const mc = document.createElement('canvas'); mc.width = w; mc.height = h; mc.getContext('2d').putImageData(new ImageData(mask, w, h), 0, 0); const fc = _featherMaskCanvas((cw, ch) => { const c = document.createElement('canvas'); c.width = cw; c.height = ch; return c; }, mc, featherPx); mask = fc.getContext('2d').getImageData(0, 0, w, h).data; } const out = _frequencySeparationSmooth(img.data, w, h, mask, { lowRadius: 8, smoothRadius: smoothR, opacity: opac }); const final = (p.blemish === false) ? out : _blemishRemoval(out, w, h, mask, { radius: Math.min(6, Math.max(1, Number(p.radius) || 4)), threshold: Math.max(12, Number(p.threshold) || 16) }); _saveState('Skin retouch'); _writeLayerData(layer, final); composite(); _renderLayerPanel(); return { masked: !!sel, layerId: layer.id, opacity: opac }; } },
          'retouch.blemish': { description: 'Remove small blemishes within the selection or skin region. {radius,threshold}.', run: (p = {}) => { const layer = _retouchTargetLayer(); if (!layer) throw new Error('no pixel layer'); const img = layer.ctx.getImageData(0, 0, layer.canvas.width, layer.canvas.height); const sel = _selectionMaskDataForLayer(layer); const mask = sel || _skinMaskFromData(img.data, img.width, img.height, null); const out = _blemishRemoval(img.data, img.width, img.height, mask, { radius: Number(p.radius) || 4, threshold: Number(p.threshold) || 16 }); _saveState('Blemish removal'); _writeLayerData(layer, out); composite(); _renderLayerPanel(); return true; } },
          'retouch.teeth': { description: 'Whiten teeth (SAM text "teeth", falling back to the current selection); desaturates yellow and lifts brightness with a small feather. {desat,bright}.', run: async (p = {}) => { const layer = _retouchTargetLayer(); if (!layer) throw new Error('no pixel layer'); try { await _samWithRetry(layer, { text: 'teeth' }, 'replace', null); } catch (_) {} const img = layer.ctx.getImageData(0, 0, layer.canvas.width, layer.canvas.height); const sel = _selectionMaskDataForLayer(layer); const mask = sel || _skinMaskFromData(img.data, img.width, img.height, null); const out = _teethWhitening(img.data, img.width, img.height, mask, { desat: Number.isFinite(Number(p.desat)) ? Number(p.desat) : 0.6, bright: Number.isFinite(Number(p.bright)) ? Number(p.bright) : 16 }); _saveState('Whiten teeth'); _writeLayerData(layer, out); composite(); _renderLayerPanel(); return { masked: !!sel, layerId: layer.id }; } },
          'layers.group': { description: 'Group the current selection.', run: () => { document.getElementById('ge-group-selected')?.click(); return true; } },
          'layers.ungroup': { description: 'Ungroup the active group.', run: () => { const b = document.querySelector('.ge-layer-group-row [title="Ungroup layers"]'); if (!b) throw new Error('no group selected'); b.click(); return true; } },
          'selection.selectAll': { description: 'Select the whole document.', run: () => { _selectAllSelection(); return true; } },
          'selection.deselect': { description: 'Clear the selection.', run: () => { _deselectSelection(); return true; } },
          'selection.invert': { description: 'Invert the selection.', run: () => { _invertSelection(); return true; } },
          'selection.rectangle': { description: 'Rectangular selection {x,y,w,h}.', run: (p) => { const rect = { x: Number(p.x) || 0, y: Number(p.y) || 0, w: Number(p.w) || 0, h: Number(p.h) || 0 }; const mask = _createMarqueeMask(state.imgWidth, state.imgHeight, rect, p.shape === 'ellipse' ? 'ellipse' : 'rectangle'); _commitSelectionMask(mask, activeLayer(), 'replace', 'marquee', null); return rect; } },
          'selection.ellipse': { description: 'Elliptical selection {x,y,w,h}.', run: (p) => { const rect = { x: Number(p.x) || 0, y: Number(p.y) || 0, w: Number(p.w) || 0, h: Number(p.h) || 0 }; const mask = _createMarqueeMask(state.imgWidth, state.imgHeight, rect, 'ellipse'); _commitSelectionMask(mask, activeLayer(), 'replace', 'marquee', null); return rect; } },
          'selection.hasMask': { description: 'Whether a document selection exists.', run: () => ({ active: !!state.wandMask, space: state.wandMaskSpace }) },
          'selection.maskBounds': { description: 'Alpha bounds of the current selection mask in document coordinates.', run: () => { if (!state.wandMask) return null; const d = state.wandMask.getContext('2d').getImageData(0, 0, state.imgWidth, state.imgHeight).data; return _maskAlphaBounds(d, state.imgWidth, state.imgHeight, 8); } },
          'selection.exportMask': { description: 'Return the current document selection as a PNG data URL {mask,width,height}, or null when nothing is selected.', run: () => { const doc = _selectionMaskAsDocument({ materializeLasso: true }); if (!doc) return null; return { mask: doc.toDataURL('image/png'), width: doc.width, height: doc.height }; } },
          'selection.regionLuminance': { description: 'Mean luminance (0-255) of the active pixel layer, restricted to the current selection when one exists.', run: () => { const layer = activeLayer(); if (!layer || !layer.canvas) return { luminance: null, samples: 0, masked: false }; const w = layer.canvas.width, h = layer.canvas.height; const d = layer.ctx.getImageData(0, 0, w, h).data; const mask = state.wandMask ? _maskCanvasForLayer(layer, false, 0).getContext('2d').getImageData(0, 0, w, h).data : null; let sum = 0, n = 0; for (let i = 0; i < d.length; i += 4) { if (mask && mask[i + 3] < 64) continue; sum += 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2]; n++; } return { luminance: n ? Math.round((sum / n) * 10) / 10 : null, samples: n, masked: !!state.wandMask }; } },
          'selection.subject': { description: 'Select the main subject in one click. An offline saliency pass runs first (background estimated from the layer border, Otsu threshold, largest connected blob); if it finds no distinct subject it falls back to a server SAM text prompt {label}, then to a centred region. {label,mode}.', run: async (p = {}) => { const layer = activeLayer(); if (!layer || !layer.canvas || layer.kind === 'adjustment') throw new Error('select a pixel layer'); const mode = p.mode || state.wandMode || 'replace'; const offline = _applyOfflineSubjectSelection(layer, mode); if (offline) return { mode, method: 'saliency', width: offline.width, height: offline.height }; const text = String(p.label || p.text || 'person').trim(); try { await _samWithRetry(layer, { text }, mode, null); return { text, mode, method: 'sam' }; } catch (e) { const w = state.imgWidth, h = state.imgHeight; const off = state.layerOffsets.get(layer.id) || { x: 0, y: 0 }; const lw = (layer.canvas && layer.canvas.width) || w, lh = (layer.canvas && layer.canvas.height) || h; const rect = { x: Math.round(off.x + lw * 0.18), y: Math.round(off.y + lh * 0.04), w: Math.round(lw * 0.64), h: Math.round(lh * 0.92) }; const mask = _createMarqueeMask(w, h, rect, 'rectangle'); _saveState('Select subject (approx)'); _commitSelectionMask(mask, layer, mode, 'subject-approx'); composite(); _syncToolClearIndicators(); return { text, mode, method: 'approx', reason: String(e && e.message || e) }; } } },
          'selection.samText': { description: 'Select an object by text with SAM {text,mode,fallbackColor,fuzziness}. When the SAM mask comes back empty and fallbackColor is given, fall back to a colour-range selection (keeps the caller\'s intent when SAM cannot isolate the object).', run: async (p) => { const layer = activeLayer(); if (!layer) throw new Error('no layer'); const text = String(p.text || '').trim(); if (!text) throw new Error('text required'); const mode = p.mode || state.wandMode || 'replace'; await _samWithRetry(layer, { text }, mode, null); let empty = true; if (state.wandMask && state.wandMask.width > 0) { try { const md = state.wandMask.getContext('2d').getImageData(0, 0, state.wandMask.width, state.wandMask.height).data; empty = !_maskAlphaBounds(md, state.wandMask.width, state.wandMask.height, 8); } catch (_) { empty = false; } } if (empty && p.fallbackColor) { const src = _getWandSource(layer); const target = _hexToRgb(typeof p.fallbackColor === 'string' ? p.fallbackColor : (state.color || '#000000')); const fuzz = Number.isFinite(Number(p.fuzziness)) ? Number(p.fuzziness) : (state.colorRangeFuzz ?? 40); const mask = _colorRangeMask(src.data, src.w, src.h, target, fuzz); _saveState('Color range selection (SAM fallback)'); _commitSelectionMask(mask, layer, mode, 'color-range'); composite(); _syncToolClearIndicators(); return { text, mode, fallback: 'colorRange', color: p.fallbackColor, fuzziness: fuzz }; } return { text, mode, empty }; } },
          'selection.face': { description: 'Select a face (SAM text "face", falling back to an upper-centre ellipse) {mode}.', run: async (p) => { const layer = activeLayer(); if (!layer) throw new Error('no layer'); const mode = p.mode || state.wandMode || 'replace'; try { await _samWithRetry(layer, { text: 'face' }, mode, null); return { text: 'face', method: 'sam' }; } catch (e) { const w = state.imgWidth, h = state.imgHeight; const off = state.layerOffsets.get(layer.id) || { x: 0, y: 0 }; const lw = (layer.canvas && layer.canvas.width) || w, lh = (layer.canvas && layer.canvas.height) || h; const rect = { x: Math.round(off.x + lw * 0.3), y: Math.round(off.y + lh * 0.1), w: Math.round(lw * 0.4), h: Math.round(lh * 0.34) }; const mask = _createMarqueeMask(w, h, rect, 'ellipse'); _saveState('Select face (approx)'); _commitSelectionMask(mask, layer, mode, 'face-approx'); composite(); _syncToolClearIndicators(); return { text: 'face', method: 'approx', reason: String(e && e.message || e) }; } } },
          'selection.sky': { description: 'Select the sky (SAM text, falling back to a top-region color range).', run: async (p) => { const layer = activeLayer(); if (!layer) throw new Error('no layer'); const mode = p.mode || state.wandMode || 'replace'; try { await _samWithRetry(layer, { text: 'sky' }, mode, null); return { text: 'sky', method: 'sam' }; } catch (e) { const w = state.imgWidth, h = state.imgHeight; const src = _getWandSource(layer); const band = Math.max(1, Math.round(src.h * 0.06)); let r = 0, g = 0, b = 0, n = 0; for (let y = 0; y < band; y++) { for (let x = 0; x < src.w; x += 4) { const i = (y * src.w + x) * 4; r += src.data[i]; g += src.data[i + 1]; b += src.data[i + 2]; n++; } } r = Math.round(r / n); g = Math.round(g / n); b = Math.round(b / n); const mask = _colorRangeMask(src.data, src.w, src.h, { r, g, b }, Number(p.fuzziness) || 55); _saveState('Select sky (approx)'); _commitSelectionMask(mask, layer, mode, 'sky-approx'); composite(); _syncToolClearIndicators(); return { method: 'approx', color: `rgb(${r},${g},${b})`, reason: String(e && e.message || e) }; } } },
          'selection.background': { description: 'Select the background: SAM subject inverted when possible, otherwise union the four corner colours {fuzziness,mode,subject}.', run: async (p) => { const layer = activeLayer(); if (!layer) throw new Error('no layer'); const mode = p.mode || state.wandMode || 'replace'; const subjText = String(p.subject || 'person').trim(); try { await _samWithRetry(layer, { text: subjText }, 'replace', null); _invertSelection(); return { method: 'sam-invert', subject: subjText }; } catch (eSam) { const src = _getWandSource(layer); const fuzz = Number.isFinite(Number(p.fuzziness)) ? Number(p.fuzziness) : 30; const pts = [[2, 2], [src.w - 3, 2], [2, src.h - 3], [src.w - 3, src.h - 3], [Math.floor(src.w / 2), 2], [2, Math.floor(src.h / 2)], [src.w - 3, Math.floor(src.h / 2)]]; const out = document.createElement('canvas'); out.width = src.w; out.height = src.h; const octx = out.getContext('2d'); for (const [x, y] of pts) { const i = (Math.max(0, Math.min(src.h - 1, y)) * src.w + Math.max(0, Math.min(src.w - 1, x))) * 4; const c = { r: src.data[i], g: src.data[i + 1], b: src.data[i + 2] }; octx.drawImage(_colorRangeMask(src.data, src.w, src.h, c, fuzz), 0, 0); } _saveState('Select background'); _commitSelectionMask(out, layer, mode, 'background'); composite(); _syncToolClearIndicators(); return { fuzziness: fuzz, method: 'corner-colors', reason: String(eSam && eSam.message || eSam) }; } } },
          'selection.colorRange': { description: 'Select a color range {color,fuzziness,mode}.', run: (p) => { const layer = activeLayer(); if (!layer) throw new Error('no layer'); const src = _getWandSource(layer); const target = _hexToRgb(p.color || state.color || '#000000'); const fuzz = Number.isFinite(Number(p.fuzziness)) ? Number(p.fuzziness) : (state.colorRangeFuzz ?? 40); const mask = _colorRangeMask(src.data, src.w, src.h, target, fuzz); _saveState('Color range selection'); _commitSelectionMask(mask, layer, p.mode || state.wandMode || 'replace', 'color-range'); composite(); _syncToolClearIndicators(); return { color: p.color || state.color, fuzziness: fuzz }; } },
          'colorLookup.loadCube': { description: 'Import an Adobe .cube 3D LUT from its text and apply it to the active layer as a Color Lookup adjustment ({text, strength}).', run: (p = {}) => { const text = String(p.text || ''); if (!text.trim()) throw new Error('text required'); const lut = _parseCubeLut(text); const cube = { size: lut.size, domainMin: Array.from(lut.domainMin), domainMax: Array.from(lut.domainMax), data: Array.from(lut.data) }; const strength = p.strength == null ? 100 : Number(p.strength); _addAdjustmentLayer('color-lookup', document.getElementById('ge-add-layer')); const l = activeLayer(); if (!l || !l._stagedAdj) throw new Error('adjustment not staged'); l.clipped = true; l._stagedAdj.params = { preset: 'cube', cube, strength }; const ok = document.querySelector('.ge-adj-popup [data-adj-action="ok"]'); if (!ok) throw new Error('adjustment popup missing'); ok.click(); return { layerId: l.id, size: cube.size, strength }; } },
          'colorLookup.exportCube': { description: 'Return the .cube text for the active Color Lookup adjustment (or for a supplied {cube}).', run: (p = {}) => { let cube = p && p.cube && p.cube.size ? p.cube : null; if (!cube) { const l = activeLayer(); const adj = l && l.adjustment; if (adj && adj.type === 'color-lookup' && adj.params && adj.params.cube && adj.params.cube.size) cube = adj.params.cube; } if (!cube) throw new Error('no cube loaded'); return { text: _generateCubeLut({ size: cube.size, domainMin: cube.domainMin || [0, 0, 0], domainMax: cube.domainMax || [1, 1, 1], data: cube.data }) }; } },
          'adjustments.apply': { description: 'Add an adjustment layer and commit it with params ({type,params}; also accepts the shorthand {adjustment,value} / flat numeric fields). Clipped to the target pixel layer so it only affects that layer and respects its alpha.', run: (p) => { if (!p) throw new Error('params required'); const { adjType, params } = _normalizeAdjustmentArgs(p); if (!adjType) throw new Error('type required'); _addAdjustmentLayer(adjType, document.getElementById('ge-add-layer')); const l = activeLayer(); if (!l || !l._stagedAdj) throw new Error('adjustment not staged'); l.clipped = true; if (params && Object.keys(params).length) Object.assign(l._stagedAdj.params, _normalizeAdjustmentParams(adjType, params)); const ok = document.querySelector('.ge-adj-popup [data-adj-action="ok"]'); if (!ok) throw new Error('adjustment popup missing'); ok.click(); return { layerId: l.id, type: adjType, clipped: !!l.clipped }; } },
          'filters.apply': { description: 'Apply a filter by its menu id (e.g. blur-gaussian).', run: async (p = {}) => { const _FILTER_ALIAS = { dehaze: 'dehaze', 'haze-removal': 'dehaze', haze: 'dehaze', blur: 'blur-gaussian', 'gaussian-blur': 'blur-gaussian', 'motion-blur': 'blur-motion', 'zoom-blur': 'blur-zoom', 'radial-blur': 'blur-zoom', sharpen: 'sharpen', 'sharpen-edges': 'sharpen-edges', unsharp: 'unsharp-mask', 'unsharp-mask': 'unsharp-mask', 'smart-sharpen': 'unsharp-mask', noise: 'noise-add', 'add-noise': 'noise-add', despeckle: 'noise-despeckle', 'reduce-noise': 'noise-despeckle', 'dust-scratches': 'noise-despeckle', 'box-blur': 'blur-box', 'surface-blur': 'blur-surface', custom: 'other-custom', 'custom-kernel': 'other-custom', maximum: 'other-maximum', minimum: 'other-minimum', median: 'noise-median', 'polar-coordinates': 'distort-polar', polar: 'distort-polar', 'difference-clouds': 'render-difference-clouds', 'diff-clouds': 'render-difference-clouds', 'lens-flare': 'render-lens-flare', flare: 'render-lens-flare', fibers: 'render-fibers', fiber: 'render-fibers', 'oil-paint': 'stylize-oil-paint', oil: 'stylize-oil-paint', 'lens-correction': 'distort-lens-correction', 'lens-correct': 'distort-lens-correction', diffuse: 'stylize-diffuse', 'ocean-ripple': 'distort-ocean-ripple', ocean: 'distort-ocean-ripple', glass: 'distort-glass', 'mosaic-tiles': 'pixelate-mosaic-tiles', 'mosaic-tile': 'pixelate-mosaic-tiles', wind: 'stylize-wind', 'trace-contour': 'stylize-trace-contour', 'halftone-pattern': 'sketch-halftone-pattern', halftone: 'sketch-halftone-pattern', reticulation: 'sketch-reticulation', shear: 'distort-shear', 'note-paper': 'sketch-note-paper', notepaper: 'sketch-note-paper', glow: 'blur-gaussian', 'soft-glow': 'blur-gaussian', 'soft-focus': 'blur-gaussian', pixelate: 'pixelate-mosaic', mosaic: 'pixelate-mosaic', crystallize: 'pixelate-crystallize', emboss: 'stylize-emboss', 'find-edges': 'stylize-find-edges', solarize: 'stylize-solarize', twirl: 'distort-twirl', pinch: 'distort-pinch', spherize: 'distort-spherize', ripple: 'distort-ripple', clouds: 'render-clouds', vignette: 'vignette', 'post-crop-vignette': 'vignette', 'darken-edges': 'vignette', grain: 'noise-add', 'film-grain': 'noise-add', clarity: 'clarity', 'local-contrast': 'clarity', 'micro-contrast': 'clarity', structure: 'clarity', 'high-pass': 'high-pass', highpass: 'high-pass', 'high-pass-filter': 'high-pass', 'lens-blur': 'lens-blur', 'depth-blur': 'lens-blur', 'depth-of-field': 'lens-blur', 'dof': 'lens-blur', 'tilt-shift': 'lens-blur', 'bokeh-blur': 'lens-blur', charcoal: 'sketch-charcoal', 'chalk-charcoal': 'sketch-chalk-charcoal', chalkcharcoal: 'sketch-chalk-charcoal', 'graphic-pen': 'sketch-graphic-pen', graphicpen: 'sketch-graphic-pen', photocopy: 'sketch-photocopy', 'water-paper': 'sketch-water-paper', waterpaper: 'sketch-water-paper', 'sharpen-more': 'sharpen-more', 'poster-edges': 'artistic-poster-edges', posteredges: 'artistic-poster-edges', cutout: 'artistic-cutout', 'ink-outlines': 'brush-ink-outlines', inkoutlines: 'brush-ink-outlines', 'stained-glass': 'texture-stained-glass', stainedglass: 'texture-stained-glass', 'texture-grain': 'texture-grain', grain: 'texture-grain', 'texture-texturizer': 'texture-texturizer', texturizer: 'texture-texturizer', 'texture-patchwork': 'texture-patchwork', patchwork: 'texture-patchwork', 'texture-craquelure': 'texture-craquelure', craquelure: 'texture-craquelure', 'brush-crosshatch': 'brush-crosshatch', crosshatch: 'brush-crosshatch' }; const rawId = p.id || p.filter || p.type || p.name || p.effect; if (!rawId) throw new Error('id required'); const id = _FILTER_ALIAS[String(rawId).toLowerCase()] || rawId; if (id === 'dehaze') { const cur = activeLayer(); const layer = (cur && cur.kind !== 'adjustment' && cur.canvas) ? cur : state.layers.slice().reverse().find((l) => l && l.canvas && l.kind !== 'adjustment'); if (!layer) throw new Error('no pixel layer for dehaze'); const w = layer.canvas.width, h = layer.canvas.height; let amt = Number(p.amount); if (!Number.isFinite(amt)) amt = 70; else if (amt <= 1) amt *= 100; const img = layer.ctx.getImageData(0, 0, w, h); const out = _dehazeImageData(img.data, w, h, { strength: Math.max(0, Math.min(100, amt)) / 100 }); _saveState('Haze Removal'); layer.ctx.clearRect(0, 0, w, h); layer.ctx.putImageData(new ImageData(out, w, h), 0, 0); composite(); _renderLayerPanel(); return { id: 'dehaze', direct: true, amount: amt }; } if (id === 'clarity') { const cur = activeLayer(); const layer = (cur && cur.kind !== 'adjustment' && cur.canvas) ? cur : state.layers.slice().reverse().find((l) => l && l.canvas && l.kind !== 'adjustment'); if (!layer) throw new Error('no pixel layer for clarity'); let amt = Number(p.amount); if (!Number.isFinite(amt)) amt = 20; else if (amt <= 1) amt *= 100; const rad = Math.max(1, Math.min(80, Number(p.radius) || 30)); const clampAmt = Number.isFinite(Number(p.clamp)) ? Math.max(0, Number(p.clamp)) : 10; const w = layer.canvas.width, h = layer.canvas.height; const img = layer.ctx.getImageData(0, 0, w, h); let out; try { out = _guidedClarity(img.data, w, h, { amount: amt, radius: rad, clamp: clampAmt }); } catch (_) { out = img.data; } _saveState('Clarity'); layer.ctx.putImageData(new ImageData(out, w, h), 0, 0); composite(); _renderLayerPanel(); return { id: 'clarity', direct: true, edgeAware: true }; } if (id === 'vignette') { const cur = activeLayer(); const layer = (cur && cur.kind !== 'adjustment' && cur.canvas) ? cur : state.layers.slice().reverse().find((l) => l && l.canvas && l.kind !== 'adjustment'); if (!layer) throw new Error('no pixel layer for vignette'); const w = layer.canvas.width, h = layer.canvas.height; let araw = Number(p.amount); if (!Number.isFinite(araw)) araw = 30; else if (araw <= 1) araw *= 100; const amt = Math.max(0, Math.min(100, araw)) / 100; let fraw = Number(p.feather); if (!Number.isFinite(fraw)) fraw = 0.55; else if (fraw > 1) fraw /= 100; const feather = Math.max(0.1, Math.min(1, fraw)); _saveState('Vignette'); const g = layer.ctx.createRadialGradient(w / 2, h / 2, Math.min(w, h) * (1 - feather) * 0.5, w / 2, h / 2, Math.max(w, h) * 0.72); g.addColorStop(0, 'rgba(0,0,0,0)'); g.addColorStop(1, `rgba(0,0,0,${amt})`); layer.ctx.save(); layer.ctx.fillStyle = g; layer.ctx.fillRect(0, 0, w, h); layer.ctx.restore(); composite(); _renderLayerPanel(); return { id: 'vignette', direct: true }; } if (id === 'high-pass') { const cur = activeLayer(); const layer = (cur && cur.kind !== 'adjustment' && cur.canvas) ? cur : state.layers.slice().reverse().find((l) => l && l.canvas && l.kind !== 'adjustment'); if (!layer) throw new Error('no pixel layer for high-pass'); const w = layer.canvas.width, h = layer.canvas.height; let rad = Number(p.radius); if (!Number.isFinite(rad)) rad = 10; rad = Math.max(0.5, Math.min(60, rad)); const snap = _snapshotLayer(layer); const tmp = document.createElement('canvas'); tmp.width = w; tmp.height = h; try { _gaussianBlur(snap, { radius: rad }, tmp.getContext('2d')); } catch (_) { tmp.getContext('2d').drawImage(snap, 0, 0); } const base = snap.getContext('2d').getImageData(0, 0, w, h); const blurd = tmp.getContext('2d').getImageData(0, 0, w, h); const out = layer.ctx.createImageData(w, h); for (let i = 0; i < base.data.length; i += 4) { out.data[i] = Math.max(0, Math.min(255, 128 + (base.data[i] - blurd.data[i]))); out.data[i + 1] = Math.max(0, Math.min(255, 128 + (base.data[i + 1] - blurd.data[i + 1]))); out.data[i + 2] = Math.max(0, Math.min(255, 128 + (base.data[i + 2] - blurd.data[i + 2]))); out.data[i + 3] = base.data[i + 3]; } _saveState('High pass'); layer.ctx.clearRect(0, 0, w, h); layer.ctx.putImageData(out, 0, 0); composite(); _renderLayerPanel(); return { id: 'high-pass', direct: true, radius: rad }; } if (id === 'lens-blur') { const cur = activeLayer(); const layer = (cur && cur.kind !== 'adjustment' && cur.canvas) ? cur : state.layers.slice().reverse().find((l) => l && l.canvas && l.kind !== 'adjustment'); if (!layer) throw new Error('no pixel layer for lens-blur'); const w = layer.canvas.width, h = layer.canvas.height; let rad = Number(p.radius); if (!Number.isFinite(rad)) rad = 14; rad = Math.max(1, Math.min(80, rad)); let focus = Number(p.focus); if (!Number.isFinite(focus)) focus = 0.5; focus = Math.max(0, Math.min(1, focus)); let band = Number(p.band); if (!Number.isFinite(band)) band = 0.28; band = Math.max(0.02, Math.min(0.9, band)); let feather = Number(p.feather); if (!Number.isFinite(feather)) feather = 0.16; feather = Math.max(0.01, Math.min(0.45, feather)); const snap = _snapshotLayer(layer); const blur = document.createElement('canvas'); blur.width = w; blur.height = h; const bctx = blur.getContext('2d'); try { _gaussianBlur(snap, { radius: rad }, bctx); } catch (_) { bctx.drawImage(snap, 0, 0); } const bandMask = document.createElement('canvas'); bandMask.width = w; bandMask.height = h; const mctx2 = bandMask.getContext('2d'); const grad = mctx2.createLinearGradient(0, 0, 0, h); const bandTop = Math.max(0, focus - band), bandBot = Math.min(1, focus + band), topEdge = Math.max(0, focus - band - feather), botEdge = Math.min(1, focus + band + feather); grad.addColorStop(0, 'rgba(255,255,255,0)'); grad.addColorStop(Math.max(0.001, topEdge), 'rgba(255,255,255,0)'); grad.addColorStop(Math.max(0.002, bandTop), 'rgba(255,255,255,1)'); grad.addColorStop(Math.min(0.998, bandBot), 'rgba(255,255,255,1)'); grad.addColorStop(Math.min(0.999, botEdge), 'rgba(255,255,255,0)'); grad.addColorStop(1, 'rgba(255,255,255,0)'); mctx2.fillStyle = grad; mctx2.fillRect(0, 0, w, h); bctx.save(); bctx.globalCompositeOperation = 'destination-out'; bctx.drawImage(bandMask, 0, 0); bctx.restore(); const sharp = document.createElement('canvas'); sharp.width = w; sharp.height = h; const sctx = sharp.getContext('2d'); sctx.drawImage(snap, 0, 0); sctx.globalCompositeOperation = 'destination-in'; sctx.drawImage(bandMask, 0, 0); _saveState('Lens blur'); layer.ctx.clearRect(0, 0, w, h); layer.ctx.drawImage(blur, 0, 0); layer.ctx.drawImage(sharp, 0, 0); composite(); _renderLayerPanel(); return { id: 'lens-blur', direct: true, focus, band }; } const item = document.querySelector(`[data-filter-action="${id}"]`); if (!item) throw new Error(`unknown filter: ${id}`); const current = activeLayer(); if (!current || current.kind === 'adjustment' || !current.canvas) { const idx = state.layers.findIndex((l) => l.id === state.activeLayerId); let pick = null; for (let i = (idx < 0 ? state.layers.length - 1 : idx - 1); i >= 0; i--) { const l = state.layers[i]; if (l && l.kind !== 'adjustment' && l.canvas) { pick = l; break; } } if (!pick) { for (let i = 0; i < state.layers.length; i++) { const l = state.layers[i]; if (l && l.kind !== 'adjustment' && l.canvas) { pick = l; break; } } } if (!pick) throw new Error('no pixel layer for filter'); state.activeLayerId = pick.id; state.selectedLayerIds = [pick.id]; try { _renderLayerPanel(); } catch (_) {} } item.click(); const apply = await new Promise((resolve) => { let tries = 0; const t = setInterval(() => { const b = document.querySelector('.ge-filter-overlay .ge-filter-modal-actions [data-action="apply"]'); if (b || ++tries > 60) { clearInterval(t); resolve(b || null); } }, 25); }); if (!apply) throw new Error(`filter dialog did not open for: ${id}`); apply.click(); return { id }; } },
          'filters.applyMasked': { description: 'Apply a filter only within the selection {id,radius/amount,invert}.', run: (p) => { const layer = activeLayer(); if (!layer || layer.kind === 'adjustment') throw new Error('select a pixel layer'); const hasMask = !!state.wandMask; const snap = _snapshotLayer(layer); const out = document.createElement('canvas'); out.width = layer.canvas.width; out.height = layer.canvas.height; const octx = out.getContext('2d'); const id = p.id || 'blur-gaussian'; const haloFreeBgBlur = id === 'blur-gaussian' && hasMask && !!p.invert; if (haloFreeBgBlur) { octx.drawImage(_backgroundBlurPlate(layer, snap, Number(p.radius) || 10), 0, 0); } else if (id === 'blur-gaussian') _gaussianBlur(snap, { radius: Number(p.radius) || 10 }, octx); else if (id === 'sharpen') _sharpen(snap, { amount: Number(p.amount) || 60 }, octx); else if (id === 'unsharp-mask') _unsharpMask(snap, { amount: Number(p.amount) || 80 }, octx); else throw new Error(`unsupported masked filter: ${id}`); _saveState(`Masked ${id}`); _commitMaskedEffect(layer, snap, out, hasMask ? !!p.invert : false); composite(); _renderLayerPanel(); return { id, invert: hasMask ? !!p.invert : false, masked: hasMask, haloFree: haloFreeBgBlur }; } },
          'adjustments.applyMasked': { description: 'Apply masked pixel adjustments {brightness,contrast,saturation,warmth,hue,invert,sourceHue} within the selection. hue is a hue rotation in degrees (0-360) that preserves lightness and saturation and is limited to pixels near sourceHue (or the dominant masked hue) with a soft falloff, so windows/chrome keep their colour.', run: (p) => { const layer = activeLayer(); if (!layer || layer.kind === 'adjustment') throw new Error('select a pixel layer'); _saveState('Masked adjustment'); _applyMaskedAdjust(layer, p || {}); composite(); _renderLayerPanel(); return { masked: !!state.wandMask }; } },
          'transform.start': { description: 'Begin a transform.', run: () => { _startTransform(); return true; } },
          'transform.apply': { description: 'Commit the active transform.', run: () => { _confirmTransform(); return true; } },
          'transform.cancel': { description: 'Cancel the active transform.', run: () => { _cancelTransform(); return true; } },
          'text.add': { description: 'Add a text layer {text,x,y,color,size,font,align}.', run: (p) => { _saveState('Add text'); const layer = createLayer('Text', 1, 1); layer.kind = 'text'; layer.text = _textDataFromControls({ color: p.color || state.color, frameWidth: 320, autoWidth: false }); layer.text.content = p.text || 'Text'; if (p.color) layer.text.color = p.color; if (p.size) layer.text.fontSize = Number(p.size); if (p.font) layer.text.fontFamily = p.font; if (p.align) layer.text.align = p.align; _renderTextLayer(layer); state.layerOffsets.set(layer.id, { x: Math.round(Number(p.x) || 0), y: Math.round(Number(p.y) || 0) }); state.layers.push(layer); state.activeLayerId = layer.id; _renderLayerPanel(); composite(); return layer.id; } },
          'path.add': { description: 'Create a vector path layer from document-space points [{x,y},…] {points,closed?}.', run: (p = {}) => { const pts = Array.isArray(p.points) ? p.points.filter((q) => Number.isFinite(Number(q && q.x)) && Number.isFinite(Number(q && q.y))).map((q) => ({ x: Number(q.x), y: Number(q.y) })) : []; if (pts.length < 2) throw new Error('need at least two points'); _saveState('Add path'); const layer = _ensurePathLayer(); _drawPathDraft(layer, pts); _commitPathDraft(); _renderLayerPanel(); composite(); return { id: layer.id, points: pts.length }; } },
          'path.addCurve': { description: 'Create a curved vector path layer from an analytic curve: {type:"ellipse",cx,cy,rx,ry,startDeg?,endDeg?,rotationDeg?} | {type:"bezier"|"cubic",points:[p0,c1,c2,p3]} | {type:"quadratic",points:[p0,c1,p2]} | {type:"smooth",points:[…]}. The curve is flattened to a dense polyline.', run: (p = {}) => { const type = String(p.type || 'ellipse').toLowerCase(); let pts = []; if (type === 'ellipse' || type === 'arc') { const cx = Number(p.cx); const cy = Number(p.cy); const rx = Math.abs(Number(p.rx)); const ry = Math.abs(Number.isFinite(Number(p.ry)) ? Number(p.ry) : Number(p.rx)); if (![cx, cy, rx, ry].every(Number.isFinite)) throw new Error('cx, cy, rx, ry required'); const start = (Number(p.startDeg) || 0) * Math.PI / 180; const end = p.endDeg == null ? start + Math.PI * 2 : (Number(p.endDeg) || 0) * Math.PI / 180; pts = _ellipsePoints(cx, cy, rx, ry, { start, end, rotation: (Number(p.rotationDeg) || 0) * Math.PI / 180 }); } else if (type === 'bezier' || type === 'cubic') { const c = Array.isArray(p.points) ? p.points : []; if (c.length < 4) throw new Error('bezier needs 4 points'); pts = _cubicBezierPoints(c[0], c[1], c[2], c[3]); } else if (type === 'quadratic') { const c = Array.isArray(p.points) ? p.points : []; if (c.length < 3) throw new Error('quadratic needs 3 points'); pts = _quadraticBezierPoints(c[0], c[1], c[2]); } else if (type === 'smooth') { pts = _smoothPathPoints(Array.isArray(p.points) ? p.points : []); } else { throw new Error('unknown curve type: ' + type); } if (pts.length < 2) throw new Error('curve needs at least two points'); _saveState('Add curved path'); const layer = _ensurePathLayer(); _drawPathDraft(layer, pts); layer.shape = _normalizeShapeData({ ...layer.shape, fillColor: p.fill || 'rgba(0,0,0,0)', strokeColor: p.stroke || '#2b8cff' }); _renderShapeLayer(layer); _commitPathDraft(); _renderLayerPanel(); composite(); return { id: layer.id, points: pts.length, type }; } },
          'text.onCircle': { description: 'Lay a text layer around a circle. {layerId?, cx?, cy?, radius?} — defaults to the text layer centre and a radius of ~30% of the shorter canvas side.', run: (p = {}) => { const textLayer = (p.layerId ? _controlFindLayer(p) : null) || (activeLayer() && activeLayer().kind === 'text' ? activeLayer() : null) || state.layers.slice().reverse().find((l) => l && l.kind === 'text'); if (!textLayer) throw new Error('no text layer'); const w = textLayer.canvas ? textLayer.canvas.width : 0; const h = textLayer.canvas ? textLayer.canvas.height : 0; const off = state.layerOffsets.get(textLayer.id) || { x: 0, y: 0 }; const cx = Number.isFinite(Number(p.cx)) ? Number(p.cx) : Math.round(off.x + w / 2); const cy = Number.isFinite(Number(p.cy)) ? Number(p.cy) : Math.round(off.y + h / 2); const radius = Number.isFinite(Number(p.radius)) ? Math.abs(Number(p.radius)) : Math.max(40, Math.round(Math.min(state.imgWidth, state.imgHeight) * 0.3)); _saveState('Text on a circle'); const pts = _ellipsePoints(cx, cy, radius, radius, { start: Math.PI / 2, end: Math.PI / 2 + Math.PI * 2 }); const layer = _ensurePathLayer(); _drawPathDraft(layer, pts); layer.shape = _normalizeShapeData({ ...layer.shape, fillColor: 'rgba(0,0,0,0)', strokeColor: '#2b8cff' }); _renderShapeLayer(layer); const result = _attachTextToPath(textLayer, layer); if (!result) throw new Error('could not attach text'); state.activeLayerId = textLayer.id; state.selectedLayerIds = [textLayer.id]; _renderLayerPanel(); composite(); return { ...result, radius, cx, cy }; } },
          'text.attachToPath': { description: 'Lay a text layer along a path layer (text on a path). {layerId?, pathLayerId?} — defaults to the active/newest text layer and the selected/newest path layer.', run: (p = {}) => { const textLayer = (p.layerId ? _controlFindLayer(p) : null) || (activeLayer() && activeLayer().kind === 'text' ? activeLayer() : null) || state.layers.slice().reverse().find((l) => l && l.kind === 'text'); if (!textLayer) throw new Error('no text layer'); const active = activeLayer(); const pathLayer = (p.pathLayerId ? state.layers.find((l) => l.id === p.pathLayerId) : null) || (active && active.kind === 'shape' && active.shape && active.shape.type === 'path' ? active : null) || state.layers.slice().reverse().find((l) => l && l.kind === 'shape' && l.shape && l.shape.type === 'path'); if (!pathLayer) throw new Error('no path layer'); _saveState('Text on a path'); const result = _attachTextToPath(textLayer, pathLayer); if (!result) throw new Error('path needs at least two points'); state.activeLayerId = textLayer.id; state.selectedLayerIds = [textLayer.id]; _renderLayerPanel(); composite(); return result; } },
          'text.detachFromPath': { description: 'Return a text layer that sits on a path to a normal straight baseline. {layerId?}', run: (p = {}) => { const textLayer = (p.layerId ? _controlFindLayer(p) : null) || (activeLayer() && activeLayer().kind === 'text' ? activeLayer() : null) || state.layers.slice().reverse().find((l) => l && l.kind === 'text'); if (!textLayer) throw new Error('no text layer'); if (!textLayer.text || !textLayer.text.path) throw new Error('text is not on a path'); _saveState('Detach text from path'); _detachTextFromPath(textLayer); _renderLayerPanel(); composite(); return { id: textLayer.id }; } },
          'text.layout': { description: 'Position/resize a title text layer RELATIVE to the image layer bounds (so it stays inside the photo). {id?,anchor:"top-center"|"center"|"bottom-center"|"custom",sizePct,marginPct,size,x,y}.', run: (p = {}) => { const layer = (p && p.id ? _controlFindLayer(p) : null) || state.layers.slice().reverse().find((l) => l && l.kind === 'text'); if (!layer) throw new Error('no text layer'); const ib = _imageLayerBounds(); const targetW = ib ? ib.w : state.imgWidth; const targetH = ib ? ib.h : state.imgHeight; const baseX = ib ? ib.x : 0; const baseY = ib ? ib.y : 0; _saveState('Place title'); if (p.sizePct) { const s = Math.max(8, Math.round(targetH * Math.min(0.2, Math.max(0.08, Number(p.sizePct))))); layer.text.size = s; _renderTextLayer(layer); } else if (Number.isFinite(Number(p.size)) && Number(p.size) > 0) { layer.text.size = Number(p.size); _renderTextLayer(layer); } const tb = _layerDocBounds(layer) || { x: 0, y: 0, w: 0, h: 0 }; let anchor = p.anchor || 'top-center'; const margin = Math.round(targetH * (Number.isFinite(Number(p.marginPct)) ? Number(p.marginPct) : 0.05)); if ((anchor === 'top-center') && state.wandMask && state.wandMask.width > 0) { try { const mw = state.wandMask.width; const mh = state.wandMask.height; const md = state.wandMask.getContext('2d').getImageData(0, 0, mw, mh).data; const subj = _maskAlphaBounds(md, mw, mh, 8); const titleTop = baseY + margin; if (subj && subj.h > 0 && titleTop + tb.h > subj.y) anchor = 'bottom-center'; } catch (_) {} } let nx; let ny; if (anchor === 'center') { nx = Math.round(baseX + (targetW - tb.w) / 2); ny = Math.round(baseY + (targetH - tb.h) / 2); } else if (anchor === 'bottom-center') { nx = Math.round(baseX + (targetW - tb.w) / 2); ny = Math.round(baseY + targetH - tb.h - margin); } else if (anchor === 'custom') { nx = Math.round(Number(p.x) || 0); ny = Math.round(Number(p.y) || 0); } else { nx = Math.round(baseX + (targetW - tb.w) / 2); ny = Math.round(baseY + margin); } state.layerOffsets.set(layer.id, { x: nx, y: ny }); state.activeLayerId = layer.id; state.selectedLayerIds = [layer.id]; _renderLayerPanel(); composite(); return { id: layer.id, x: nx, y: ny, size: layer.text ? layer.text.size : null }; } },
          'history.undo': { description: 'Undo one step.', run: () => { undo(); return true; } },
          'history.redo': { description: 'Redo one step.', run: () => { redo(); return true; } },
          'history.mark': { description: 'Return the current undo-stack length (use before a batch).', run: () => (state.undoStack ? state.undoStack.length : 0) },
          'history.collapse': { description: 'Collapse all undo entries added since a mark into one labelled step.', run: (p) => { const stack = state.undoStack || []; const mark = Math.max(0, Math.min(stack.length, Number(p.mark) || 0)); const added = stack.length - mark; if (added <= 0) return 0; const last = stack[stack.length - 1]; if (last && p.label) last._label = p.label; if (added > 1) stack.splice(mark, added - 1); try { _refreshHistoryPanelIfOpen(); } catch (_) {} return 1; } },
          'history.snapshot': { description: 'Create a named snapshot {label} of the current document state.', run: (p = {}) => _takeHistorySnapshot(p && p.label) },
          'history.snapshots': { description: 'List the named snapshots as {id,label,ts}.', run: () => _listHistorySnapshots() },
          'history.restoreSnapshot': { description: 'Restore a named snapshot {id}.', run: (p = {}) => { if (!p || !p.id) throw new Error('id required'); return _restoreHistorySnapshot(p.id); } },
          'history.deleteSnapshot': { description: 'Delete a named snapshot {id}.', run: (p = {}) => { if (!p || !p.id) throw new Error('id required'); return _deleteHistorySnapshot(p.id); } },
          'panels.list': { description: 'List every sidebar panel with its visibility.', run: () => panelVisibility.list() },
          'panels.setVisible': { description: 'Show or hide a sidebar panel {id,visible}.', run: (p = {}) => { if (!p.id) throw new Error('id required'); panelVisibility.setVisible(p.id, p.visible !== false); return panelVisibility.list(); } },
          'panels.toggle': { description: 'Toggle a sidebar panel {id}.', run: (p = {}) => { if (!p.id) throw new Error('id required'); panelVisibility.toggle(p.id); return panelVisibility.list(); } },
          'panels.showAll': { description: 'Show every sidebar panel.', run: () => { panelVisibility.showAll(); return panelVisibility.list(); } },
          'panels.hideAll': { description: 'Hide every sidebar panel.', run: () => { panelVisibility.hideAll(); return panelVisibility.list(); } },
          'panels.reset': { description: 'Reset panel visibility to the default layout.', run: () => { panelVisibility.reset(); return panelVisibility.list(); } },
          'patch.apply': { description: 'Patch the current selection: replace its content with the same-shaped source region shifted by {dx,dy} pixels, feathered at the seam (Photoshop Patch tool).', run: (p = {}) => _applyPatchOffset(Math.round(Number(p.dx) || 0), Math.round(Number(p.dy) || 0)) },
          'edit.contentAwareMove': { description: 'Content-Aware Move: move the current selection content by {dx,dy} pixels and diffusion-fill the hole it leaves behind.', run: (p = {}) => _applyContentAwareMove(Math.round(Number(p.dx) || 0), Math.round(Number(p.dy) || 0)) },
          'run_editor_script': { description: 'Run a validated batch of control ops in order, stopping at the first failure. {steps:[{op,params}]}. Each op is validated against the control catalog.', run: async (p) => { const steps = (p && Array.isArray(p.steps)) ? p.steps : []; if (!steps.length) throw new Error('steps required'); const results = []; for (const step of steps) { const op = step && step.op; if (!op || !control.describe(op)) throw new Error(`unknown editor op: ${op}`); const r = await control.invoke(op, step.params || {}); results.push({ op, ok: r.ok, result: r.result, error: r.error }); if (!r.ok) throw new Error(`${op}: ${r.error}`); } return results; } },
          'document.list': { description: 'List the documents open in this editor session (each with id/name/width/height/active).', run: () => { const entry = _activeDocEntry(); return { active: entry.id, documents: _openDocuments.map((d) => ({ id: d.id, name: d.name, width: d.width, height: d.height, active: d.id === entry.id })) }; } },
          'actions.batchDocuments': { description: 'Run a saved Action ({name}, or explicit {steps}) over every open document, optionally exporting each ({export:true}). Returns one result per document. Each document is isolated: a failure on one does not stop the rest.', run: async (p = {}) => { const name = String(p.name || '').trim(); let steps = Array.isArray(p.steps) ? p.steps.slice() : null; if (!steps) { try { steps = (JSON.parse(localStorage.getItem('ge-actions') || '{}')[name]) || null; } catch (_) { steps = null; } } if (!steps || !steps.length) throw new Error('unknown or empty action: ' + (name || '(none)')); const selectors = Object.fromEntries(ACTION_COMMANDS.map(([id, , sel]) => [id, sel])); const invoke = (op, params) => window.geEditorControl.invoke(op, params || {}); try { _syncActiveDocument(); } catch (_) {} return runBatchOverDocuments({ documents: _openDocuments.map((d) => ({ id: d.id, name: d.name })), runOne: async (doc) => { await invoke('document.switch', { id: doc.id }); for (const step of steps) { const sel = selectors[step]; if (!sel) continue; document.querySelector(sel)?.click(); await new Promise((r) => setTimeout(r, 60)); } if (p.export) { const r = await invoke('export.png', {}); return (r && r.result) ? r.result.dataUrl : null; } return null; } }); } },
          'document.duplicate': { description: 'Duplicate the current document and switch to the copy {name}.', run: async (p = {}) => { const cur = _syncActiveDocument(); if (!cur || !cur.doc) throw new Error('no document'); const copy = JSON.parse(JSON.stringify(cur.doc)); const id = 'doc-' + (++_activeDocumentSeq); const name = String(p.name || ((cur.name || 'Untitled') + ' copy')); _openDocuments.push({ id, name, width: cur.width, height: cur.height, doc: copy }); await _restoreDraft(copy); state.documentId = id; state.draftName = name; return { id, name }; } },
          'document.create': { description: 'Create and switch to a new blank document {width,height,name}.', run: async (p = {}) => { const w = Math.max(1, Math.round(Number(p.width) || 1024)); const h = Math.max(1, Math.round(Number(p.height) || 1024)); const name = String(p.name || 'Untitled'); _syncActiveDocument(); const id = 'doc-' + (++_activeDocumentSeq); _openDocuments.push({ id, name, width: w, height: h, doc: null }); await openEditor(null, null, { w, h }, name); state.documentId = id; return { id, name, width: w, height: h }; } },
          'document.switch': { description: 'Switch to an open document by id {id}.', run: async (p = {}) => { const id = String(p.id || ''); const entry = _openDocuments.find((d) => d.id === id); if (!entry) throw new Error('unknown document: ' + id); if (!entry.doc) throw new Error('document has no saved content'); _syncActiveDocument(); await _restoreDraft(entry.doc); state.documentId = id; state.draftName = entry.name; return { id: entry.id, name: entry.name }; } },
          'document.openPsd': { description: 'Open a PSD (base64 data URL) as a new document {dataUrl|base64,name}; restores PSD layers when present, else the flattened composite.', run: async (p = {}) => { const b64 = String(p.dataUrl || p.base64 || '').replace(/^data:[^,]*,/, ''); if (!b64) throw new Error('dataUrl required'); const bin = atob(b64); const bytes = new Uint8Array(bin.length); for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i); const name = String(p.name || 'Imported PSD'); let decoded = null; try { decoded = _decodeLayeredPsd(bytes.buffer); } catch (_) { decoded = null; } if (decoded && Array.isArray(decoded.layers) && decoded.layers.length) { const w = decoded.width, h = decoded.height; const records = decoded.layers.map((L, i) => { const c = document.createElement('canvas'); c.width = Math.max(1, L.width | 0); c.height = Math.max(1, L.height | 0); c.getContext('2d').putImageData(new ImageData(new Uint8ClampedArray(L.data), c.width, c.height), 0, 0); return { id: 'layer-' + (i + 1), name: String(L.name || ('Layer ' + (i + 1))), canvasW: c.width, canvasH: c.height, offset: { x: L.x | 0, y: L.y | 0 }, dataUrl: c.toDataURL('image/png'), visible: L.visible !== false, opacity: typeof L.opacity === 'number' ? L.opacity : 1 }; }); _syncActiveDocument(); const id = 'doc-' + (++_activeDocumentSeq); _openDocuments.push({ id, name, width: w, height: h, doc: null }); await _restoreDraft({ imgWidth: w, imgHeight: h, colorMode: 'rgb', bitDepth: 8, activeLayerId: records[records.length - 1].id, layers: records, groups: [], savedSelections: [], view: {} }); state.documentId = id; state.draftName = name; _syncActiveDocument(); return { id, name, width: w, height: h, layerCount: records.length, layerNames: records.map((r) => r.name) }; } const parsed = _parsePsd(bytes.buffer); if (!parsed || !parsed.canvas) throw new Error('could not parse PSD'); const w = parsed.canvas.width, h = parsed.canvas.height; _syncActiveDocument(); const id = 'doc-' + (++_activeDocumentSeq); _openDocuments.push({ id, name, width: w, height: h, doc: null }); await openEditor(parsed.canvas.toDataURL('image/png'), null, { w, h }, name); state.documentId = id; return { id, name, width: w, height: h }; } },
          'export.png': { description: 'Return the flattened document as a PNG data URL.', run: () => ({ dataUrl: exportPNG() }) },
          'export.gallery': { description: 'Save a copy of the document to the gallery.', run: async () => { await exportToGallery(); return true; } },
          'screenshot': { description: 'Return the current canvas as a PNG data URL (waits for any in-flight async composite so the frame is painted).', run: async () => {
            const deadline = Date.now() + 1500;
            while (!state.documentRenderReady && Date.now() < deadline) {
              await new Promise((resolve) => setTimeout(resolve, 16));
            }
            await new Promise((resolve) => (typeof requestAnimationFrame === 'function' ? requestAnimationFrame(() => resolve()) : resolve()));
            return { dataUrl: state.mainCanvas ? state.mainCanvas.toDataURL('image/png') : null, width: state.imgWidth, height: state.imgHeight };
          } },
        },
      });
      if (typeof window !== 'undefined') {
        window.geEditorControl = control;
        try {
          window.geEditorAI = _createNaturalLanguageEditor({ control });
        } catch (e) { console.error('[ge-editor] NL editor init failed', e); }
      }
      return control;
    },
  };
  _controlState.installEditorControl();

  return {
    syncActiveDocument: _syncActiveDocument,
    setSuppressDocSync: (suppress) => { _suppressDocSync = suppress; },
  };
}
