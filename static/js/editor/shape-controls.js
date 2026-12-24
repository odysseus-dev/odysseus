/**
 * Shape layers of the image editor: the Shape options section, re-rendering, and
 * drawing a new shape by dragging.
 *
 * The readers and the control sync only touch the shared `state` store and the
 * DOM. The factory takes the coordinator functions the rest calls, and the
 * `ui.js` module instance used for toasts (passed in so this module does not
 * import ui.js under a second cache-busting URL). The shape being dragged is
 * private here; the key guards and the draw dispatch read whether there is one
 * through `hasShapeDraft`.
 */
import { state } from './state.js';
import { canvasCoords as _canvasCoords } from './canvas-coords.js';
import { createLayer, activeLayer } from './layer-model.js';
import {
  normalizeGradientStops as _normalizeGradientStops,
  normalizeShapeData as _normalizeShapeData,
  rasterizeShapeLayer as _rasterizeShapeLayer,
  renderShapeLayer as _renderShapeLayer,
} from './shape-layer.js';

function _activeShapeLayer() {
  const layer = activeLayer();
  return layer?.kind === 'shape' && layer.shape ? layer : null;
}

function _syncShapeControls() {
  const section = document.getElementById('ge-shape-section');
  if (!section) return;
  const layer = _activeShapeLayer();
  const shape = _normalizeShapeData(layer?.shape || {
    type: section.querySelector('[data-shape-type].active')?.dataset.shapeType,
    fillColor: state.color,
  });
  section.classList.toggle('has-shape-layer', !!layer);
  const setValue = (id, value) => {
    const input = document.getElementById(id);
    if (input && document.activeElement !== input) input.value = String(value);
  };
  setValue('ge-shape-fill', shape.fillColor);
  setValue('ge-shape-fill-type', shape.fillType);
  setValue('ge-shape-gradient-start', shape.gradientStart);
  setValue('ge-shape-gradient-mid', shape.gradientMid);
  setValue('ge-shape-gradient-mid-position', shape.gradientMidPosition);
  setValue('ge-shape-gradient-end', shape.gradientEnd);
  setValue('ge-shape-gradient-angle', shape.gradientAngle);
  const extraStops = section.querySelector('#ge-shape-gradient-extra-stops');
  if (extraStops) {
    const legacyPositions = new Set([0, 100]);
    if (shape.gradientMidEnabled) legacyPositions.add(Number(shape.gradientMidPosition));
    extraStops.innerHTML = shape.gradientStops
      .filter(stop => !legacyPositions.has(Number(stop.position)))
      .map((stop, index) => `
        <div class="ge-gradient-extra-stop" data-gradient-extra-stop>
          <label class="ge-text-field"><span>Stop ${index + 1}</span><input type="color" class="ge-color-picker" data-gradient-stop-color value="${String(stop.color).replace(/"/g, '&quot;')}" /></label>
          <label class="ge-text-field"><span>Position</span><input type="number" min="1" max="99" step="1" data-gradient-stop-position value="${Number(stop.position)}" /></label>
          <button type="button" class="ge-btn ge-btn-sm ge-gradient-stop-remove" data-gradient-stop-remove title="Remove gradient stop" aria-label="Remove gradient stop">×</button>
        </div>`).join('');
  }
  setValue('ge-shape-stroke', shape.strokeColor);
  setValue('ge-shape-stroke-width', shape.strokeWidth);
  setValue('ge-shape-radius', shape.cornerRadius);
  setValue('ge-shape-sides', shape.sides);
  section.querySelectorAll('[data-shape-type]').forEach(button => {
    const selected = button.dataset.shapeType === shape.type;
    button.classList.toggle('active', selected);
    button.setAttribute('aria-pressed', selected ? 'true' : 'false');
  });
  const sides = section.querySelector('.ge-shape-sides-field');
  if (sides) sides.hidden = shape.type !== 'polygon';
  const gradientVisible = shape.fillType === 'linear-gradient';
  const gradientFields = section.querySelector('.ge-shape-gradient-fields');
  const gradientAngle = section.querySelector('.ge-shape-gradient-angle-field');
  if (gradientFields) gradientFields.hidden = !gradientVisible;
  if (gradientAngle) gradientAngle.hidden = !gradientVisible;
  const gradientMidEnabled = section.querySelector('#ge-shape-gradient-mid-enabled');
  const gradientMid = section.querySelector('#ge-shape-gradient-mid');
  const gradientMidPosition = section.querySelector('#ge-shape-gradient-mid-position');
  if (gradientMidEnabled) gradientMidEnabled.checked = !!shape.gradientMidEnabled;
  if (gradientMid) gradientMid.disabled = !shape.gradientMidEnabled;
  if (gradientMidPosition) gradientMidPosition.disabled = !shape.gradientMidEnabled;
  const addGradientStop = section.querySelector('#ge-shape-gradient-add-stop');
  if (addGradientStop) addGradientStop.hidden = !gradientVisible;
}

function _shapeDataFromControls(base = {}) {
  const section = document.getElementById('ge-shape-section');
  const gradientStart = document.getElementById('ge-shape-gradient-start')?.value || base.gradientStart || '#ffffff';
  const gradientMid = document.getElementById('ge-shape-gradient-mid')?.value || base.gradientMid || '#808080';
  const gradientMidEnabled = !!document.getElementById('ge-shape-gradient-mid-enabled')?.checked;
  const gradientMidPosition = document.getElementById('ge-shape-gradient-mid-position')?.value ?? base.gradientMidPosition;
  const gradientEnd = document.getElementById('ge-shape-gradient-end')?.value || base.gradientEnd || '#000000';
  const extraStops = [...(section?.querySelectorAll('[data-gradient-extra-stop]') || [])].map(row => ({
    color: row.querySelector('[data-gradient-stop-color]')?.value,
    position: row.querySelector('[data-gradient-stop-position]')?.value,
  }));
  const gradientStops = _normalizeGradientStops([
    { position: 0, color: gradientStart },
    ...(gradientMidEnabled ? [{ position: gradientMidPosition, color: gradientMid }] : []),
    ...extraStops,
    { position: 100, color: gradientEnd },
  ]);
  return _normalizeShapeData({
    ...base,
    type: section?.querySelector('[data-shape-type].active')?.dataset.shapeType || base.type,
    fillColor: document.getElementById('ge-shape-fill')?.value || base.fillColor || state.color,
    fillType: document.getElementById('ge-shape-fill-type')?.value || base.fillType,
    gradientStart,
    gradientMid,
    gradientMidEnabled,
    gradientMidPosition,
    gradientEnd,
    gradientStops,
    gradientAngle: document.getElementById('ge-shape-gradient-angle')?.value ?? base.gradientAngle,
    strokeColor: document.getElementById('ge-shape-stroke')?.value || base.strokeColor,
    strokeWidth: document.getElementById('ge-shape-stroke-width')?.value ?? base.strokeWidth,
    cornerRadius: document.getElementById('ge-shape-radius')?.value ?? base.cornerRadius,
    sides: document.getElementById('ge-shape-sides')?.value ?? base.sides,
  });
}

export function createShapeControls({
  composite,
  _renderLayerPanel,
  _saveState,
  _schedulePersist,
  uiModule,
}) {
  let _shapeDraft = null;

  function _rerenderShapeLayer(layer, nextShape, preserveCenter = true) {
    const offset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const center = { x: offset.x + layer.canvas.width / 2, y: offset.y + layer.canvas.height / 2 };
    layer.shape = _normalizeShapeData(nextShape);
    _renderShapeLayer(layer);
    if (preserveCenter) {
      state.layerOffsets.set(layer.id, {
        x: Math.round(center.x - layer.canvas.width / 2),
        y: Math.round(center.y - layer.canvas.height / 2),
      });
    }
    layer.name = `${layer.shape.type[0].toUpperCase()}${layer.shape.type.slice(1)}`;
    composite();
  }

  function _wireShapeControls(controls) {
    const section = controls.querySelector('#ge-shape-section');
    if (!section || section.dataset.wired) return;
    section.dataset.wired = 'true';
    section.querySelectorAll('[data-shape-type]').forEach(button => button.addEventListener('click', () => {
      section.querySelectorAll('[data-shape-type]').forEach(item => item.classList.toggle('active', item === button));
      const layer = _activeShapeLayer();
      if (layer) {
        _saveState('Change shape');
        _rerenderShapeLayer(layer, _shapeDataFromControls(layer.shape));
        _renderLayerPanel();
      }
      _syncShapeControls();
    }));
    section.querySelectorAll('input').forEach(input => {
      input.addEventListener('focus', () => { input.dataset.geHistorySaved = 'false'; });
      input.addEventListener('input', () => {
        const layer = _activeShapeLayer();
        if (!layer) return;
        if (input.dataset.geHistorySaved !== 'true') {
          _saveState('Edit shape');
          input.dataset.geHistorySaved = 'true';
        }
        _rerenderShapeLayer(layer, _shapeDataFromControls(layer.shape));
      });
      input.addEventListener('change', () => {
        input.dataset.geHistorySaved = 'false';
        _renderLayerPanel();
      });
    });
    section.querySelector('#ge-shape-fill-type')?.addEventListener('change', event => {
      const layer = _activeShapeLayer();
      if (!layer) return;
      _saveState('Change shape fill');
      _rerenderShapeLayer(layer, _shapeDataFromControls(layer.shape));
      _syncShapeControls();
    });
    section.querySelector('#ge-shape-gradient-add-stop')?.addEventListener('click', () => {
      const layer = _activeShapeLayer();
      if (!layer) return;
      const shape = _shapeDataFromControls(layer.shape);
      const stops = shape.gradientStops;
      if (stops.length >= 12) return;
      let largestGap = 0;
      let position = 50;
      for (let index = 1; index < stops.length; index += 1) {
        const gap = stops[index].position - stops[index - 1].position;
        if (gap > largestGap) {
          largestGap = gap;
          position = Math.round(stops[index - 1].position + gap / 2);
        }
      }
      _saveState('Add gradient stop');
      shape.gradientStops.push({ position, color: '#808080' });
      _rerenderShapeLayer(layer, shape);
      _renderLayerPanel();
      _syncShapeControls();
    });
    section.addEventListener('click', event => {
      const remove = event.target.closest('[data-gradient-stop-remove]');
      if (!remove) return;
      const row = remove.closest('[data-gradient-extra-stop]');
      const layer = _activeShapeLayer();
      if (!row || !layer) return;
      const shape = _shapeDataFromControls(layer.shape);
      const rows = [...section.querySelectorAll('[data-gradient-extra-stop]')];
      const index = rows.indexOf(row);
      if (index < 0) return;
      const interior = shape.gradientStops.filter(stop => stop.position > 0 && stop.position < 100 && !(shape.gradientMidEnabled && stop.position === Number(shape.gradientMidPosition)));
      if (!interior[index]) return;
      _saveState('Remove gradient stop');
      interior.splice(index, 1);
      shape.gradientStops = _normalizeGradientStops([
        { position: 0, color: shape.gradientStart },
        ...(shape.gradientMidEnabled ? [{ position: shape.gradientMidPosition, color: shape.gradientMid }] : []),
        ...interior,
        { position: 100, color: shape.gradientEnd },
      ]);
      _rerenderShapeLayer(layer, shape);
      _renderLayerPanel();
      _syncShapeControls();
    });
    section.addEventListener('focusin', event => {
      if (event.target.matches('[data-gradient-stop-color], [data-gradient-stop-position]')) {
        event.target.dataset.geHistorySaved = 'false';
      }
    });
    section.addEventListener('input', event => {
      if (!event.target.matches('[data-gradient-stop-color], [data-gradient-stop-position]')) return;
      const layer = _activeShapeLayer();
      if (!layer) return;
      if (event.target.dataset.geHistorySaved !== 'true') {
        _saveState('Edit shape');
        event.target.dataset.geHistorySaved = 'true';
      }
      _rerenderShapeLayer(layer, _shapeDataFromControls(layer.shape));
    });
    section.querySelector('#ge-shape-rasterize')?.addEventListener('click', () => {
      const layer = _activeShapeLayer();
      if (!layer) return;
      _saveState(`Rasterize "${layer.name}"`);
      _rasterizeShapeLayer(layer);
      composite();
      _renderLayerPanel();
      _syncShapeControls();
      uiModule.showToast('Shape layer rasterized');
    });
    _syncShapeControls();
  }

  function _beginShape(e) {
    const point = _canvasCoords(e, state.mainCanvas);
    _saveState('Add shape');
    const layer = createLayer('Shape', 1, 1);
    layer.kind = 'shape';
    layer.shape = _shapeDataFromControls({ width: 1, height: 1, fillColor: state.color });
    _renderShapeLayer(layer);
    state.layerOffsets.set(layer.id, { x: Math.round(point.x), y: Math.round(point.y) });
    state.layers.push(layer);
    state.activeLayerId = layer.id;
    _shapeDraft = { layer, start: point };
    _renderLayerPanel();
    _syncShapeControls();
    composite();
  }

  function _continueShape(e) {
    if (!_shapeDraft) return;
    const point = _canvasCoords(e, state.mainCanvas);
    const x = Math.min(_shapeDraft.start.x, point.x);
    const y = Math.min(_shapeDraft.start.y, point.y);
    const shape = {
      ..._shapeDraft.layer.shape,
      width: Math.max(1, Math.abs(point.x - _shapeDraft.start.x)),
      height: Math.max(1, Math.abs(point.y - _shapeDraft.start.y)),
    };
    _shapeDraft.layer.shape = _normalizeShapeData(shape);
    _renderShapeLayer(_shapeDraft.layer);
    state.layerOffsets.set(_shapeDraft.layer.id, { x: Math.round(x), y: Math.round(y) });
    composite();
  }

  function _endShape(e) {
    if (!_shapeDraft) return;
    if (e) _continueShape(e);
    if (_shapeDraft.layer.shape.width < 3 && _shapeDraft.layer.shape.height < 3) {
      _shapeDraft.layer.shape.width = 180;
      _shapeDraft.layer.shape.height = 120;
      _renderShapeLayer(_shapeDraft.layer);
    }
    _shapeDraft = null;
    _renderLayerPanel();
    _syncShapeControls();
    _schedulePersist();
    composite();
  }

  function _cancelShapeDraft() {
    if (!_shapeDraft) return false;
    const draftLayer = _shapeDraft.layer;
    state.layers = state.layers.filter(layer => layer !== draftLayer);
    state.layerOffsets.delete(draftLayer.id);
    state.selectedLayerIds = (state.selectedLayerIds || []).filter(id => id !== draftLayer.id);
    state.activeLayerId = state.selectedLayerIds.at(-1) || state.layers.at(-1)?.id || null;
    _shapeDraft = null;
    _renderLayerPanel();
    _syncShapeControls();
    composite();
    return true;
  }

  return {
    wireShapeControls: _wireShapeControls,
    beginShape: _beginShape,
    continueShape: _continueShape,
    endShape: _endShape,
    cancelShapeDraft: _cancelShapeDraft,
    hasShapeDraft: () => !!_shapeDraft,
  };
}

export { _syncShapeControls as syncShapeControls };
