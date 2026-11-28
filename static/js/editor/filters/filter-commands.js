/**
 * The Filter menu command catalog for the image editor: one command per
 * live filter (zoom blur through unsharp mask), each opening the shared
 * live-preview dialog with its parameters and renderer, plus the four
 * renderers that live here rather than in effects.js (offset, box blur,
 * surface blur, glowing edges) and the edge feather/delete command used by
 * the topbar Edge popup.
 *
 * The factory takes the three coordinator functions the commands call.
 * Everything else is a pure renderer imported from the filter modules.
 *
 * @param {{
 *   _applyLiveBlur:        (opts: { title: string, label: string, params: object[], renderer: Function }) => void,
 *   _saveState:            (label: string) => void,
 *   _canMutateLayerPixels: (layer: object, action: string) => Promise<boolean>,
 * }} deps
 */
import {
  zoomBlur as _zoomBlur,
  motionBlur as _motionBlur,
} from './blur.js';
import { edgeFeather as _edgeFeather } from './edge-feather.js';
import {
  addNoise as _addNoise,
  despeckle as _despeckle,
  pixelate as _pixelate,
  crystallize as _crystallize,
  emboss as _emboss,
  findEdges as _findEdges,
  solarize as _solarize,
  twirl as _twirl,
  pinch as _pinch,
  spherize as _spherize,
  ripple as _ripple,
  clouds as _clouds,
  sharpen as _sharpen,
  sharpenEdges as _sharpenEdges,
  unsharpMask as _unsharpMask,
  customKernel as _customKernel,
  maximum as _maximum,
  minimum as _minimum,
  median as _median,
  polarCoordinates as _polarCoordinates,
  differenceClouds as _differenceClouds,
  replaceColor as _replaceColor,
  lensFlare as _lensFlare,
  fibers as _fibers,
  oilPaint as _oilPaint,
  lensCorrection as _lensCorrection,
  diffuse as _diffuse,
  oceanRipple as _oceanRipple,
  glass as _glass,
  mosaicTiles as _mosaicTiles,
  wind as _wind,
  traceContour as _traceContour,
  halftonePattern as _halftonePattern,
  reticulation as _reticulation,
  shear as _shear,
  notePaper as _notePaper,
  charcoal as _charcoal,
  chalkCharcoal as _chalkCharcoal,
  graphicPen as _graphicPen,
  photocopy as _photocopy,
  waterPaper as _waterPaper,
  sharpenMore as _sharpenMore,
  posterEdges as _posterEdges,
  cutout as _cutout,
  inkOutlines as _inkOutlines,
  stainedGlass as _stainedGlass,
  grain as _grain,
  texturizer as _texturizer,
  patchwork as _patchwork,
  craquelure as _craquelure,
  crosshatch as _crosshatch,
} from './effects.js';
import { boxBlurRGB as _boxBlurRGB } from '../retouch.js';

export function createFilterCommands({ _applyLiveBlur, _saveState, _canMutateLayerPixels }) {
  function _applyZoomBlur() {
    _applyLiveBlur({
      title: 'Zoom Blur',
      label: 'Zoom Blur',
      params: [{ key: 'strength', label: 'Strength', min: 1, max: 50, step: 1, value: 15 }],
      renderer: _zoomBlur,
    });
  }

  function _applyMotionBlur() {
    _applyLiveBlur({
      title: 'Motion Blur',
      label: 'Motion Blur',
      params: [
        { key: 'length', label: 'Length', min: 1, max: 200, step: 1, value: 20, suffix: 'px' },
        { key: 'angle', label: 'Angle', min: -180, max: 180, step: 1, value: 0, suffix: '°' },
      ],
      renderer: _motionBlur,
    });
  }

  function _applyNoise() {
    _applyLiveBlur({
      title: 'Add Noise',
      label: 'Add Noise',
      params: [
        { key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 20, suffix: '%' },
        { key: 'monochrome', label: 'Monochromatic', min: 0, max: 1, step: 1, value: 1 },
      ],
      renderer: _addNoise,
    });
  }

  function _applyDespeckle() {
    _applyLiveBlur({
      title: 'Despeckle',
      label: 'Despeckle',
      params: [{ key: 'passes', label: 'Passes', min: 1, max: 3, step: 1, value: 1 }],
      renderer: _despeckle,
    });
  }

  function _applyPixelate() {
    _applyLiveBlur({
      title: 'Pixelate',
      label: 'Pixelate',
      params: [{ key: 'size', label: 'Cell size', min: 2, max: 64, step: 1, value: 12, suffix: 'px' }],
      renderer: _pixelate,
    });
  }

  function _applyCrystallize() {
    _applyLiveBlur({
      title: 'Crystallize',
      label: 'Crystallize',
      params: [{ key: 'size', label: 'Cell size', min: 2, max: 64, step: 1, value: 16, suffix: 'px' }],
      renderer: _crystallize,
    });
  }

  function _applyEmboss() {
    _applyLiveBlur({
      title: 'Emboss',
      label: 'Emboss',
      params: [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 100, suffix: '%' }],
      renderer: _emboss,
    });
  }

  function _applyFindEdges() {
    _applyLiveBlur({
      title: 'Find Edges',
      label: 'Find Edges',
      params: [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 100, suffix: '%' }],
      renderer: _findEdges,
    });
  }

  function _offset(snap, v, dst) {
    const w = snap.width, h = snap.height;
    const ox = ((Math.round(Number(v.dx) || 0) % w) + w) % w;
    const oy = ((Math.round(Number(v.dy) || 0) % h) + h) % h;
    dst.clearRect(0, 0, w, h);
    dst.drawImage(snap, ox, oy);
    dst.drawImage(snap, ox - w, oy);
    dst.drawImage(snap, ox, oy - h);
    dst.drawImage(snap, ox - w, oy - h);
  }

  function _applyOffset() {
    _applyLiveBlur({
      title: 'Offset',
      label: 'Offset',
      params: [
        { key: 'dx', label: 'Horizontal', min: -1000, max: 1000, step: 1, value: 100, suffix: 'px' },
        { key: 'dy', label: 'Vertical', min: -1000, max: 1000, step: 1, value: 100, suffix: 'px' },
      ],
      renderer: _offset,
    });
  }

  // Box blur — a straight averaged blur. Reuses the pure separable
  // `boxBlurRGB` helper from the retouch module instead of a canvas
  // filter so edges are clamped (no transparent halo).
  function _boxBlur(snap, v, dst) {
    const w = snap.width, h = snap.height;
    const src = snap.getContext('2d').getImageData(0, 0, w, h);
    const radius = Math.max(0, Math.round(Number(v.radius) || 0));
    const out = _boxBlurRGB(src.data, w, h, radius);
    dst.putImageData(new ImageData(out, w, h), 0, 0);
  }

  function _applyBoxBlur() {
    _applyLiveBlur({
      title: 'Box Blur',
      label: 'Box Blur',
      params: [{ key: 'radius', label: 'Radius', min: 0, max: 100, step: 1, value: 6, suffix: 'px' }],
      renderer: _boxBlur,
    });
  }

  // Surface blur — edge-preserving smoothing: blur everywhere, then blend
  // the original back in wherever the local change exceeds the threshold.
  // Reuses the same box-blur helper for the smoothing pass.
  function _surfaceBlur(snap, v, dst) {
    const w = snap.width, h = snap.height;
    const src = snap.getContext('2d').getImageData(0, 0, w, h);
    const radius = Math.max(1, Math.round(Number(v.radius) || 5));
    const threshold = Math.max(1, Number(v.threshold) || 15) * 2.55;
    const blurred = _boxBlurRGB(src.data, w, h, radius);
    const out = new Uint8ClampedArray(src.data.length);
    for (let i = 0; i < src.data.length; i += 4) {
      const diff = (Math.abs(src.data[i] - blurred[i])
        + Math.abs(src.data[i + 1] - blurred[i + 1])
        + Math.abs(src.data[i + 2] - blurred[i + 2])) / 3;
      const keep = Math.min(1, diff / threshold);
      out[i] = src.data[i] * keep + blurred[i] * (1 - keep);
      out[i + 1] = src.data[i + 1] * keep + blurred[i + 1] * (1 - keep);
      out[i + 2] = src.data[i + 2] * keep + blurred[i + 2] * (1 - keep);
      out[i + 3] = src.data[i + 3];
    }
    dst.putImageData(new ImageData(out, w, h), 0, 0);
  }

  function _applySurfaceBlur() {
    _applyLiveBlur({
      title: 'Surface Blur',
      label: 'Surface Blur',
      params: [
        { key: 'radius', label: 'Radius', min: 1, max: 50, step: 1, value: 5, suffix: 'px' },
        { key: 'threshold', label: 'Threshold', min: 1, max: 100, step: 1, value: 15, suffix: '%' },
      ],
      renderer: _surfaceBlur,
    });
  }

  // Custom — user-editable 3x3 convolution kernel (Filter > Other > Custom).
  // The kernel renderer lives in filters/effects.js and reuses `convolve`.
  function _applyCustom() {
    _applyLiveBlur({
      title: 'Custom',
      label: 'Custom',
      params: [
        { key: 'k0', label: 'Top left', min: -9, max: 9, step: 1, value: 0 },
        { key: 'k1', label: 'Top middle', min: -9, max: 9, step: 1, value: 0 },
        { key: 'k2', label: 'Top right', min: -9, max: 9, step: 1, value: 0 },
        { key: 'k3', label: 'Middle left', min: -9, max: 9, step: 1, value: 0 },
        { key: 'k4', label: 'Center', min: -9, max: 9, step: 1, value: 1 },
        { key: 'k5', label: 'Middle right', min: -9, max: 9, step: 1, value: 0 },
        { key: 'k6', label: 'Bottom left', min: -9, max: 9, step: 1, value: 0 },
        { key: 'k7', label: 'Bottom middle', min: -9, max: 9, step: 1, value: 0 },
        { key: 'k8', label: 'Bottom right', min: -9, max: 9, step: 1, value: 0 },
        { key: 'divisor', label: 'Scale', min: 1, max: 20, step: 1, value: 1 },
        { key: 'offset', label: 'Offset', min: -128, max: 128, step: 1, value: 0 },
      ],
      renderer: _customKernel,
    });
  }

  // Maximum — morphological dilation (Filter > Other > Maximum). Reuses the
  // live-filter dialog and a pure separable max renderer in effects.js.
  function _applyMaximum() {
    _applyLiveBlur({
      title: 'Maximum',
      label: 'Maximum',
      params: [{ key: 'radius', label: 'Radius', min: 1, max: 50, step: 1, value: 4, suffix: 'px' }],
      renderer: _maximum,
    });
  }

  // Minimum — morphological erosion (Filter > Other > Minimum).
  function _applyMinimum() {
    _applyLiveBlur({
      title: 'Minimum',
      label: 'Minimum',
      params: [{ key: 'radius', label: 'Radius', min: 1, max: 50, step: 1, value: 4, suffix: 'px' }],
      renderer: _minimum,
    });
  }

  // Median — per-channel median noise reduction (Filter > Noise > Median).
  function _applyMedian() {
    _applyLiveBlur({
      title: 'Median',
      label: 'Median',
      params: [{ key: 'radius', label: 'Radius', min: 1, max: 20, step: 1, value: 1, suffix: 'px' }],
      renderer: _median,
    });
  }

  // Polar Coordinates — rectangular/polar disc remap (Filter > Distort).
  function _applyPolarCoordinates() {
    _applyLiveBlur({
      title: 'Polar Coordinates',
      label: 'Polar Coordinates',
      params: [{ key: 'mode', label: 'Direction (0 rect, 1 polar)', min: 0, max: 1, step: 1, value: 0 }],
      renderer: _polarCoordinates,
    });
  }

  // Difference Clouds — deterministic seeded clouds blended by difference
  // (Filter > Render).
  function _applyDifferenceClouds() {
    _applyLiveBlur({
      title: 'Difference Clouds',
      label: 'Difference Clouds',
      params: [
        { key: 'scale', label: 'Scale', min: 4, max: 200, step: 1, value: 64, suffix: 'px' },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _differenceClouds,
    });
  }

  // Lens Flare — deterministic additive render flare (Filter > Render).
  function _applyLensFlare() {
    _applyLiveBlur({
      title: 'Lens Flare',
      label: 'Lens Flare',
      params: [
        { key: 'x', label: 'Flare X', min: 0, max: 100, step: 1, value: 50, suffix: '%' },
        { key: 'y', label: 'Flare Y', min: 0, max: 100, step: 1, value: 35, suffix: '%' },
        { key: 'brightness', label: 'Brightness', min: 0, max: 200, step: 1, value: 100, suffix: '%' },
        { key: 'size', label: 'Size', min: 5, max: 200, step: 1, value: 50, suffix: '%' },
      ],
      renderer: _lensFlare,
    });
  }

  // Fibers — vertically stretched seeded noise (Filter > Render).
  function _applyFibers() {
    _applyLiveBlur({
      title: 'Fibers',
      label: 'Fibers',
      params: [
        { key: 'variance', label: 'Variance', min: 1, max: 64, step: 1, value: 16 },
        { key: 'strength', label: 'Strength', min: 0, max: 100, step: 1, value: 60, suffix: '%' },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _fibers,
    });
  }

  // Oil Paint — most-common-intensity neighbourhood pass (Filter > Stylize).
  function _applyOilPaint() {
    _applyLiveBlur({
      title: 'Oil Paint',
      label: 'Oil Paint',
      params: [
        { key: 'radius', label: 'Bristle radius', min: 1, max: 8, step: 1, value: 3, suffix: 'px' },
        { key: 'levels', label: 'Intensity levels', min: 2, max: 32, step: 1, value: 8 },
      ],
      renderer: _oilPaint,
    });
  }

  // Lens Correction — barrel/pincushion remap + vignette (Filter > Distort).
  function _applyLensCorrection() {
    _applyLiveBlur({
      title: 'Lens Correction',
      label: 'Lens Correction',
      params: [
        { key: 'distortion', label: 'Distortion', min: -100, max: 100, step: 1, value: 0 },
        { key: 'vignette', label: 'Vignette', min: -100, max: 100, step: 1, value: 0, suffix: '%' },
      ],
      renderer: _lensCorrection,
    });
  }

  // Diffuse — seeded random per-pixel displacement (Filter > Stylize).
  function _applyDiffuse() {
    _applyLiveBlur({
      title: 'Diffuse',
      label: 'Diffuse',
      params: [
        { key: 'radius', label: 'Radius', min: 1, max: 50, step: 1, value: 4, suffix: 'px' },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _diffuse,
    });
  }

  // Ocean Ripple — two overlapping sine displacement waves (Filter > Distort).
  function _applyOceanRipple() {
    _applyLiveBlur({
      title: 'Ocean Ripple',
      label: 'Ocean Ripple',
      params: [
        { key: 'magnitude', label: 'Ripple magnitude', min: 1, max: 50, step: 1, value: 8, suffix: 'px' },
        { key: 'size', label: 'Ripple size', min: 4, max: 100, step: 1, value: 24, suffix: 'px' },
      ],
      renderer: _oceanRipple,
    });
  }

  // Glass — tiled value-noise displacement (Filter > Distort).
  function _applyGlass() {
    _applyLiveBlur({
      title: 'Glass',
      label: 'Glass',
      params: [
        { key: 'tile', label: 'Tile size', min: 4, max: 200, step: 1, value: 16, suffix: 'px' },
        { key: 'amount', label: 'Distortion', min: 1, max: 60, step: 1, value: 10, suffix: 'px' },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _glass,
    });
  }

  // Mosaic Tiles — mosaic cells plus darker grout lines (Filter > Pixelate).
  function _applyMosaicTiles() {
    _applyLiveBlur({
      title: 'Mosaic Tiles',
      label: 'Mosaic Tiles',
      params: [
        { key: 'size', label: 'Tile size', min: 3, max: 200, step: 1, value: 12, suffix: 'px' },
        { key: 'grout', label: 'Grout width', min: 0, max: 10, step: 1, value: 1, suffix: 'px' },
      ],
      renderer: _mosaicTiles,
    });
  }

  // Wind — directional decaying streak blur (Filter > Stylize).
  function _applyWind() {
    _applyLiveBlur({
      title: 'Wind',
      label: 'Wind',
      params: [
        { key: 'strength', label: 'Strength', min: 1, max: 64, step: 1, value: 20, suffix: 'px' },
        { key: 'angle', label: 'Direction', min: -180, max: 180, step: 1, value: 0, suffix: '°' },
      ],
      renderer: _wind,
    });
  }

  // Trace Contour — thresholded edge outline (Filter > Stylize).
  function _applyTraceContour() {
    _applyLiveBlur({
      title: 'Trace Contour',
      label: 'Trace Contour',
      params: [{ key: 'level', label: 'Level', min: 0, max: 255, step: 1, value: 128 }],
      renderer: _traceContour,
    });
  }

  // Halftone Pattern — deterministic dot screen (Filter > Sketch).
  function _applyHalftonePattern() {
    _applyLiveBlur({
      title: 'Halftone Pattern',
      label: 'Halftone Pattern',
      params: [{ key: 'size', label: 'Pattern size', min: 2, max: 64, step: 1, value: 6, suffix: 'px' }],
      renderer: _halftonePattern,
    });
  }

  // Reticulation — seeded film-grain re-quantisation (Filter > Sketch).
  function _applyReticulation() {
    _applyLiveBlur({
      title: 'Reticulation',
      label: 'Reticulation',
      params: [
        { key: 'density', label: 'Density', min: 1, max: 100, step: 1, value: 30 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _reticulation,
    });
  }

  // Shear — fixed S-curve row displacement (Filter > Distort).
  function _applyShear() {
    _applyLiveBlur({
      title: 'Shear',
      label: 'Shear',
      params: [{ key: 'amount', label: 'Shear amount', min: -200, max: 200, step: 1, value: 40, suffix: 'px' }],
      renderer: _shear,
    });
  }

  // Note Paper — embossed, grainy stock (Filter > Sketch).
  function _applyNotePaper() {
    _applyLiveBlur({
      title: 'Note Paper',
      label: 'Note Paper',
      params: [
        { key: 'relief', label: 'Relief', min: 1, max: 10, step: 1, value: 3 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _notePaper,
    });
  }

  // Charcoal — smudged inverse-luminance strokes (Filter > Sketch).
  function _applyCharcoal() {
    _applyLiveBlur({
      title: 'Charcoal',
      label: 'Charcoal',
      params: [
        { key: 'thickness', label: 'Thickness', min: 1, max: 7, step: 1, value: 2 },
        { key: 'detail', label: 'Detail', min: 0, max: 5, step: 1, value: 3 },
        { key: 'balance', label: 'Light/Dark Balance', min: 0, max: 100, step: 1, value: 50 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _charcoal,
    });
  }

  // Chalk & Charcoal — chalk in the lights, charcoal in the darks (Filter > Sketch).
  function _applyChalkCharcoal() {
    _applyLiveBlur({
      title: 'Chalk & Charcoal',
      label: 'Chalk & Charcoal',
      params: [
        { key: 'charcoal', label: 'Charcoal Area', min: 0, max: 20, step: 1, value: 6 },
        { key: 'chalk', label: 'Chalk Area', min: 0, max: 20, step: 1, value: 6 },
        { key: 'pressure', label: 'Stroke Pressure', min: 0, max: 5, step: 1, value: 1 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _chalkCharcoal,
    });
  }

  // Graphic Pen — fine directional hatching (Filter > Sketch).
  function _applyGraphicPen() {
    _applyLiveBlur({
      title: 'Graphic Pen',
      label: 'Graphic Pen',
      params: [
        { key: 'length', label: 'Stroke Length', min: 1, max: 15, step: 1, value: 6, suffix: 'px' },
        { key: 'angle', label: 'Direction', min: -180, max: 180, step: 1, value: 45, suffix: '°' },
        { key: 'balance', label: 'Light/Dark Balance', min: 0, max: 100, step: 1, value: 41 },
      ],
      renderer: _graphicPen,
    });
  }

  // Photocopy — two-tone threshold with edge detail (Filter > Sketch).
  function _applyPhotocopy() {
    _applyLiveBlur({
      title: 'Photocopy',
      label: 'Photocopy',
      params: [
        { key: 'detail', label: 'Detail', min: 1, max: 24, step: 1, value: 12 },
        { key: 'darkness', label: 'Darkness', min: 1, max: 24, step: 1, value: 12 },
      ],
      renderer: _photocopy,
    });
  }

  // Water Paper — fibrous wet-paper bleed (Filter > Sketch).
  function _applyWaterPaper() {
    _applyLiveBlur({
      title: 'Water Paper',
      label: 'Water Paper',
      params: [
        { key: 'fiber', label: 'Fiber Length', min: 3, max: 50, step: 1, value: 15, suffix: 'px' },
        { key: 'brightness', label: 'Brightness', min: 0, max: 100, step: 1, value: 60 },
        { key: 'contrast', label: 'Contrast', min: 0, max: 100, step: 1, value: 50 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _waterPaper,
    });
  }

  // Sharpen More — stronger fixed sharpen (Filter > Sharpen).
  function _applySharpenMore() {
    _applyLiveBlur({
      title: 'Sharpen More',
      label: 'Sharpen More',
      params: [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 60, suffix: '%' }],
      renderer: _sharpenMore,
    });
  }

  // Poster Edges — flat colour bands with inked outlines (Filter > Artistic).
  function _applyPosterEdges() {
    _applyLiveBlur({
      title: 'Poster Edges',
      label: 'Poster Edges',
      params: [
        { key: 'edge', label: 'Edge Intensity', min: 0, max: 10, step: 1, value: 2 },
        { key: 'levels', label: 'Posterization', min: 2, max: 16, step: 1, value: 5 },
      ],
      renderer: _posterEdges,
    });
  }

  // Cutout — flat posterised colour bands (Filter > Artistic).
  function _applyCutout() {
    _applyLiveBlur({
      title: 'Cutout',
      label: 'Cutout',
      params: [
        { key: 'levels', label: 'No. of Levels', min: 2, max: 16, step: 1, value: 5 },
      ],
      renderer: _cutout,
    });
  }

  // Ink Outlines — dark Laplacian outlines (Filter > Brush Strokes).
  function _applyInkOutlines() {
    _applyLiveBlur({
      title: 'Ink Outlines',
      label: 'Ink Outlines',
      params: [
        { key: 'dark', label: 'Dark Intensity', min: 0, max: 50, step: 1, value: 20 },
      ],
      renderer: _inkOutlines,
    });
  }

  // Stained Glass — seeded Voronoi cells with lead lines (Filter > Texture).
  function _applyStainedGlass() {
    _applyLiveBlur({
      title: 'Stained Glass',
      label: 'Stained Glass',
      params: [
        { key: 'cell', label: 'Cell Size', min: 4, max: 64, step: 1, value: 12, suffix: 'px' },
        { key: 'border', label: 'Border Thickness', min: 0, max: 8, step: 1, value: 1, suffix: 'px' },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _stainedGlass,
    });
  }

  // Grain — deterministic monochrome film grain (Filter > Texture).
  function _applyGrain() {
    _applyLiveBlur({
      title: 'Grain',
      label: 'Grain',
      params: [
        { key: 'intensity', label: 'Intensity', min: 0, max: 100, step: 1, value: 20 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _grain,
    });
  }

  // Texturizer — seeded canvas relief (Filter > Texture).
  function _applyTexturizer() {
    _applyLiveBlur({
      title: 'Texturizer',
      label: 'Texturizer',
      params: [
        { key: 'scale', label: 'Scaling', min: 2, max: 64, step: 1, value: 8, suffix: 'px' },
        { key: 'relief', label: 'Relief', min: 0, max: 50, step: 1, value: 4 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _texturizer,
    });
  }

  // Patchwork — averaged tiles with a light bevel (Filter > Texture).
  function _applyPatchwork() {
    _applyLiveBlur({
      title: 'Patchwork',
      label: 'Patchwork',
      params: [
        { key: 'size', label: 'Square Size', min: 2, max: 200, step: 1, value: 12, suffix: 'px' },
      ],
      renderer: _patchwork,
    });
  }

  // Craquelure — contour-line cracks over the image (Filter > Texture).
  function _applyCraquelure() {
    _applyLiveBlur({
      title: 'Craquelure',
      label: 'Craquelure',
      params: [
        { key: 'crack', label: 'Crack Spacing', min: 3, max: 64, step: 1, value: 10, suffix: 'px' },
        { key: 'depth', label: 'Crack Depth', min: 0, max: 10, step: 1, value: 3 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 1 },
      ],
      renderer: _craquelure,
    });
  }

  // Crosshatch — crossed diagonal ink strokes (Filter > Brush Strokes).
  function _applyCrosshatch() {
    _applyLiveBlur({
      title: 'Crosshatch',
      label: 'Crosshatch',
      params: [
        { key: 'length', label: 'Stroke Length', min: 3, max: 50, step: 1, value: 8, suffix: 'px' },
        { key: 'sharpness', label: 'Sharpness', min: 1, max: 20, step: 1, value: 6 },
        { key: 'strength', label: 'Strength', min: 0, max: 100, step: 1, value: 50 },
      ],
      renderer: _crosshatch,
    });
  }

  // Replace Color — proximity recolour (Image > Adjustments).
  function _applyReplaceColor() {
    _applyLiveBlur({
      title: 'Replace Color',
      label: 'Replace Color',
      params: [
        { key: 'from', label: 'Target colour', type: 'color', value: '#000000' },
        { key: 'to', label: 'Replacement', type: 'color', value: '#ffffff' },
        { key: 'fuzziness', label: 'Fuzziness', min: 0, max: 100, step: 1, value: 30, suffix: '%' },
        { key: 'strength', label: 'Strength', min: 0, max: 100, step: 1, value: 100, suffix: '%' },
      ],
      renderer: _replaceColor,
    });
  }

  function _glowingEdges(snap, v, dst) {
    const w = snap.width, h = snap.height;
    const edges = document.createElement('canvas');
    edges.width = w; edges.height = h;
    const ectx = edges.getContext('2d');
    _findEdges(snap, v, ectx);
    const img = ectx.getImageData(0, 0, w, h);
    const d = img.data;
    for (let i = 0; i < d.length; i += 4) {
      d[i] = 255 - d[i];
      d[i + 1] = 255 - d[i + 1];
      d[i + 2] = 255 - d[i + 2];
    }
    dst.putImageData(img, 0, 0);
  }

  function _applyGlowingEdges() {
    _applyLiveBlur({
      title: 'Glowing Edges',
      label: 'Glowing Edges',
      params: [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 100, suffix: '%' }],
      renderer: _glowingEdges,
    });
  }

  function _applySolarize() {
    _applyLiveBlur({
      title: 'Solarize',
      label: 'Solarize',
      params: [{ key: 'threshold', label: 'Threshold', min: 0, max: 255, step: 1, value: 128 }],
      renderer: _solarize,
    });
  }

  function _applyTwirl() {
    _applyLiveBlur({
      title: 'Twirl',
      label: 'Twirl',
      params: [{ key: 'angle', label: 'Angle', min: -360, max: 360, step: 1, value: 90, suffix: '°' }],
      renderer: _twirl,
    });
  }

  function _applyPinch() {
    _applyLiveBlur({
      title: 'Pinch',
      label: 'Pinch',
      params: [{ key: 'amount', label: 'Amount', min: -100, max: 100, step: 1, value: 50 }],
      renderer: _pinch,
    });
  }

  function _applySpherize() {
    _applyLiveBlur({
      title: 'Spherize',
      label: 'Spherize',
      params: [{ key: 'amount', label: 'Amount', min: -100, max: 100, step: 1, value: 50 }],
      renderer: _spherize,
    });
  }

  function _applyRipple() {
    _applyLiveBlur({
      title: 'Ripple',
      label: 'Ripple',
      params: [
        { key: 'amount', label: 'Amount', min: -100, max: 100, step: 1, value: 20, suffix: 'px' },
        { key: 'wavelength', label: 'Wavelength', min: 4, max: 100, step: 1, value: 20, suffix: 'px' },
      ],
      renderer: _ripple,
    });
  }

  function _applyClouds() {
    _applyLiveBlur({
      title: 'Clouds',
      label: 'Clouds',
      params: [
        { key: 'scale', label: 'Scale', min: 4, max: 200, step: 1, value: 48 },
        { key: 'seed', label: 'Seed', min: 1, max: 999, step: 1, value: 7 },
      ],
      renderer: _clouds,
    });
  }

  function _applySharpen() {
    _applyLiveBlur({
      title: 'Sharpen',
      label: 'Sharpen',
      params: [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 50, suffix: '%' }],
      renderer: _sharpen,
    });
  }

  function _applySharpenEdges() {
    _applyLiveBlur({
      title: 'Sharpen Edges',
      label: 'Sharpen Edges',
      params: [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 50, suffix: '%' }],
      renderer: _sharpenEdges,
    });
  }

  function _applyUnsharpMask() {
    _applyLiveBlur({
      title: 'Unsharp Mask',
      label: 'Unsharp Mask',
      params: [
        { key: 'amount', label: 'Amount', min: 0, max: 200, step: 1, value: 80, suffix: '%' },
        { key: 'radius', label: 'Radius', min: 1, max: 50, step: 1, value: 2, suffix: 'px' },
        { key: 'threshold', label: 'Threshold', min: 0, max: 128, step: 1, value: 0 },
      ],
      renderer: _unsharpMask,
    });
  }

  async function _applyEdgeFeather(layer, width, hardDelete) {
    if (!await _canMutateLayerPixels(layer, 'feathering pixels')) return false;
    _saveState(hardDelete ? 'Delete edges' : 'Feather edges');
    const w = layer.canvas.width;
    const h = layer.canvas.height;
    const imgData = layer.ctx.getImageData(0, 0, w, h);
    _edgeFeather(imgData, width, hardDelete);
    layer.ctx.putImageData(imgData, 0, 0);
    return true;
  }

  return {
    _applyZoomBlur,
    _applyMotionBlur,
    _applyNoise,
    _applyDespeckle,
    _applyPixelate,
    _applyCrystallize,
    _applyEmboss,
    _applyFindEdges,
    _applyOffset,
    _applyBoxBlur,
    _applySurfaceBlur,
    _applyCustom,
    _applyMaximum,
    _applyMinimum,
    _applyMedian,
    _applyPolarCoordinates,
    _applyDifferenceClouds,
    _applyLensFlare,
    _applyFibers,
    _applyOilPaint,
    _applyLensCorrection,
    _applyDiffuse,
    _applyOceanRipple,
    _applyGlass,
    _applyMosaicTiles,
    _applyWind,
    _applyTraceContour,
    _applyHalftonePattern,
    _applyReticulation,
    _applyShear,
    _applyNotePaper,
    _applyCharcoal,
    _applyChalkCharcoal,
    _applyGraphicPen,
    _applyPhotocopy,
    _applyWaterPaper,
    _applySharpenMore,
    _applyPosterEdges,
    _applyCutout,
    _applyInkOutlines,
    _applyStainedGlass,
    _applyGrain,
    _applyTexturizer,
    _applyPatchwork,
    _applyCraquelure,
    _applyCrosshatch,
    _applyReplaceColor,
    _applyGlowingEdges,
    _applySolarize,
    _applyTwirl,
    _applyPinch,
    _applySpherize,
    _applyRipple,
    _applyClouds,
    _applySharpen,
    _applySharpenEdges,
    _applyUnsharpMask,
    _applyEdgeFeather,
  };
}
