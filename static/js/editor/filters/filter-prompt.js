/**
 * Filter prompt and live-filter runner of the image editor: the slider dialog
 * every filter, retained effect and layer style opens, the busy veil for heavy
 * filters, `_applyLiveBlur` (preview from a snapshot, commit on Apply) and the
 * Gaussian blur and haze removal commands.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions this code calls, and the `ui.js` module instance used for toasts
 * (passed in so this module does not import ui.js under a second cache-busting
 * URL). The open prompt is private here; the coordinator's Escape guard,
 * openEditor and closeEditor reach it through `getActiveFilterPrompt`, which
 * returns null until a prompt is opened.
 */
import { state } from '../state.js';
import { gaussianBlur as _gaussianBlur } from './blur.js';
import { dehazeImageData as _dehazeImageData } from './dehaze.js';

export function createFilterPrompt({
  _activeParentLayer,
  _getActiveMaskLayer,
  _preparePixelTarget,
  _readPixelTarget,
  composite,
  _saveState,
  _renderLayerPanel,
  uiModule,
}) {
  // Themed slider modal for filter parameters. Builds a single in-line
  // overlay anchored to the canvas-area's centre. `params` is an array
  // of `{ key, label, min, max, step, value, suffix }` or a color control.
  // As the user
  // drags any slider the `onPreview(values)` callback fires for live
  // rendering; clicking Apply commits and resolves the returned Promise
  // with the final values; Cancel / Esc resolves with null. The caller
  // is responsible for snapshotting state BEFORE opening (so Cancel can
  // restore the layer's pixels).
  let _activeFilterPrompt = null;

  function _filterSliderPrompt(title, params, onPreview, onCancel, options = {}) {
    _activeFilterPrompt?.cancel();
    return new Promise((resolve) => {
      if (!state.container) { resolve(null); return; }
      const session = state.editorSessionToken;
      const parent = _activeParentLayer();
      const mask = _getActiveMaskLayer();
      const groupId = state.activeGroupId;
      const previousFocus = document.activeElement;
      const isCurrent = () => state.editorOpen && state.editorSessionToken === session
        && _activeParentLayer() === parent && _getActiveMaskLayer() === mask
        && state.activeGroupId === groupId;
      const overlay = document.createElement('div');
      overlay.className = 'ge-filter-overlay';
      let rows = '';
      for (const p of params) {
        // Reuse the editor's eraser-row class so the slider picks up the
        // standard slim red-thumb styling instead of the bare browser
        // default. Value chip on the same line as the label.
        const isColor = p.type === 'color';
        const isSelect = p.type === 'select';
        const isCheck = p.type === 'checkbox';
        if (isCheck) {
          rows += `
          <div class="ge-filter-row ge-eraser-row ge-filter-check-row" data-filter-row="${p.key}">
            <span class="ge-filter-check-label">${p.label}</span>
            <label class="ge-filter-check">
              <input type="checkbox" data-key="${p.key}" aria-label="${p.label}" ${p.value ? 'checked' : ''} ${p.disabled ? 'disabled' : ''} />
              ${p.checkLabel || ''}
            </label>
          </div>
        `;
          continue;
        }
        rows += `
        <div class="ge-filter-row ge-eraser-row" data-filter-row="${p.key}">
          <label>${p.label}${isColor || isSelect ? '' : ` <span class="ge-filter-row-value" data-val-for="${p.key}">${p.value}${p.suffix || ''}</span>`}</label>
          ${isSelect
            ? `<div class="ge-filter-select-line"><select data-key="${p.key}" class="ge-ctl-select" aria-label="${p.label}">${p.options.map(option => `<option value="${option.value}"${String(option.value) === String(p.value) ? ' selected' : ''}>${option.label}</option>`).join('')}</select>${typeof p.swatch === 'function' ? `<span class="ge-filter-inline-swatch" data-swatch-for="${p.key}" aria-hidden="true"></span>` : ''}</div>`
            : isColor
            ? `<input type="color" data-key="${p.key}" value="${p.value}" aria-label="${p.label}" />`
            : `<input type="range" data-key="${p.key}" min="${p.min}" max="${p.max}" step="${p.step || 1}" value="${p.value}" />`}
        </div>
      `;
      }
      overlay.innerHTML = `
      <div class="ge-filter-modal" role="dialog" aria-modal="true" aria-label="${title}">
        <div class="ge-filter-modal-head">${title}</div>
        ${rows}
        <div class="ge-filter-modal-actions">
          <button type="button" class="ge-btn ge-btn-sm" data-action="cancel">Cancel</button>
          <button type="button" class="ge-btn ge-btn-sm ge-btn-primary" data-action="apply">${options.applyLabel || 'Apply'}</button>
        </div>
      </div>
    `;
      state.container.appendChild(overlay);
      const values = {};
      for (const p of params) values[p.key] = p.value;
      const syncRowVisibility = () => {
        for (const p of params) {
          if (typeof p.visibleWhen !== 'function') continue;
          const row = overlay.querySelector(`[data-filter-row="${p.key}"]`);
          if (!row) continue;
          const show = !!p.visibleWhen(values);
          row.hidden = !show;
          row.style.display = show ? '' : 'none';
        }
      };
      const syncSwatches = () => {
        for (const p of params) {
          if (typeof p.swatch !== 'function') continue;
          const el = overlay.querySelector(`[data-swatch-for="${p.key}"]`);
          if (!el) continue;
          let swatch = '';
          try { swatch = p.swatch(values) || ''; } catch {}
          el.style.background = swatch;
          el.classList.toggle('is-gradient', /gradient\(/i.test(swatch));
        }
      };
      const focusableFields = () => [...overlay.querySelectorAll('input, select, button')]
        .filter(el => !el.disabled && el.offsetParent !== null);
      syncRowVisibility();
      syncSwatches();
      // Initial preview render.
      try { onPreview(values); } catch {}
      overlay.querySelectorAll('input[data-key], select[data-key]').forEach(inp => {
        inp.addEventListener('input', (e) => {
          if (!isCurrent()) { cleanup(null); return; }
          const k = e.target.dataset.key;
          const param = params.find(p => p.key === k);
          let v;
          if (param?.type === 'checkbox') v = e.target.checked;
          else if (param?.type === 'select') {
            const option = param.options?.find(opt => String(opt.value) === String(e.target.value));
            v = option ? option.value : e.target.value;
          } else if (param?.type === 'color') v = e.target.value;
          else v = parseFloat(e.target.value);
          values[k] = v;
          syncRowVisibility();
          syncSwatches();
          const lbl = overlay.querySelector(`[data-val-for="${k}"]`);
          if (lbl) lbl.textContent = v + (param && param.suffix ? param.suffix : '');
          try { onPreview(values); } catch {}
        });
      });
      let settled = false;
      const cleanup = (result) => {
        if (settled) return;
        settled = true;
        const current = isCurrent();
        if (result === null || !current) onCancel?.();
        observer.disconnect();
        try { overlay.remove(); } catch {}
        if (_activeFilterPrompt === prompt) _activeFilterPrompt = null;
        if (current && previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
        resolve(current ? result : null);
      };
      const onKey = (e) => {
        e.stopImmediatePropagation();
        if (e.key === 'Escape') { e.preventDefault(); cleanup(null); }
        else if (e.key === 'Enter') {
          e.preventDefault();
          cleanup(e.target?.dataset.action === 'cancel' ? null : values);
        } else if (e.key === 'Tab') {
          const fields = focusableFields();
          const index = fields.indexOf(document.activeElement);
          e.preventDefault();
          fields[(index + (e.shiftKey ? -1 : 1) + fields.length) % fields.length]?.focus();
        }
      };
      const prompt = { handleKey: onKey, cancel: () => cleanup(null) };
      _activeFilterPrompt = prompt;
      const observer = new MutationObserver(() => {
        if (!overlay.isConnected || !isCurrent()) cleanup(null);
      });
      observer.observe(state.container, { childList: true, subtree: true });
      focusableFields()[0]?.focus({ preventScroll: true });
      overlay.querySelector('[data-action="apply"]').addEventListener('click', () => cleanup(values));
      overlay.querySelector('[data-action="cancel"]').addEventListener('click', () => cleanup(null));
      // Click outside the modal (on the dim backdrop) = cancel.
      overlay.addEventListener('click', (e) => { if (e.target === overlay) cleanup(null); });
    });
  }

  // Preview from a fixed source; only acceptance creates a history entry.
  // The heavy-filter commit render is synchronous: it blocks the main thread, so
  // the veil's class is set but no observer (or repaint) can run until the render
  // returns. Keep the veil on for at least FILTER_BUSY_MIN_MS from the moment it
  // appears, and always leave a short idle tail (FILTER_BUSY_TAIL_MS) after the
  // render finishes so the spinner is actually repainted, visible and screen-
  // capturable even when the render itself exceeds the minimum.
  const FILTER_BUSY_MIN_MS = 600;
  const FILTER_BUSY_TAIL_MS = 200;
  let _filterBusyShownAt = 0;

  function _showFilterBusy(label) {
    const host = state.container || document.body;
    if (!host) return;
    let veil = host.querySelector('.ge-busy-veil');
    if (!veil) {
      veil = document.createElement('div');
      veil.className = 'ge-busy-veil';
      veil.innerHTML = '<div class="ge-busy-card"><span class="ge-busy-spin"></span><span class="ge-busy-label"></span></div>';
      host.appendChild(veil);
    }
    const l = veil.querySelector('.ge-busy-label');
    if (l) l.textContent = (label || 'Working') + '\u2026';
    _filterBusyShownAt = (typeof performance !== 'undefined' ? performance.now() : Date.now());
    veil.classList.add('is-on');
  }

  async function _hideFilterBusy() {
    const host = state.container || document.body;
    const veil = host && host.querySelector('.ge-busy-veil');
    if (!veil) return;
    const now = (typeof performance !== 'undefined' ? performance.now() : Date.now());
    const remaining = Math.max(FILTER_BUSY_MIN_MS - (now - _filterBusyShownAt), FILTER_BUSY_TAIL_MS);
    await new Promise((resolve) => setTimeout(resolve, remaining));
    veil.classList.remove('is-on');
  }

  async function _applyLiveBlur({ title, params, label, renderer }) {
    const layer = await _preparePixelTarget('applying a pixel filter');
    if (!layer) return;
    const w = layer.canvas.width, h = layer.canvas.height;
    const snap = document.createElement('canvas');
    snap.width = w; snap.height = h;
    snap.getContext('2d').drawImage(layer.canvas, 0, 0);
    const session = state.editorSessionToken;
    const isCurrent = () => state.editorOpen && state.editorSessionToken === session
      && _readPixelTarget()?.canvas === layer.canvas;
    const draw = (values) => {
      if (!isCurrent()) return;
      layer.ctx.clearRect(0, 0, w, h);
      try { renderer(snap, values, layer.ctx); } catch (_) { layer.ctx.drawImage(snap, 0, 0); }
      composite();
    };
    const restore = () => {
      layer.ctx.clearRect(0, 0, w, h);
      layer.ctx.drawImage(snap, 0, 0);
    };
    const result = await _filterSliderPrompt(title, params, draw, restore);
    restore();
    if (result === null || !isCurrent()) {
      if (state.editorSessionToken === session) composite();
      return;
    }
    _saveState(label);
    // Final render from snapshot for a clean commit.
    const _heavyFilter = (w * h) > 1500000;
    if (_heavyFilter) {
      _showFilterBusy(label);
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }
    try {
      layer.ctx.clearRect(0, 0, w, h);
      renderer(snap, result, layer.ctx);
      composite();
    } finally {
      if (_heavyFilter) await _hideFilterBusy();
    }
    _renderLayerPanel();
    if (uiModule) uiModule.showToast(label + ' applied');
  }

  function _applyGaussianBlur() {
    _applyLiveBlur({
      title: 'Gaussian Blur',
      label: 'Gaussian Blur',
      params: [{ key: 'radius', label: 'Radius', min: 0, max: 100, step: 1, value: 6, suffix: 'px' }],
      renderer: _gaussianBlur,
    });
  }

  /* Haze removal renderer: reads the snapshot pixels, runs the dark-channel-prior
     dehaze and writes the recovered pixels into the target context. Amount is the
     slider value (0..100). */
  function _dehazeRenderer(snap, values, ctx) {
    const w = snap.width;
    const h = snap.height;
    const img = snap.getContext('2d').getImageData(0, 0, w, h);
    const amount = Math.max(0, Math.min(100, Number(values && values.strength) || 0)) / 100;
    const out = _dehazeImageData(img.data, w, h, { strength: amount });
    ctx.putImageData(new ImageData(out, w, h), 0, 0);
  }

  function _applyDehaze() {
    _applyLiveBlur({
      title: 'Haze Removal',
      label: 'Haze Removal',
      params: [{ key: 'strength', label: 'Amount', min: 0, max: 100, step: 1, value: 70, suffix: '%' }],
      renderer: _dehazeRenderer,
    });
  }

  return {
    getActiveFilterPrompt: () => _activeFilterPrompt,
    filterSliderPrompt: _filterSliderPrompt,
    applyLiveBlur: _applyLiveBlur,
    applyGaussianBlur: _applyGaussianBlur,
    applyDehaze: _applyDehaze,
  };
}
