import { state } from './state.js';
import {
  createLiquifyField,
  resetLiquifyField,
  liquifyFieldHasChanges,
  dabLiquifyField,
  renderLiquifyField,
  warpLiquifyResampled,
} from './liquify-field.js';
import { showToast } from '../ui.js?v=20261221mobileautoscroll1';

/**
 * Filter ▸ Liquify… — modal workspace modelled on Photoshop's Liquify.
 *
 * Photoshop warps a mesh instead of smudging pixels in place, so the dialog
 * keeps the untouched layer pixels plus a displacement field and re-renders
 * the preview through it. Every tool (Forward Warp, Smooth, Twirl, Pucker,
 * Bloat, Push Left, Mirror, Turbulence, Reconstruct) just edits that field,
 * Freeze/Thaw paint a protection mask, and OK replays the field once at the
 * layer's native resolution as a single undo step.
 */

const TOOLS = [
  { id: 'forward', label: 'Warp', glyph: '↗', key: 'W', title: 'Forward Warp (W)' },
  { id: 'smooth', label: 'Smooth', glyph: '≈', key: 'E', title: 'Smooth (E)' },
  { id: 'twirl', label: 'Twirl', glyph: '↻', key: 'C', title: 'Twirl Clockwise (C) — hold Alt for counter-clockwise' },
  { id: 'pucker', label: 'Pucker', glyph: '⌄', key: 'S', title: 'Pucker (S)' },
  { id: 'bloat', label: 'Bloat', glyph: '⌃', key: 'B', title: 'Bloat (B)' },
  { id: 'pushleft', label: 'Push', glyph: '⇤', key: 'M', title: 'Push Left (M)' },
  { id: 'mirror', label: 'Mirror', glyph: '⇋', key: '', title: 'Mirror' },
  { id: 'turbulence', label: 'Turb', glyph: '≋', key: 'T', title: 'Turbulence (T)' },
  { id: 'reconstruct', label: 'Rebuild', glyph: '↺', key: 'R', title: 'Reconstruct (R) — paint away distortion' },
  { id: 'freeze', label: 'Freeze', glyph: '❄', key: 'F', title: 'Freeze Mask (F)' },
  { id: 'thaw', label: 'Thaw', glyph: '☀', key: 'D', title: 'Thaw Mask (D)' },
];

const KEY_TOOL = Object.fromEntries(TOOLS.filter((t) => t.key).map((t) => [t.key.toLowerCase(), t.id]));
const DENSITY_KEY = 'ge-liquify-density';

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function readDensity() {
  try {
    const raw = Number(localStorage.getItem(DENSITY_KEY));
    if (Number.isFinite(raw) && raw >= 0 && raw <= 100) return raw;
  } catch (_) {}
  return 50;
}

export function createLiquifyDialog({ getLayer, rasterize, saveState, composite, renderLayerPanel }) {
  let el = null;
  let open = false;
  let closeDialog = null;

  const ensureElement = () => {
    if (el) return el;
    el = document.createElement('div');
    el.className = 'ge-liquify';
    el.hidden = true;
    el.setAttribute('role', 'dialog');
    el.setAttribute('aria-modal', 'true');
    el.setAttribute('aria-label', 'Liquify');
    el.innerHTML = `
      <div class="ge-liquify-shell">
        <header class="ge-liquify-head">
          <span class="ge-liquify-title">Liquify</span>
          <label class="ge-liquify-preview-toggle"><input type="checkbox" id="ge-liquify-preview" checked /> Preview</label>
          <span class="ge-liquify-spacer"></span>
          <button type="button" class="ge-btn ge-btn-sm" id="ge-liquify-restore">Restore All</button>
          <button type="button" class="ge-btn ge-btn-sm" id="ge-liquify-cancel">Cancel</button>
          <button type="button" class="ge-btn ge-btn-sm ge-btn-primary" id="ge-liquify-apply">OK</button>
        </header>
        <div class="ge-liquify-body">
          <div class="ge-liquify-tools" role="toolbar" aria-label="Liquify tools">
            ${TOOLS.map((t) => `
              <button type="button" class="ge-liquify-tool" data-liquify-tool="${t.id}" title="${t.title}" aria-label="${t.title}" aria-pressed="${t.id === 'forward'}">
                <span class="ge-liquify-tool-glyph" aria-hidden="true">${t.glyph}</span>
                <span class="ge-liquify-tool-label">${t.label}</span>
                ${t.key ? `<span class="ge-liquify-tool-key">${t.key}</span>` : ''}
              </button>`).join('')}
          </div>
          <div class="ge-liquify-stage" id="ge-liquify-stage">
            <canvas class="ge-liquify-canvas" id="ge-liquify-canvas"></canvas>
            <div class="ge-liquify-cursor" id="ge-liquify-cursor" hidden></div>
          </div>
          <aside class="ge-liquify-panel">
            <label class="ge-liquify-field" for="ge-liquify-size">
              <span>Brush Size</span><output id="ge-liquify-size-val">200</output>
            </label>
            <input type="range" id="ge-liquify-size" min="10" max="600" step="1" />
            <label class="ge-liquify-field" for="ge-liquify-pressure">
              <span>Pressure</span><output id="ge-liquify-pressure-val">100</output>
            </label>
            <input type="range" id="ge-liquify-pressure" min="1" max="100" step="1" />
            <label class="ge-liquify-field" for="ge-liquify-density">
              <span>Density</span><output id="ge-liquify-density-val">50</output>
            </label>
            <input type="range" id="ge-liquify-density" min="0" max="100" step="1" />
            <div class="ge-liquify-panel-sep"></div>
            <label class="ge-liquify-check"><input type="checkbox" id="ge-liquify-show-mask" /> Show mask</label>
            <label class="ge-liquify-check"><input type="checkbox" id="ge-liquify-show-mesh" /> Show mesh</label>
            <button type="button" class="ge-btn ge-btn-sm" id="ge-liquify-reconstruct">Reconstruct</button>
            <p class="ge-liquify-hint">Freeze (F) protects areas from distortion; Thaw (D) releases them. Hold Alt with Twirl to spin the other way.</p>
          </aside>
        </div>
      </div>`;
    state.container?.appendChild(el) || document.body.appendChild(el);
    return el;
  };

  const openDialog = () => {
    let layer = getLayer();
    if (!layer || !layer.canvas || !layer.ctx || layer.kind === 'adjustment') {
      showToast('Select an image layer to liquify');
      return false;
    }
    if (layer.kind === 'placed' && rasterize) {
      rasterize(layer);
      layer = getLayer();
      if (!layer || !layer.canvas) return false;
    }
    if (open) closeDialog?.();
    const root = ensureElement();
    root.hidden = false;
    open = true;

    const sourceW = Math.max(1, layer.canvas.width);
    const sourceH = Math.max(1, layer.canvas.height);
    const natural = document.createElement('canvas');
    natural.width = sourceW;
    natural.height = sourceH;
    natural.getContext('2d').drawImage(layer.canvas, 0, 0);

    const scale = Math.min(1, 1000 / sourceW, 760 / sourceH);
    const pw = Math.max(1, Math.round(sourceW * scale));
    const ph = Math.max(1, Math.round(sourceH * scale));
    const preview = document.createElement('canvas');
    preview.width = pw;
    preview.height = ph;
    preview.getContext('2d').drawImage(natural, 0, 0, pw, ph);
    const sourceData = preview.getContext('2d').getImageData(0, 0, pw, ph).data;

    const field = createLiquifyField(pw, ph);
    const stage = root.querySelector('#ge-liquify-stage');
    const canvas = root.querySelector('#ge-liquify-canvas');
    const cursor = root.querySelector('#ge-liquify-cursor');
    const ctx = canvas.getContext('2d');
    canvas.width = pw;
    canvas.height = ph;
    const outData = ctx.createImageData(pw, ph);

    const previewToggle = root.querySelector('#ge-liquify-preview');
    const maskToggle = root.querySelector('#ge-liquify-show-mask');
    const meshToggle = root.querySelector('#ge-liquify-show-mesh');
    const sizeInput = root.querySelector('#ge-liquify-size');
    const pressureInput = root.querySelector('#ge-liquify-pressure');
    const densityInput = root.querySelector('#ge-liquify-density');
    const sizeVal = root.querySelector('#ge-liquify-size-val');
    const pressureVal = root.querySelector('#ge-liquify-pressure-val');
    const densityVal = root.querySelector('#ge-liquify-density-val');

    let tool = 'forward';
    let size = clamp(Number(state.liquifySize) || 200, 10, 600);
    let pressure = clamp(Number(state.liquifyStrength) || 100, 1, 100);
    let density = readDensity();
    let drawing = false;
    let lastPoint = null;
    let cursorPoint = null;
    let raf = 0;
    let strokeSeed = 1;

    sizeInput.value = String(size);
    pressureInput.value = String(pressure);
    densityInput.value = String(density);
    sizeVal.textContent = String(size);
    pressureVal.textContent = String(pressure);
    densityVal.textContent = String(density);

    const radiusPreview = () => Math.max(2, (size * scale) / 2);
    const radiusCss = () => Math.max(3, radiusPreview() * (canvas.getBoundingClientRect().width / pw));

    const drawMaskOverlay = () => {
      if (!maskToggle.checked) return;
      const overlay = ctx.createImageData(pw, ph);
      const data = overlay.data;
      for (let i = 0; i < field.frozen.length; i++) {
        if (!field.frozen[i]) continue;
        const o = i * 4;
        data[o] = 224;
        data[o + 1] = 108;
        data[o + 2] = 117;
        data[o + 3] = 120;
      }
      const tmp = document.createElement('canvas');
      tmp.width = pw;
      tmp.height = ph;
      tmp.getContext('2d').putImageData(overlay, 0, 0);
      ctx.drawImage(tmp, 0, 0);
    };

    const drawMesh = () => {
      if (!meshToggle.checked) return;
      const step = Math.max(14, Math.round(Math.min(pw, ph) / 26));
      ctx.save();
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.32)';
      ctx.lineWidth = 1;
      const sample = (arr, x, y) => arr[clamp(Math.round(y), 0, ph - 1) * pw + clamp(Math.round(x), 0, pw - 1)] || 0;
      for (let y = 0; y <= ph; y += step) {
        ctx.beginPath();
        for (let x = 0; x <= pw; x += 2) {
          const vx = x + sample(field.dx, x, y);
          const vy = y + sample(field.dy, x, y);
          if (x === 0) ctx.moveTo(vx, vy); else ctx.lineTo(vx, vy);
        }
        ctx.stroke();
      }
      for (let x = 0; x <= pw; x += step) {
        ctx.beginPath();
        for (let y = 0; y <= ph; y += 2) {
          const vx = x + sample(field.dx, x, y);
          const vy = y + sample(field.dy, x, y);
          if (y === 0) ctx.moveTo(vx, vy); else ctx.lineTo(vx, vy);
        }
        ctx.stroke();
      }
      ctx.restore();
    };

    const render = () => {
      raf = 0;
      if (previewToggle.checked) {
        renderLiquifyField(sourceData, pw, ph, field, outData.data);
        ctx.putImageData(outData, 0, 0);
        drawMaskOverlay();
        drawMesh();
      } else {
        ctx.putImageData(new ImageData(new Uint8ClampedArray(sourceData), pw, ph), 0, 0);
      }
    };
    const scheduleRender = () => {
      if (raf) return;
      raf = requestAnimationFrame(render);
    };

    const pointFromEvent = (event) => {
      const rect = canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return { x: 0, y: 0 };
      return {
        x: ((event.clientX - rect.left) / rect.width) * pw,
        y: ((event.clientY - rect.top) / rect.height) * ph,
      };
    };

    const dabAt = (point, dx, dy, altKey) => {
      dabLiquifyField(field, {
        tool,
        x: point.x,
        y: point.y,
        dx,
        dy,
        radius: radiusPreview(),
        pressure: pressure / 100,
        density: density / 100,
        spin: altKey ? -1 : 1,
        seed: strokeSeed,
      });
    };

    const moveCursor = (point) => {
      cursorPoint = point;
      if (!point) {
        cursor.hidden = true;
        return;
      }
      const rect = canvas.getBoundingClientRect();
      const r = radiusCss();
      cursor.hidden = false;
      cursor.style.width = `${r * 2}px`;
      cursor.style.height = `${r * 2}px`;
      cursor.style.left = `${rect.left - stage.getBoundingClientRect().left + (point.x / pw) * rect.width}px`;
      cursor.style.top = `${rect.top - stage.getBoundingClientRect().top + (point.y / ph) * rect.height}px`;
    };

    const onPointerDown = (event) => {
      if (event.button != null && event.button !== 0) return;
      event.preventDefault();
      drawing = true;
      strokeSeed = (strokeSeed + 1) | 0;
      lastPoint = pointFromEvent(event);
      canvas.setPointerCapture?.(event.pointerId);
      dabAt(lastPoint, 0, 0, event.altKey);
      scheduleRender();
    };
    const onPointerMove = (event) => {
      const point = pointFromEvent(event);
      moveCursor(point);
      if (!drawing || !lastPoint) return;
      event.preventDefault();
      dabAt(point, point.x - lastPoint.x, point.y - lastPoint.y, event.altKey);
      lastPoint = point;
      scheduleRender();
    };
    const onPointerUp = () => {
      if (!drawing) return;
      drawing = false;
      lastPoint = null;
      scheduleRender();
    };
    const onPointerLeave = () => {
      if (!drawing) moveCursor(null);
    };

    const selectTool = (id) => {
      if (!TOOLS.some((t) => t.id === id)) return;
      tool = id;
      root.querySelectorAll('[data-liquify-tool]').forEach((btn) => {
        btn.setAttribute('aria-pressed', btn.dataset.liquifyTool === id ? 'true' : 'false');
      });
    };

    const onKeyDown = (event) => {
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeDialog?.(); return; }
      if (event.key === 'Enter' && !event.target.closest('input, button')) {
        event.preventDefault(); event.stopPropagation(); applyAndClose(); return;
      }
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      const mapped = KEY_TOOL[String(event.key).toLowerCase()];
      if (!mapped) return;
      if (event.target.closest('input')) return;
      event.preventDefault();
      event.stopPropagation();
      selectTool(mapped);
    };

    const restoreAll = () => {
      resetLiquifyField(field);
      scheduleRender();
    };

    const applyAndClose = () => {
      if (liquifyFieldHasChanges(field)) {
        const out = document.createElement('canvas');
        out.width = sourceW;
        out.height = sourceH;
        const octx = out.getContext('2d');
        const nativeData = natural.getContext('2d').getImageData(0, 0, sourceW, sourceH).data;
        const rendered = octx.createImageData(sourceW, sourceH);
        warpLiquifyResampled(nativeData, sourceW, sourceH, field, rendered.data);
        octx.putImageData(rendered, 0, 0);
        saveState('Liquify');
        layer.ctx.save();
        layer.ctx.setTransform(1, 0, 0, 1, 0, 0);
        layer.ctx.clearRect(0, 0, sourceW, sourceH);
        layer.ctx.drawImage(out, 0, 0);
        layer.ctx.restore();
        composite();
        renderLayerPanel?.();
      }
      closeDialog?.();
    };

    const cleanup = () => {
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      canvas.removeEventListener('pointerdown', onPointerDown);
      canvas.removeEventListener('pointermove', onPointerMove);
      window.removeEventListener('pointerup', onPointerUp);
      canvas.removeEventListener('pointerleave', onPointerLeave);
      root.removeEventListener('keydown', onKeyDown, true);
      root.removeEventListener('click', onRootClick);
      root.hidden = true;
      open = false;
      closeDialog = null;
    };
    closeDialog = () => {
      if (!open) return;
      cleanup();
      composite();
    };

    const onRootClick = (event) => {
      const toolBtn = event.target.closest('[data-liquify-tool]');
      if (toolBtn) { selectTool(toolBtn.dataset.liquifyTool); return; }
      if (event.target.closest('#ge-liquify-cancel')) { closeDialog?.(); return; }
      if (event.target.closest('#ge-liquify-apply')) { applyAndClose(); return; }
      if (event.target.closest('#ge-liquify-restore')) { restoreAll(); return; }
      if (event.target.closest('#ge-liquify-reconstruct')) { resetLiquifyField(field); scheduleRender(); return; }
    };

    sizeInput.addEventListener('input', () => {
      size = clamp(Number(sizeInput.value) || 10, 10, 600);
      sizeVal.textContent = String(size);
      state.liquifySize = size;
      if (cursorPoint) moveCursor(cursorPoint);
    });
    pressureInput.addEventListener('input', () => {
      pressure = clamp(Number(pressureInput.value) || 1, 1, 100);
      pressureVal.textContent = String(pressure);
      state.liquifyStrength = pressure;
    });
    densityInput.addEventListener('input', () => {
      density = clamp(Number(densityInput.value) || 0, 0, 100);
      densityVal.textContent = String(density);
      try { localStorage.setItem(DENSITY_KEY, String(density)); } catch (_) {}
    });
    maskToggle.addEventListener('change', scheduleRender);
    meshToggle.addEventListener('change', scheduleRender);
    previewToggle.addEventListener('change', scheduleRender);

    canvas.addEventListener('pointerdown', onPointerDown);
    canvas.addEventListener('pointermove', onPointerMove);
    window.addEventListener('pointerup', onPointerUp);
    canvas.addEventListener('pointerleave', onPointerLeave);
    root.addEventListener('keydown', onKeyDown, true);
    root.addEventListener('click', onRootClick);

    selectTool('forward');
    stage.focus?.();
    render();
    return true;
  };

  return { open: openDialog, isOpen: () => open };
}
