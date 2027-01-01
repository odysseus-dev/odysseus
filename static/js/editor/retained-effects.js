/**
 * Retained effects and layer styles of the image editor: add, edit, mask and
 * rasterize the non-destructive effects of a layer or group, the layer style
 * dialog, and the non-interactive entry the agent control API uses.
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions this code calls, and the `ui.js` module instance used
 * for toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL).
 */
import { state } from './state.js';
import {
  renderEffects as _renderEffects,
  normalizeEffect as _normalizeEffect,
  effectLabel as _effectLabel,
  effectPreset as _effectPreset,
  defaultEffectParams as _defaultEffectParams,
  EFFECT_TYPES_LIST as _effectTypesList,
} from './effects.js';
import { renderLayerWithAdjLayers as _renderLayerWithAdjLayers } from './fx/pixel-pass.js';
import { isLayerEffectivelyLocked as _isLayerEffectivelyLocked } from './layer-groups.js';
import { LAYER_STYLES, styleParams } from './layer-styles.js';

export function createRetainedEffects({
  activeLayer,
  _filterSliderPrompt,
  composite,
  _saveState,
  _renderLayerPanel,
  _selectionMaskAsDocument,
  _showCanvasLoading,
  _hideCanvasLoading,
  _schedulePersist,
  uiModule,
}) {
  async function _addRetainedGaussianBlur(presetName = null) {
    const layer = state.activeGroupId
      ? (state.layerGroups || []).find(group => group.id === state.activeGroupId)
      : activeLayer();
    if (!layer || layer.kind === 'adjustment') {
      uiModule?.showToast?.('Select an image layer or group first');
      return;
    }
    const preset = _effectPreset(presetName);
    const initial = [{ key: 'radius', label: 'Radius', min: 0, max: 100, step: 1, value: preset?.type === 'gaussian-blur' ? preset.params.radius : 6, suffix: 'px' }];
    const result = await _filterSliderPrompt(
      'Retained Gaussian Blur',
      initial,
      values => {
        layer._effectPreview = { type: 'gaussian-blur', params: values, opacity: 1, visible: true };
        composite();
      },
    );
    layer._effectPreview = null;
    composite();
    if (!result) return;
    _saveState('Add retained Gaussian Blur');
    if (!Array.isArray(layer.effects)) layer.effects = [];
    layer.effects.push(_normalizeEffect({ type: 'gaussian-blur', params: result }));
    _schedulePersist();
    _renderLayerPanel();
    composite();
    uiModule?.showToast?.('Retained Gaussian Blur added');
  }

  // Drop shadows are stored as x/y offsets, but people describe them with a
  // direction and a distance; convert at the dialog boundary so the renderer
  // keeps its simple offsets.
  function _shadowAngleDistance(params = {}) {
    const x = Number(params.x) || 0;
    const y = Number(params.y) || 0;
    return {
      distance: Math.round(Math.hypot(x, y)),
      angle: Math.round((Math.atan2(-y, x) * 180) / Math.PI),
    };
  }
  function _shadowOffsets(values = {}) {
    const radians = ((Number(values.angle) || 0) * Math.PI) / 180;
    const distance = Number(values.distance) || 0;
    return {
      x: Math.round(Math.cos(radians) * distance),
      y: Math.round(-Math.sin(radians) * distance),
      inside: Number(values.inside) === 1,
    };
  }

  async function _addRetainedEffect(type, presetName = null) {
    if (type === 'gaussian-blur') return _addRetainedGaussianBlur(presetName);
    const layer = state.activeGroupId
      ? (state.layerGroups || []).find(group => group.id === state.activeGroupId)
      : activeLayer();
    if (!layer || layer.kind === 'adjustment') {
      uiModule?.showToast?.('Select an image layer or group first');
      return;
    }
    if (LAYER_STYLES[type]) return _configureLayerStyle(layer, type);
    if (type === 'motion-blur' || type === 'zoom-blur' || type === 'pixelate') {
      const controls = type === 'motion-blur'
        ? [
          { key: 'distance', label: 'Distance', min: 0, max: 200, step: 1, value: 20, suffix: 'px' },
          { key: 'angle', label: 'Angle', min: -180, max: 180, step: 1, value: 0, suffix: '\u00b0' },
        ]
        : type === 'zoom-blur'
          ? [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 40, suffix: '%' }]
          : [{ key: 'size', label: 'Cell size', min: 1, max: 200, step: 1, value: 8, suffix: 'px' }];
      const toParams = (values) => type === 'motion-blur'
        ? { distance: values.distance, angle: values.angle }
        : type === 'zoom-blur'
          ? { amount: values.amount }
          : { size: values.size };
      const label = type === 'motion-blur' ? 'Motion Blur' : type === 'zoom-blur' ? 'Zoom Blur' : 'Pixelate';
      const result = await _filterSliderPrompt('Retained ' + label, controls, (values) => {
        layer._effectPreview = { type, opacity: 1, visible: true, params: toParams(values) };
        composite();
      });
      layer._effectPreview = null;
      composite();
      if (!result) return;
      _saveState('Add retained ' + label);
      if (!Array.isArray(layer.effects)) layer.effects = [];
      layer.effects.push(_normalizeEffect({ type, params: toParams(result) }));
      _schedulePersist();
      _renderLayerPanel();
      composite();
      uiModule?.showToast?.(`${label} added`);
      return;
    }
    const initial = type === 'color-overlay'
      ? [
        { key: 'color', label: 'Color', type: 'color', value: '#ffffff' },
        { key: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, value: 20, suffix: '%' },
      ]
      : type === 'sharpen'
        ? [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: 50, suffix: '%' }]
      : type === 'stroke'
        ? [
          { key: 'color', label: 'Color', type: 'color', value: '#ffffff' },
          { key: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, value: 100, suffix: '%' },
          { key: 'width', label: 'Width', min: 0, max: 100, step: 1, value: 3, suffix: 'px' },
        ]
      : [
        { key: 'color', label: 'Color', type: 'color', value: '#000000' },
        { key: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, value: 45, suffix: '%' },
        { key: 'blur', label: 'Blur', min: 0, max: 100, step: 1, value: 12, suffix: 'px' },
        { key: 'inside', label: 'Position', type: 'select', value: 0, options: [{ value: 0, label: 'Outside' }, { value: 1, label: 'Inside' }] },
        { key: 'distance', label: 'Distance', min: 0, max: 200, step: 1, value: _shadowAngleDistance({ x: 4, y: 6 }).distance, suffix: 'px' },
        { key: 'angle', label: 'Direction', min: -180, max: 180, step: 1, value: _shadowAngleDistance({ x: 4, y: 6 }).angle, suffix: '\u00b0' },
      ];
    const preset = _effectPreset(presetName);
    if (preset?.type === type) {
      const presetValues = type === 'drop-shadow'
        ? { ...preset.params, ..._shadowAngleDistance(preset.params) }
        : preset.params;
      for (const control of initial) {
        const value = presetValues[control.key];
        if (value == null) continue;
        control.value = control.type === 'color' ? value : Number(value) * (control.suffix === '%' ? 100 : 1);
      }
    }
    const result = await _filterSliderPrompt(
      type === 'color-overlay' ? 'Retained Color Overlay' : type === 'sharpen' ? 'Retained Sharpen' : type === 'stroke' ? 'Retained Stroke' : 'Retained Drop Shadow',
      initial,
      values => {
        layer._effectPreview = {
          type,
          opacity: 1,
          visible: true,
          params: type === 'sharpen'
            ? { amount: values.amount / 100 }
            : type === 'color-overlay'
            ? { color: values.color, opacity: values.opacity / 100, blendMode: 'source-atop' }
            : type === 'stroke'
              ? { color: values.color, opacity: values.opacity / 100, width: values.width }
              : { color: values.color, opacity: values.opacity / 100, blur: values.blur, ..._shadowOffsets(values) },
        };
        composite();
      },
    );
    layer._effectPreview = null;
    composite();
    if (!result) return;
    _saveState(`Add retained ${type === 'color-overlay' ? 'Color Overlay' : 'Drop Shadow'}`);
    if (!Array.isArray(layer.effects)) layer.effects = [];
    layer.effects.push(_normalizeEffect({
      type,
      params: type === 'sharpen'
        ? { amount: result.amount / 100 }
        : type === 'color-overlay'
        ? { color: result.color, opacity: result.opacity / 100, blendMode: 'source-atop' }
        : type === 'stroke'
          ? { color: result.color, opacity: result.opacity / 100, width: result.width }
          : { color: result.color, opacity: result.opacity / 100, blur: result.blur, ..._shadowOffsets(result) },
    }));
    _schedulePersist();
    _renderLayerPanel();
    composite();
    uiModule?.showToast?.(`${type === 'color-overlay' ? 'Color Overlay' : 'Drop Shadow'} added`);
  }

  async function _configureLayerStyle(layer, type, existing = null) {
    if (_isLayerEffectivelyLocked(state, layer)) { uiModule?.showToast('Unlock the layer first'); return; }
    const session = state.editorSessionToken;
    const initial = styleParams(type, existing?.params);
    const controls = LAYER_STYLES[type].controls.map(control => ({ ...control, value: initial[control.key] }));
    const result = await _filterSliderPrompt(LAYER_STYLES[type].label, controls, values => {
      layer._effectPreview = { ...existing, type, visible: true, opacity: existing?.opacity ?? 1, params: styleParams(type, values) };
      composite();
    });
    layer._effectPreview = null;
    composite();
    if (!result || session !== state.editorSessionToken || !state.editorOpen ||
        !(state.layers.includes(layer) || state.layerGroups?.includes(layer))) return;
    _saveState(`${existing ? 'Edit' : 'Add'} ${LAYER_STYLES[type].label}`);
    if (existing) existing.params = styleParams(type, result);
    else {
      layer.effects ||= [];
      layer.effects.push(_normalizeEffect({ type, params: styleParams(type, result) }));
    }
    _schedulePersist(); _renderLayerPanel(); composite();
  }

  // Non-interactive layer-style application for the agent control API: applies a
  // LAYER_STYLES entry (drop-shadow, stroke, outer-glow, gradient-overlay, ...)
  // with the supplied params merged over the type defaults.
  function _applyLayerStyleNonInteractive(layer, type, params = {}) {
    const isLayerStyle = !!LAYER_STYLES[type];
    const isEffect = !isLayerStyle && _effectTypesList.includes(type);
    if (!isLayerStyle && !isEffect) throw new Error(`unknown layer style: ${type}`);
    if (!layer || layer.kind === 'adjustment') throw new Error('select an image layer or group');
    if (!Array.isArray(layer.effects)) layer.effects = [];
    const merged = isLayerStyle ? styleParams(type, params) : _mergeEffectParams(type, params);
    const normalized = _normalizeEffect({ type, params: merged });
    layer.effects.push(normalized);
    return type;
  }

  // Merge agent-supplied params over the effect-type defaults, tolerating common
  // model aliases (size/radius -> blur, offsetX/dx -> x, offsetY/dy -> y) and an
  // opacity given either 0..1 or 0..100.
  function _mergeEffectParams(type, params) {
    const defaults = _defaultEffectParams(type) || {};
    const out = { ...defaults };
    if (params && typeof params === 'object') {
      for (const [key, value] of Object.entries(params)) {
        if (value == null) continue;
        if (key in defaults) out[key] = value;
        else if (key === 'size' || key === 'radius') out.blur = value;
        else if (key === 'offsetX' || key === 'dx') out.x = value;
        else if (key === 'offsetY' || key === 'dy') out.y = value;
      }
    }
    if (typeof out.opacity === 'number' && out.opacity > 1) out.opacity = out.opacity / 100;
    return out;
  }

  async function _editRetainedGradient(layer, effect) {
    const params = effect.params || {};
    const stops = Array.isArray(params.stops) && params.stops.length >= 2
      ? params.stops
      : [{ position: 0, color: '#e06c75', alpha: 1 }, { position: 100, color: '#ffffff', alpha: 1 }];
    const start = stops[0];
    const end = stops[stops.length - 1];
    const initial = [
      { key: 'start', label: 'Start', type: 'color', value: start.color },
      { key: 'end', label: 'End', type: 'color', value: end.color },
      { key: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, value: Math.round((Number(params.opacity) || 0) * 100), suffix: '%' },
      { key: 'x1', label: 'Start X', min: -2000000, max: 2000000, step: 1, value: Number(params.x1) || 0, suffix: 'px' },
      { key: 'y1', label: 'Start Y', min: -2000000, max: 2000000, step: 1, value: Number(params.y1) || 0, suffix: 'px' },
      { key: 'x2', label: 'End X', min: -2000000, max: 2000000, step: 1, value: Number(params.x2) || 0, suffix: 'px' },
      { key: 'y2', label: 'End Y', min: -2000000, max: 2000000, step: 1, value: Number(params.y2) || 0, suffix: 'px' },
    ];
    stops.slice(1, -1).forEach((stop, index) => {
      initial.push(
        { key: `stopColor${index}`, label: `Stop ${index + 2}`, type: 'color', value: stop.color },
        { key: `stopPosition${index}`, label: `Stop ${index + 2} position`, min: 1, max: 99, step: 1, value: Number(stop.position) || 50, suffix: '%' },
      );
    });
    const buildParams = values => ({
      x1: values.x1, y1: values.y1, x2: values.x2, y2: values.y2,
      opacity: values.opacity / 100,
      stops: stops.map((stop, index) => ({
        ...stop,
        color: index === 0 ? values.start
          : index === stops.length - 1 ? values.end
            : values[`stopColor${index - 1}`] || stop.color,
        position: index === 0 ? 0
          : index === stops.length - 1 ? 100
            : Number(values[`stopPosition${index - 1}`]) || stop.position,
      })),
    });
    const result = await _filterSliderPrompt('Edit Gradient', initial, values => {
      layer._effectPreview = { ...effect, params: buildParams(values) };
      composite();
    });
    layer._effectPreview = null;
    composite();
    if (!result) return;
    _saveState('Edit Gradient');
    effect.params = buildParams(result);
    composite();
    _schedulePersist();
    _renderLayerPanel();
    uiModule?.showToast?.('Gradient updated');
  }

  async function _editRetainedEffect(layer, effect) {
    if (!layer || !effect) return;
    const type = effect.type;
    if (LAYER_STYLES[type]) return _configureLayerStyle(layer, type, effect);
    if (type === 'linear-gradient' || type === 'radial-gradient') return _editRetainedGradient(layer, effect);
    const p = effect.params || {};
    if (type === 'motion-blur' || type === 'zoom-blur' || type === 'pixelate') {
      const controls = type === 'motion-blur'
        ? [
          { key: 'distance', label: 'Distance', min: 0, max: 200, step: 1, value: Number(p.distance) || 0, suffix: 'px' },
          { key: 'angle', label: 'Angle', min: -180, max: 180, step: 1, value: Number(p.angle) || 0, suffix: '\u00b0' },
        ]
        : type === 'zoom-blur'
          ? [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: Number(p.amount) || 0, suffix: '%' }]
          : [{ key: 'size', label: 'Cell size', min: 1, max: 200, step: 1, value: Number(p.size) || 8, suffix: 'px' }];
      const toParams = (values) => type === 'motion-blur'
        ? { distance: values.distance, angle: values.angle }
        : type === 'zoom-blur'
          ? { amount: values.amount }
          : { size: values.size };
      const label = type === 'motion-blur' ? 'Motion Blur' : type === 'zoom-blur' ? 'Zoom Blur' : 'Pixelate';
      const result = await _filterSliderPrompt('Edit ' + label, controls, (values) => {
        layer._effectPreview = { ...effect, params: toParams(values) };
        composite();
      });
      layer._effectPreview = null;
      composite();
      if (!result) return;
      _saveState('Edit ' + label);
      effect.params = toParams(result);
      composite();
      _schedulePersist();
      return;
    }
    const initial = type === 'gaussian-blur'
      ? [{ key: 'radius', label: 'Radius', min: 0, max: 100, step: 1, value: Number(p.radius) || 0, suffix: 'px' }]
      : type === 'sharpen'
        ? [{ key: 'amount', label: 'Amount', min: 0, max: 100, step: 1, value: Math.round((Number(p.amount) || 0) * 100), suffix: '%' }]
      : type === 'color-overlay'
        ? [
          { key: 'color', label: 'Color', type: 'color', value: p.color || '#ffffff' },
          { key: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, value: Math.round((Number(p.opacity) || 0) * 100), suffix: '%' },
        ]
        : type === 'stroke'
          ? [
            { key: 'color', label: 'Color', type: 'color', value: p.color || '#ffffff' },
            { key: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, value: Math.round((Number(p.opacity) || 0) * 100), suffix: '%' },
            { key: 'width', label: 'Width', min: 0, max: 100, step: 1, value: Number(p.width) || 0, suffix: 'px' },
          ]
        : [
          { key: 'color', label: 'Color', type: 'color', value: p.color || '#000000' },
          { key: 'opacity', label: 'Opacity', min: 0, max: 100, step: 1, value: Math.round((Number(p.opacity) || 0) * 100), suffix: '%' },
          { key: 'blur', label: 'Blur', min: 0, max: 100, step: 1, value: Number(p.blur) || 0, suffix: 'px' },
          { key: 'inside', label: 'Position', type: 'select', value: p.inside ? 1 : 0, options: [{ value: 0, label: 'Outside' }, { value: 1, label: 'Inside' }] },
          { key: 'distance', label: 'Distance', min: 0, max: 200, step: 1, value: _shadowAngleDistance(p).distance, suffix: 'px' },
          { key: 'angle', label: 'Direction', min: -180, max: 180, step: 1, value: _shadowAngleDistance(p).angle, suffix: '\u00b0' },
        ];
    const preview = values => {
      const params = type === 'gaussian-blur'
        ? { radius: values.radius }
        : type === 'sharpen'
          ? { amount: values.amount / 100 }
        : type === 'color-overlay'
          ? { color: values.color, opacity: values.opacity / 100, blendMode: p.blendMode || 'source-atop' }
          : type === 'stroke'
            ? { color: values.color, opacity: values.opacity / 100, width: values.width }
          : { color: values.color, opacity: values.opacity / 100, blur: values.blur, ..._shadowOffsets(values) };
      layer._effectPreview = { ...effect, params };
      composite();
    };
    const result = await _filterSliderPrompt(`Edit ${_effectLabel(type)}`, initial, preview);
    layer._effectPreview = null;
    composite();
    if (!result) return;
    _saveState(`Edit ${_effectLabel(type)}`);
    effect.params = type === 'gaussian-blur'
      ? { radius: result.radius }
      : type === 'sharpen'
        ? { amount: result.amount / 100 }
      : type === 'color-overlay'
        ? { color: result.color, opacity: result.opacity / 100, blendMode: p.blendMode || 'source-atop' }
        : type === 'stroke'
          ? { color: result.color, opacity: result.opacity / 100, width: result.width }
        : { color: result.color, opacity: result.opacity / 100, blur: result.blur, ..._shadowOffsets(result) };
    composite();
    _schedulePersist();
    _renderLayerPanel();
    uiModule?.showToast?.(`${_effectLabel(type)} updated`);
  }

  function _addEffectMask(layer, effect) {
    if (!layer || !effect) return;
    const selection = _selectionMaskAsDocument({ materializeLasso: true });
    if (!selection) {
      uiModule?.showToast?.('Create a selection before adding an effect mask');
      return;
    }
    const layerOffset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const canvas = document.createElement('canvas');
    canvas.width = layer.canvas.width;
    canvas.height = layer.canvas.height;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(selection, -layerOffset.x, -layerOffset.y, state.imgWidth, state.imgHeight);
    _saveState(`Add mask to ${_effectLabel(effect.type)}`);
    effect.mask = {
      id: `effect-mask-${state.nextLayerId++}`,
      name: 'Effect Mask',
      visible: true,
      canvas,
      ctx,
      canvasW: canvas.width,
      canvasH: canvas.height,
    };
    _schedulePersist();
    composite();
    _renderLayerPanel();
    uiModule?.showToast?.(`${_effectLabel(effect.type)} mask added from selection`);
  }

  async function _rasterizeEffects(layer) {
    if (!layer || layer.kind === 'adjustment' || !Array.isArray(layer.effects) || !layer.effects.length) return;
    const base = _renderLayerWithAdjLayers(layer);
    _showCanvasLoading('Rasterizing effects…');
    let baked;
    try {
      // Rasterization must use the same renderer as export/composite. The
      // worker path can apply browser color/shadow operations slightly
      // differently, which makes a visually identical bake fail fidelity
      // checks and surprises users when they commit an effect.
      baked = _renderEffects(base, layer.effects);
    } catch (error) {
      _hideCanvasLoading();
      uiModule?.showToast?.(`Could not rasterize effects: ${error.message || error}`);
      return;
    }
    _hideCanvasLoading();
    _saveState(`Rasterize effects on "${layer.name}"`);
    layer.ctx.clearRect(0, 0, layer.canvas.width, layer.canvas.height);
    layer.ctx.drawImage(baked, 0, 0, layer.canvas.width, layer.canvas.height);
    layer.kind = 'raster';
    layer.text = null;
    layer.shape = null;
    layer.placed = null;
    layer.effects = [];
    layer._effectPreview = null;
    layer._adjFinalKey = null;
    composite();
    _schedulePersist();
    _renderLayerPanel();
    uiModule?.showToast?.('Effects rasterized');
  }

  return {
    addRetainedGaussianBlur: _addRetainedGaussianBlur,
    addRetainedEffect: _addRetainedEffect,
    applyLayerStyleNonInteractive: _applyLayerStyleNonInteractive,
    editRetainedEffect: _editRetainedEffect,
    addEffectMask: _addEffectMask,
    rasterizeEffects: _rasterizeEffects,
  };
}
