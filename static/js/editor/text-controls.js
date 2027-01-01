/**
 * Text layers of the image editor: the Text options section, placing and
 * re-rendering a text layer, text on a path, and opening the inline editor.
 *
 * The readers and the control sync only touch the shared `state` store and the
 * DOM. The factory takes the coordinator functions the rest calls, and the
 * `ui.js` module instance used for toasts (passed in so this module does not
 * import ui.js under a second cache-busting URL). The inline editor is created
 * per session by _buildEditor and read through `_getTextEditor`.
 */
import { state } from './state.js';
import { canvasCoords as _canvasCoords } from './canvas-coords.js';
import { createLayer, activeLayer } from './layer-model.js';
import {
  normalizeTextData as _normalizeTextData,
  renderTextLayer as _renderTextLayer,
  loadEditorFonts as _loadEditorFonts,
  availableEditorFonts as _availableEditorFonts,
  pathTextPadding as _pathTextPadding,
} from './text-layer.js';

function _activeTextLayer() {
  const layer = activeLayer();
  return layer?.kind === 'text' && layer.text ? layer : null;
}

function _fontFamilyCss(family) {
  const name = String(family || 'Inter').replace(/["\\]/g, '');
  return `"${name}", Arial, sans-serif`;
}

function _syncTextControls() {
  const section = document.getElementById('ge-text-section');
  if (!section) return;
  const layer = _activeTextLayer();
  section.classList.toggle('has-text-layer', !!layer);
  if (!layer) return;
  const text = _normalizeTextData(layer.text);
  const setValue = (id, value) => {
    const input = document.getElementById(id);
    if (input && document.activeElement !== input) input.value = String(value);
  };
  setValue('ge-text-content', text.content);
  setValue('ge-text-font', text.fontFamily);
  const fontSelect = document.getElementById('ge-text-font');
  if (fontSelect) fontSelect.style.fontFamily = _fontFamilyCss(text.fontFamily);
  setValue('ge-text-size', text.fontSize);
  setValue('ge-text-color', text.color);
  setValue('ge-text-line-height', text.lineHeight);
  setValue('ge-text-letter-spacing', text.letterSpacing);
  setValue('ge-text-frame-width', text.frameWidth);
  setValue('ge-text-frame-height', text.frameHeight);
  setValue('ge-text-vertical-align', text.verticalAlign);
  setValue('ge-text-direction', text.vertical ? 'vertical' : 'horizontal');
  setValue('ge-text-warp', text.warp);
  setValue('ge-text-warp-amount', text.warpAmount);
  const smallCapsInput = document.getElementById('ge-text-small-caps');
  if (smallCapsInput) smallCapsInput.checked = !!text.smallCaps;
  const kerningInput = document.getElementById('ge-text-kerning');
  if (kerningInput) kerningInput.checked = text.kerning !== false;
  const ligaturesInput = document.getElementById('ge-text-ligatures');
  if (ligaturesInput) ligaturesInput.checked = text.ligatures !== false;
  setValue('ge-text-stroke-width', text.strokeWidth);
  setValue('ge-text-stroke-color', text.strokeColor);
  const autoWidth = document.getElementById('ge-text-auto-width');
  if (autoWidth) autoWidth.checked = !!text.autoWidth;
  const frameWidth = document.getElementById('ge-text-frame-width');
  if (frameWidth) frameWidth.disabled = !!text.autoWidth;
  const bold = document.getElementById('ge-text-bold');
  const italic = document.getElementById('ge-text-italic');
  bold?.classList.toggle('active', text.fontWeight === '700');
  bold?.setAttribute('aria-pressed', text.fontWeight === '700' ? 'true' : 'false');
  italic?.classList.toggle('active', text.fontStyle === 'italic');
  italic?.setAttribute('aria-pressed', text.fontStyle === 'italic' ? 'true' : 'false');
  section.querySelectorAll('[data-text-align]').forEach(button => {
    const active = button.dataset.textAlign === text.align;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
}

function _textDataFromControls(base = {}) {
  const section = document.getElementById('ge-text-section');
  const activeAlign = section?.querySelector('[data-text-align].active')?.dataset.textAlign || base.align;
  const contentInput = document.getElementById('ge-text-content');
  return _normalizeTextData({
    ...base,
    content: contentInput ? contentInput.value : (base.content ?? 'Text'),
    fontFamily: document.getElementById('ge-text-font')?.value || base.fontFamily,
    fontSize: document.getElementById('ge-text-size')?.value || base.fontSize,
    fontWeight: document.getElementById('ge-text-bold')?.classList.contains('active') ? '700' : '400',
    fontStyle: document.getElementById('ge-text-italic')?.classList.contains('active') ? 'italic' : 'normal',
    align: activeAlign,
    color: document.getElementById('ge-text-color')?.value || base.color,
    lineHeight: document.getElementById('ge-text-line-height')?.value || base.lineHeight,
    letterSpacing: document.getElementById('ge-text-letter-spacing')?.value ?? base.letterSpacing,
    frameWidth: document.getElementById('ge-text-frame-width')?.value || base.frameWidth,
    frameHeight: document.getElementById('ge-text-frame-height')?.value ?? base.frameHeight,
    autoWidth: !!document.getElementById('ge-text-auto-width')?.checked,
    verticalAlign: document.getElementById('ge-text-vertical-align')?.value || base.verticalAlign,
    vertical: document.getElementById('ge-text-direction')?.value === 'vertical',
    warp: document.getElementById('ge-text-warp')?.value || base.warp,
    warpAmount: document.getElementById('ge-text-warp-amount')?.value ?? base.warpAmount,
    smallCaps: document.getElementById('ge-text-small-caps')?.checked === true,
    kerning: document.getElementById('ge-text-kerning')?.checked !== false,
    ligatures: document.getElementById('ge-text-ligatures')?.checked !== false,
    strokeWidth: document.getElementById('ge-text-stroke-width')?.value ?? base.strokeWidth,
    strokeColor: document.getElementById('ge-text-stroke-color')?.value || base.strokeColor,
  });
}

/* Text on a path — copy a shape layer's path points into the text layer (in the
   text canvas's own local frame), offset the layer so the glyphs sit exactly
   where the path was drawn, then re-render. */
function _attachTextToPath(textLayer, pathLayer) {
  if (!textLayer || textLayer.kind !== 'text' || !textLayer.text) return null;
  const shape = pathLayer && pathLayer.kind === 'shape' ? pathLayer.shape : null;
  const raw = shape && shape.type === 'path' && Array.isArray(shape.pathPoints) ? shape.pathPoints : null;
  if (!raw || raw.length < 2) return null;
  const pad = _pathTextPadding(textLayer.text);
  const xs = raw.map((point) => Number(point.x) || 0);
  const ys = raw.map((point) => Number(point.y) || 0);
  const minX = Math.min(...xs);
  const minY = Math.min(...ys);
  const local = raw.map((point) => ({ x: (Number(point.x) || 0) - minX + pad, y: (Number(point.y) || 0) - minY + pad }));
  textLayer.text = _normalizeTextData({ ...textLayer.text, path: local });
  const pathOffset = state.layerOffsets.get(pathLayer.id) || { x: 0, y: 0 };
  state.layerOffsets.set(textLayer.id, { x: Math.round(pathOffset.x + minX - pad), y: Math.round(pathOffset.y + minY - pad) });
  _renderTextLayer(textLayer);
  return { id: textLayer.id, pathLayerId: pathLayer.id, points: local.length };
}

function _detachTextFromPath(textLayer) {
  if (!textLayer || textLayer.kind !== 'text' || !textLayer.text) return false;
  if (!textLayer.text.path) return false;
  const offset = state.layerOffsets.get(textLayer.id) || { x: 0, y: 0 };
  const center = { x: offset.x + textLayer.canvas.width / 2, y: offset.y + textLayer.canvas.height / 2 };
  textLayer.text = _normalizeTextData({ ...textLayer.text, path: null });
  _renderTextLayer(textLayer);
  state.layerOffsets.set(textLayer.id, { x: Math.round(center.x - textLayer.canvas.width / 2), y: Math.round(center.y - textLayer.canvas.height / 2) });
  return true;
}

export function createTextControls({
  _getTextEditor,
  composite,
  _renderLayerPanel,
  _saveState,
  uiModule,
}) {
  function _rerenderTextLayer(layer, nextText, preserveCenter = true) {
    const offset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
    const center = { x: offset.x + layer.canvas.width / 2, y: offset.y + layer.canvas.height / 2 };
    layer.text = _normalizeTextData(nextText);
    _renderTextLayer(layer);
    if (preserveCenter) {
      state.layerOffsets.set(layer.id, {
        x: Math.round(center.x - layer.canvas.width / 2),
        y: Math.round(center.y - layer.canvas.height / 2),
      });
    }
    layer.name = layer.text.content.split('\n')[0].trim().slice(0, 36) || 'Text';
    composite();
  }

  function _openTextEditor(layer, { selectAll = false, saveHistory = true } = {}) {
    if (!layer?.text || !_getTextEditor()) return;
    if (saveHistory) _saveState('Edit text');
    _getTextEditor().open(layer, { selectAll });
  }

  function _wireTextControls(controls) {
    const section = controls.querySelector('#ge-text-section');
    if (!section || section.dataset.wired) return;
    section.dataset.wired = 'true';
    // Text fonts are self-hosted web fonts; drop any option the browser cannot
    // actually render (e.g. optional system extras on Android) and re-rasterize
    // existing text layers once the webfonts finish loading so the selected face
    // is applied on every device instead of a shared fallback.
    const _fontSel = section.querySelector('#ge-text-font');
    if (_fontSel) {
      _loadEditorFonts().then(() => {
        const allow = new Set(_availableEditorFonts());
        Array.from(_fontSel.options).forEach((opt) => { if (!allow.has(opt.value)) opt.remove(); });
        if (!_fontSel.options.length) _availableEditorFonts().forEach((f) => _fontSel.appendChild(new Option(f, f)));
        Array.from(_fontSel.options).forEach((opt) => { opt.style.fontFamily = _fontFamilyCss(opt.value); });
        _fontSel.style.fontFamily = _fontFamilyCss(_fontSel.value);
        _fontSel.addEventListener('change', () => { _fontSel.style.fontFamily = _fontFamilyCss(_fontSel.value); });
        let redrew = false;
        (state.layers || []).forEach((layer) => { if (layer && layer.kind === 'text') { _renderTextLayer(layer); redrew = true; } });
        if (redrew) { try { composite(); } catch (_) {} }
        _syncTextControls();
      }).catch(() => {});
    }
    const editable = section.querySelectorAll('textarea, select, input[type="number"], input[type="range"], .ge-color-picker, .ge-text-opentype-row input[type="checkbox"]');
    editable.forEach(input => {
      input.addEventListener('focus', () => { input.dataset.geHistorySaved = 'false'; });
      input.addEventListener('mousedown', () => { input.dataset.geHistorySaved = 'false'; });
      input.addEventListener('input', () => {
        const layer = _activeTextLayer();
        if (!layer) return;
        if (input.dataset.geHistorySaved !== 'true') {
          _saveState('Edit text');
          input.dataset.geHistorySaved = 'true';
        }
        _rerenderTextLayer(layer, _textDataFromControls(layer.text));
      });
      input.addEventListener('change', () => {
        const layer = _activeTextLayer();
        // A select change may not emit an input event on every browser/device.
        // Re-rasterize explicitly so a new font (or alignment/warp) previews
        // immediately instead of waiting for the next unrelated edit.
        if (layer && input.tagName === 'SELECT') {
          _rerenderTextLayer(layer, _textDataFromControls(layer.text));
          _syncTextControls();
        }
        input.dataset.geHistorySaved = 'false';
        _renderLayerPanel();
      });
    });
    section.querySelector('#ge-text-auto-width')?.addEventListener('change', () => {
      const layer = _activeTextLayer();
      if (!layer) return;
      _saveState('Toggle text auto width');
      _rerenderTextLayer(layer, _textDataFromControls(layer.text));
      _syncTextControls();
      _renderLayerPanel();
    });
    const toggle = (button, mutator) => button?.addEventListener('click', () => {
      const layer = _activeTextLayer();
      if (!layer) return;
      _saveState('Format text');
      mutator(button, layer);
      _rerenderTextLayer(layer, _textDataFromControls(layer.text));
      _renderLayerPanel();
      _syncTextControls();
    });
    toggle(section.querySelector('#ge-text-bold'), button => button.classList.toggle('active'));
    toggle(section.querySelector('#ge-text-italic'), button => button.classList.toggle('active'));
    section.querySelectorAll('[data-text-align]').forEach(button => toggle(button, selected => {
      section.querySelectorAll('[data-text-align]').forEach(item => item.classList.toggle('active', item === selected));
    }));
    section.querySelector('#ge-text-rasterize')?.addEventListener('click', () => {
      const layer = _activeTextLayer();
      if (!layer) return;
      _saveState(`Rasterize "${layer.name}"`);
      layer.kind = 'raster';
      layer.text = null;
      composite();
      _renderLayerPanel();
      _syncTextControls();
      uiModule.showToast('Text layer rasterized');
    });
    _syncTextControls();
  }

  function _placeText(e) {
    const point = _canvasCoords(e, state.mainCanvas);
    for (let index = state.layers.length - 1; index >= 0; index--) {
      const layer = state.layers[index];
      if (layer.kind !== 'text' || !layer.visible) continue;
      const offset = state.layerOffsets.get(layer.id) || { x: 0, y: 0 };
      if (point.x < offset.x || point.y < offset.y ||
          point.x > offset.x + layer.canvas.width || point.y > offset.y + layer.canvas.height) continue;
      state.activeLayerId = layer.id;
      layer.activeMaskId = null;
      state.maskCanvas = null;
      state.maskCtx = null;
      _renderLayerPanel();
      _syncTextControls();
      _openTextEditor(layer);
      return;
    }
    _saveState('Add text');
    const layer = createLayer('Text', 1, 1);
    layer.kind = 'text';
    layer.text = _textDataFromControls({ color: state.color, frameWidth: 320, autoWidth: false });
    if (!layer.text.content) layer.text.content = 'Text';
    _renderTextLayer(layer);
    state.layerOffsets.set(layer.id, { x: Math.round(point.x), y: Math.round(point.y) });
    state.layers.push(layer);
    state.activeLayerId = layer.id;
    _renderLayerPanel();
    composite();
    _syncTextControls();
    _openTextEditor(layer, { selectAll: true, saveHistory: false });
  }

  return {
    rerenderTextLayer: _rerenderTextLayer,
    wireTextControls: _wireTextControls,
    placeText: _placeText,
  };
}

export {
  _activeTextLayer as activeTextLayer,
  _syncTextControls as syncTextControls,
  _textDataFromControls as textDataFromControls,
  _attachTextToPath as attachTextToPath,
  _detachTextFromPath as detachTextFromPath,
};
