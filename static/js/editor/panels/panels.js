// Color + analysis panels for the image editor right dock (PhotoCraft parity).
// Pure DOM panels that read the shared editor `state` and call back into the
// editor for the few actions that need to mutate the document (color pick,
// layer visibility, pan, zoom). No global side effects beyond the state/hooks
// passed in by buildRightPanel/galleryEditor.

import { drawHistogram } from '../fx/histogram.js';
import { applyCanvasPan } from '../canvas-navigation.js';
import { canvasFrame, canvasToClient, clientToCanvas } from '../view-rotation.js';
import {
  getRecentColors, suggestColorsFor, recordRecentColor, removeRecentColor, clearRecentColors,
} from '../../colorPicker.js?v=20261231release104';

const SWATCHES = [
  '#000000', '#404040', '#808080', '#c0c0c0', '#ffffff', '#ff0000', '#ff8000',
  '#ffff00', '#80ff00', '#00ff00', '#00ff80', '#00ffff', '#0080ff', '#0000ff',
  '#8000ff', '#ff00ff', '#ff0080', '#7f0000', '#7f4000', '#7f7f00', '#407f00',
  '#007f00', '#007f40', '#007f7f', '#00407f', '#00007f', '#40007f', '#7f007f',
  '#7f0040', '#ffcccc', '#ffd9b3', '#ffffcc', '#ccffcc', '#cce5ff', '#e5ccff',
  '#ffcce5', '#8b4513', '#d2b48c', '#f5deb3', '#2f4f4f',
];

const GRADIENTS = [
  ['Black → White', ['#000000', '#ffffff']],
  ['White → Black', ['#ffffff', '#000000']],
  ['Red → Yellow', ['#ff0000', '#ffff00']],
  ['Yellow → Blue', ['#ffff00', '#0000ff']],
  ['Cyan → Blue', ['#00ffff', '#0000ff']],
  ['Magenta → Orange', ['#ff00ff', '#ff8000']],
  ['Green → Cyan', ['#00ff00', '#00ffff']],
  ['Spectrum', ['#ff0000', '#ffff00', '#00ff00', '#00ffff', '#0000ff', '#ff00ff']],
];

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function panel(id, title, body) {
  const wrap = el('div', 'ge-panel');
  wrap.id = `ge-panel-${id}`;
  if (title) wrap.appendChild(el('div', 'ge-panel-title', title));
  wrap.appendChild(body);
  return wrap;
}

function activeLayer(state) {
  if (!state || !Array.isArray(state.layers)) return null;
  return state.layers.find((layer) => layer.id === state.activeLayerId) || state.layers[state.layers.length - 1] || null;
}

// Minimal HSV <-> hex conversion for the inline Swatches picker. Kept local so
// the panel does not depend on colorPicker.js internals (which only export the
// harmony/recent helpers) and to avoid pulling the shared popover singleton
// into the dock.
function hexToHsv(hex) {
  const m = String(hex || '').trim().match(/^#?([0-9a-f]{6})$/i);
  const int = m ? parseInt(m[1], 16) : 0;
  const r = ((int >> 16) & 255) / 255;
  const g = ((int >> 8) & 255) / 255;
  const b = (int & 255) / 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const d = max - min;
  let h = 0;
  if (d) {
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60;
    if (h < 0) h += 360;
  }
  const s = max ? (d / max) * 100 : 0;
  return { h, s, v: max * 100 };
}

function hsvToHex(h, s, v) {
  h = ((h % 360) + 360) % 360;
  s = Math.max(0, Math.min(100, s)) / 100;
  v = Math.max(0, Math.min(100, v)) / 100;
  const c = v * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = v - c;
  let r = 0, g = 0, b = 0;
  if (h < 60) { r = c; g = x; }
  else if (h < 120) { r = x; g = c; }
  else if (h < 180) { g = c; b = x; }
  else if (h < 240) { g = x; b = c; }
  else if (h < 300) { r = x; b = c; }
  else { r = c; b = x; }
  const to = (n) => Math.round((n + m) * 255).toString(16).padStart(2, '0');
  return `#${to(r)}${to(g)}${to(b)}`;
}

export function createColorPanels({
  state,
  canvasArea = null,
  setColor = (hex) => { if (state) state.color = hex; },
  requestRender = () => {},
  applyGradient = null,
} = {}) {
  if (!state) throw new Error('createColorPanels requires editor state');

  // ---- Swatches ---------------------------------------------------------
  // Reuse the app's shared color picker (colorPicker.js → `.cp-popover`: SL +
  // hue, hex, suggestions, recent swatches, eyedropper) instead of a static
  // preset grid.
  const swatchBody = el('div', 'ge-swatch-body');
  const colorInput = document.createElement('input');
  colorInput.type = 'color';
  colorInput.className = 'ge-color-input';
  colorInput.value = (state.color || '#000000');
  colorInput.title = 'Pick a color';
  // colorInput is kept as an internal colour holder only (it is not appended);
  // the panel shows the inline picker, a hex field, Suggestions and Recent.
  // Suggestions + recent colours sit right next to the picker (reusing the
  // app's colorPicker harmony/recent logic), so common picks are one click.
  const swatchCol = el('div', 'ge-swatch-col');
  const suggestRow = el('div', 'ge-swatch-row ge-swatch-suggest');
  const recentRow = el('div', 'ge-swatch-row ge-swatch-recent');
  const favRow = el('div', 'ge-swatch-row ge-swatch-fav');
  const sugLabel = el('div', 'ge-swatch-row-label'); sugLabel.textContent = 'Suggestions';
  const recLabel = el('div', 'ge-swatch-row-label'); recLabel.textContent = 'Recent';
  const favLabel = el('div', 'ge-swatch-row-label'); favLabel.textContent = 'Favorites';
  const makeClearButton = (label, onClick) => {
    const btn = el('button', 'ge-swatch-clear', '×');
    btn.type = 'button';
    btn.title = label;
    btn.setAttribute('aria-label', label);
    btn.addEventListener('click', (e) => { e.stopPropagation(); onClick(); });
    return btn;
  };
  const recClear = makeClearButton('Clear recent colours', () => { clearRecentColors(); renderInlineSwatches(); });
  const favClear = makeClearButton('Clear favorite colours', () => { setFavoriteColors([]); renderInlineSwatches(); });
  recClear.id = 'ge-swatch-recent-clear';
  favClear.id = 'ge-swatch-fav-clear';
  recLabel.appendChild(recClear);
  favLabel.appendChild(favClear);
  swatchCol.append(sugLabel, suggestRow, recLabel, recentRow, favLabel, favRow);
  swatchBody.appendChild(swatchCol);
  const FAV_KEY = 'ge-color-favorites';
  const getFavoriteColors = () => {
    try {
      const v = JSON.parse(localStorage.getItem(FAV_KEY) || '[]');
      return Array.isArray(v) ? v.filter((h) => /^#[0-9a-f]{6}$/i.test(h)) : [];
    } catch { return []; }
  };
  const setFavoriteColors = (list) => {
    try { localStorage.setItem(FAV_KEY, JSON.stringify(list.slice(0, 24))); } catch { /* storage unavailable */ }
  };
  const isFavorite = (hex) => getFavoriteColors().some((h) => h.toLowerCase() === String(hex || '').toLowerCase());
  let hexFav = null;
  const _syncForeground = (hex) => {
    setColor(hex);
    // Mirror the pick into the rail's foreground swatch so the whole editor
    // (brush/bucket colour, swap, footer) follows a click on a suggestion.
    const fg = document.getElementById('ge-fg-color');
    if (fg) { fg.value = hex; try { fg.dispatchEvent(new Event('input', { bubbles: true })); } catch (_) {} }
  };
  const renderInlineSwatches = () => {
    const cur = state.color || colorInput.value || '#000000';
    const sug = suggestColorsFor(cur);
    suggestRow.innerHTML = sug.map(s =>
      `<button type="button" class="ge-mini-swatch" title="${s.label}: ${s.hex}" data-hex="${s.hex}" style="background:${s.hex}"></button>`
    ).join('');
    // Same number of Recent swatches as Suggestions, on a single row.
    const recs = getRecentColors().slice(0, sug.length);
    recentRow.innerHTML = recs.length
      ? recs.map(h => `<button type="button" class="ge-mini-swatch" title="${h}" data-hex="${h}" style="background:${h}"></button>`).join('')
      : '<span class="ge-mini-empty">none yet</span>';
    const favs = getFavoriteColors();
    favRow.innerHTML = favs.length
      ? favs.map(h => `<button type="button" class="ge-mini-swatch" title="${h}" data-hex="${h}" style="background:${h}"></button>`).join('')
      : '<span class="ge-mini-empty">star a colour to save it</span>';
    recClear.hidden = !recs.length;
    favClear.hidden = !favs.length;
    if (typeof hexFav !== 'undefined' && hexFav) hexFav.classList.toggle('active', isFavorite(cur));
  };

  // Inline picker: an always-visible SV square + hue strip so the panel reads
  // as a colour picker at a glance (the shared popover only appears after a
  // click, so a static dock shot never shows it). Reuses the app's .cp-sl /
  // .cp-hue styling so it matches the popover exactly.
  const picker = el('div', 'ge-inline-picker');
  const sl = el('div', 'cp-sl');
  sl.innerHTML = '<div class="cp-sl-white"></div><div class="cp-sl-black"></div><div class="cp-sl-handle"></div>';
  const hue = el('div', 'cp-hue');
  hue.innerHTML = '<div class="cp-hue-handle"></div>';
  picker.append(sl, hue);
  swatchBody.appendChild(picker);
  // Hex code field (e.g. #e06c75) — type a value to set the colour.
  const hexRow = el('div', 'ge-hex-row');
  const hexHash = el('span', 'ge-hex-hash'); hexHash.textContent = '#';
  const hexInput = el('input', 'ge-hex-input');
  hexInput.type = 'text';
  hexInput.spellcheck = false;
  hexInput.autocomplete = 'off';
  hexInput.setAttribute('aria-label', 'Hex colour code');
  hexInput.value = String(state.color || '#000000').replace(/^#/, '');
  const hexCopy = el('button', 'ge-hex-copy');
  hexCopy.type = 'button';
  hexCopy.title = 'Copy hex colour';
  hexCopy.setAttribute('aria-label', 'Copy hex colour');
  hexCopy.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/></svg>';
  hexCopy.addEventListener('click', async () => {
    const hex = '#' + String(hexInput.value || state.color || '').replace(/^#/, '');
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(hex);
      else throw new Error('clipboard unavailable');
    } catch {
      const ta = document.createElement('textarea');
      ta.value = hex;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); } catch { /* ignore */ }
      ta.remove();
    }
    hexCopy.classList.add('copied');
    clearTimeout(hexCopy._copiedTimer);
    hexCopy._copiedTimer = setTimeout(() => hexCopy.classList.remove('copied'), 900);
  });
  hexFav = el('button', 'ge-hex-copy ge-hex-fav');
  hexFav.type = 'button';
  hexFav.title = 'Save to favorites';
  hexFav.setAttribute('aria-label', 'Save colour to favorites');
  hexFav.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3.5l2.6 5.3 5.9.86-4.25 4.14 1 5.86L12 17l-5.25 2.72 1-5.86L3.5 9.66l5.9-.86z"/></svg>';
  hexFav.addEventListener('click', () => {
    const hex = '#' + String(hexInput.value || state.color || '').replace(/^#/, '');
    const h = hex.toLowerCase();
    if (!/^#[0-9a-f]{6}$/.test(h)) return;
    const list = getFavoriteColors().map((x) => x.toLowerCase());
    const i = list.indexOf(h);
    if (i >= 0) list.splice(i, 1); else list.unshift(h);
    setFavoriteColors(list);
    renderInlineSwatches();
  });
  hexRow.append(hexHash, hexInput, hexCopy, hexFav);
  swatchBody.appendChild(hexRow);
  const _setHex = (hex) => {
    if (hexInput && document.activeElement !== hexInput) hexInput.value = String(hex || '').replace(/^#/, '');
  };
  hexInput.addEventListener('input', () => {
    let v = String(hexInput.value || '').trim();
    if (v && v[0] !== '#') v = `#${v}`;
    if (v.length === 4) v = `#${v[1]}${v[1]}${v[2]}${v[2]}${v[3]}${v[3]}`;
    if (!/^#[0-9a-f]{6}$/i.test(v)) return;
    _syncForeground(v);
    colorInput.value = v;
    setPickerFromColor(v);
    renderInlineSwatches();
  });
  const slHandle = sl.querySelector('.cp-sl-handle');
  const hueHandle = hue.querySelector('.cp-hue-handle');
  let ipH = 0, ipS = 0, ipV = 0, ipDrag = null;
  const paintPicker = () => {
    sl.style.backgroundColor = hsvToHex(ipH, 100, 100);
    slHandle.style.left = `${ipS}%`;
    slHandle.style.top = `${100 - ipV}%`;
    hueHandle.style.left = `${(ipH / 360) * 100}%`;
  };
  const setPickerFromColor = (hex) => {
    const { h, s, v } = hexToHsv(hex);
    ipH = h; ipS = s; ipV = v;
    paintPicker();
  };
  const commitPicker = () => {
    const hex = hsvToHex(ipH, ipS, ipV);
    _syncForeground(hex);
    colorInput.value = hex;
    _setHex(hex);
    renderInlineSwatches();
  };
  const pickFromEvent = (event) => {
    if (ipDrag === 'sl') {
      const r = sl.getBoundingClientRect();
      ipS = Math.max(0, Math.min(100, ((event.clientX - r.left) / r.width) * 100));
      ipV = Math.max(0, Math.min(100, (1 - (event.clientY - r.top) / r.height) * 100));
      paintPicker();
      commitPicker();
    } else if (ipDrag === 'hue') {
      const r = hue.getBoundingClientRect();
      ipH = Math.max(0, Math.min(360, ((event.clientX - r.left) / r.width) * 360));
      paintPicker();
      commitPicker();
    }
  };
  const startDrag = (kind, captureEl) => (event) => {
    event.preventDefault();
    ipDrag = kind;
    try { captureEl.setPointerCapture(event.pointerId); } catch (_) {}
    pickFromEvent(event);
  };
  sl.addEventListener('pointerdown', startDrag('sl', sl));
  hue.addEventListener('pointerdown', startDrag('hue', hue));
  picker.addEventListener('pointermove', (event) => { if (ipDrag) pickFromEvent(event); });
  picker.addEventListener('pointerup', () => { ipDrag = null; });
  picker.addEventListener('pointercancel', () => { ipDrag = null; });
  setPickerFromColor(state.color || colorInput.value || '#000000');

  swatchBody.addEventListener('click', (e) => {
    const btn = e.target.closest('.ge-mini-swatch');
    if (!btn) return;
    const hex = btn.dataset.hex;
    recordRecentColor(hex);
    _syncForeground(hex);
    colorInput.value = hex;
    _setHex(hex);
    setPickerFromColor(hex);
    renderInlineSwatches();
  });
  // Right-click a swatch to remove it (Recent / Favorites) or save it to
  // Favorites. Photoshop's swatches panel likewise lets you delete individual
  // swatches instead of only clearing the whole set.
  let _swatchMenu = null;
  let _swatchMenuCleanup = null;
  const closeSwatchMenu = () => {
    if (_swatchMenuCleanup) { _swatchMenuCleanup(); _swatchMenuCleanup = null; }
    if (!_swatchMenu) return;
    _swatchMenu.remove();
    _swatchMenu = null;
  };
  const addFavorite = (hex) => {
    const h = String(hex || '').toLowerCase();
    const list = getFavoriteColors().map((x) => x.toLowerCase());
    if (!/^#[0-9a-f]{6}$/.test(h) || list.includes(h)) return;
    list.unshift(h);
    setFavoriteColors(list);
  };
  const openSwatchMenu = (event, row, hex) => {
    closeSwatchMenu();
    const menu = el('div', 'ge-swatch-menu');
    menu.setAttribute('role', 'menu');
    const items = [];
    if (row === 'fav') items.push(['Remove from Favorites', () => {
      setFavoriteColors(getFavoriteColors().filter((h) => h.toLowerCase() !== hex.toLowerCase()));
    }]);
    if (row === 'rec') items.push(['Remove from Recent', () => { removeRecentColor(hex); }]);
    if (row !== 'fav') items.push(['Save to Favorites', () => { addFavorite(hex); }]);
    for (const [label, action] of items) {
      const item = el('button', 'ge-swatch-menu-item', label);
      item.type = 'button';
      item.setAttribute('role', 'menuitem');
      item.addEventListener('click', () => { closeSwatchMenu(); action(); renderInlineSwatches(); });
      menu.appendChild(item);
    }
    menu.style.left = `${Math.max(6, Math.min(event.clientX, window.innerWidth - 210))}px`;
    menu.style.top = `${Math.max(6, Math.min(event.clientY, window.innerHeight - 96))}px`;
    document.body.appendChild(menu);
    _swatchMenu = menu;
    const onPointer = (ev) => { if (!menu.contains(ev.target)) closeSwatchMenu(); };
    // The editor's Escape hard-guard swallows keydown at window capture, so a
    // later keydown listener never runs. keyup is untouched, and closing on
    // keyup is indistinguishable to the user.
    const onKey = (ev) => {
      if (ev.key !== 'Escape') return;
      ev.preventDefault();
      ev.stopPropagation();
      closeSwatchMenu();
    };
    _swatchMenuCleanup = () => {
      document.removeEventListener('pointerdown', onPointer, true);
      window.removeEventListener('keyup', onKey, true);
    };
    requestAnimationFrame(() => {
      if (_swatchMenu !== menu) return;
      document.addEventListener('pointerdown', onPointer, true);
      window.addEventListener('keyup', onKey, true);
    });
  };
  swatchBody.addEventListener('contextmenu', (e) => {
    const btn = e.target.closest('.ge-mini-swatch');
    if (!btn || !btn.dataset.hex) return;
    e.preventDefault();
    const row = btn.closest('.ge-swatch-row');
    openSwatchMenu(e, row === favRow ? 'fav' : row === recentRow ? 'rec' : 'sug', btn.dataset.hex);
  });
  colorInput.addEventListener('input', () => {
    _syncForeground(colorInput.value);
    _setHex(colorInput.value);
    setPickerFromColor(colorInput.value);
    renderInlineSwatches();
  });
  const swatches = panel('swatches', '', swatchBody);
  renderInlineSwatches();
  const refreshSwatches = () => {
    const color = (state.color || '#000000').toLowerCase();
    if (String(colorInput.value).toLowerCase() !== color) colorInput.value = color;
    _setHex(color);
    setPickerFromColor(color);
    renderInlineSwatches();
  };

  // ---- Gradients --------------------------------------------------------
  const gradientGrid = el('div', 'ge-gradient-grid');
  GRADIENTS.forEach(([name, stops]) => {
    const css = `linear-gradient(90deg, ${stops.join(', ')})`;
    const btn = el('button', 'ge-gradient-swatch');
    btn.type = 'button';
    btn.title = name;
    btn.style.background = css;
    btn.addEventListener('click', () => {
      // Pick up the gradient tool first (so the colors land in its controls),
      // then load the preset's stops and paint it across the layer — clicking a
      // preset should actually apply the gradient, not just stage the colors.
      document.querySelector('[data-tool="gradient"]')?.click();
      const start = document.getElementById('ge-gradient-start');
      const end = document.getElementById('ge-gradient-end');
      const type = document.getElementById('ge-gradient-type');
      if (start && end) {
        start.value = stops[0];
        end.value = stops[stops.length - 1];
        start.dispatchEvent(new Event('input', { bubbles: true }));
        end.dispatchEvent(new Event('input', { bubbles: true }));
        if (type) { type.value = 'linear-gradient'; type.dispatchEvent(new Event('change', { bubbles: true })); }
        requestRender();
      }
      applyGradient?.();
    });
    gradientGrid.appendChild(btn);
  });
  const gradients = panel('gradients', '', gradientGrid);

  // ---- Channels (layer visibility) -------------------------------------
  const channelList = el('div', 'ge-channel-list');
  const channels = panel('channels', 'CHANNELS', channelList);
  const renderChannels = () => {
    channelList.innerHTML = '';
    const layers = Array.isArray(state.layers) ? state.layers : [];
    if (!layers.length) {
      channelList.appendChild(el('p', 'ge-panel-empty', 'No layers yet.'));
      return;
    }
    layers.slice().reverse().forEach((layer) => {
      const row = el('div', 'ge-channel-row');
      row.classList.toggle('active', layer.id === state.activeLayerId);
      const eye = el('button', 'ge-channel-eye');
      eye.type = 'button';
      eye.setAttribute('aria-pressed', layer.visible === false ? 'false' : 'true');
      eye.title = 'Toggle visibility';
      eye.textContent = layer.visible === false ? '◌' : '◉';
      eye.addEventListener('click', () => {
        layer.visible = layer.visible === false;
        requestRender();
        renderChannels();
      });
      const name = el('span', 'ge-channel-name', layer.name || 'Layer');
      row.appendChild(eye);
      row.appendChild(name);
      row.addEventListener('click', (event) => {
        if (event.target === eye) return;
        state.activeLayerId = layer.id;
        requestRender();
        renderChannels();
      });
      channelList.appendChild(row);
    });
  };

  // ---- Histogram --------------------------------------------------------
  const histCanvas = el('canvas', 'ge-histogram-canvas');
  histCanvas.width = 260;
  histCanvas.height = 90;
  const histBody = el('div', 'ge-histogram-body');
  histBody.appendChild(histCanvas);
  const histogram = panel('histogram', '', histBody);
  // Pick a layer that actually has raster pixels. The active layer can be a
  // group/adjustment/text layer without a `canvas`, which used to make
  // drawHistogram throw (and the panel stay blank); fall back to the topmost
  // visible raster layer.
  const histogramLayer = () => {
    const layers = Array.isArray(state?.layers) ? state.layers : [];
    const active = layers.find((l) => l.id === state.activeLayerId);
    if (active && active.canvas && active.visible !== false) return active;
    for (let i = layers.length - 1; i >= 0; i--) {
      const l = layers[i];
      if (l.canvas && l.visible !== false && l.kind !== 'adjustment') return l;
    }
    return active || layers[layers.length - 1] || null;
  };
  const redrawHistogram = () => {
    const layer = histogramLayer();
    if (!layer || !layer.canvas) {
      histCanvas.getContext('2d')?.clearRect(0, 0, histCanvas.width, histCanvas.height);
      return;
    }
    try { drawHistogram(histCanvas, layer); } catch { /* not ready */ }
  };

  // ---- Info -------------------------------------------------------------
  const infoBody = el('div', 'ge-info-body');
  const infoColor = el('span', 'ge-info-color');
  const infoHex = el('span', 'ge-info-hex', '—');
  const infoSize = el('span', 'ge-info-size', '—');
  const infoZoom = el('span', 'ge-info-zoom', '—');
  const infoLayer = el('span', 'ge-info-layer', '—');
  [
    ['Color', [infoColor, infoHex]],
    ['Size', infoSize],
    ['Zoom', infoZoom],
    ['Layer', infoLayer],
  ].forEach(([label, nodes]) => {
    const row = el('div', 'ge-info-row');
    row.appendChild(el('span', 'ge-info-label', label));
    const cell = el('span', 'ge-info-value');
    (Array.isArray(nodes) ? nodes : [nodes]).forEach((n) => cell.appendChild(n));
    row.appendChild(cell);
    infoBody.appendChild(row);
  });
  const info = panel('info', 'INFO', infoBody);
  const refreshInfo = () => {
    infoSize.textContent = `${state.imgWidth || 0} × ${state.imgHeight || 0} px`;
    infoZoom.textContent = `${Math.round((state.zoom || 1) * 100)}%`;
    const layer = activeLayer(state);
    infoLayer.textContent = layer ? (layer.name || 'Layer') : '—';
  };
  const sampleAt = (clientX, clientY) => {
    const canvas = state.mainCanvas;
    const ctx = state.mainCtx;
    if (!canvas || !ctx) return;
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const x = Math.round((clientX - rect.left) / rect.width * (canvas.width || 1));
    const y = Math.round((clientY - rect.top) / rect.height * (canvas.height || 1));
    if (x < 0 || y < 0 || x >= canvas.width || y >= canvas.height) return;
    try {
      const data = ctx.getImageData(x, y, 1, 1).data;
      const hex = `#${[data[0], data[1], data[2]].map((v) => v.toString(16).padStart(2, '0')).join('')}`;
      infoColor.style.background = hex;
      infoHex.textContent = hex.toUpperCase();
    } catch { /* tainted/empty */ }
  };
  if (canvasArea) {
    canvasArea.addEventListener('pointermove', (event) => sampleAt(event.clientX, event.clientY));
  }

  // ---- Navigator --------------------------------------------------------
  const navCanvas = el('canvas', 'ge-navigator-canvas');
  navCanvas.width = 220;
  navCanvas.height = 150;
  const navBody = el('div', 'ge-navigator-body');
  navBody.appendChild(navCanvas);
  const navigator = panel('navigator', 'NAVIGATOR', navBody);
  const navScale = () => {
    const docW = state.imgWidth || state.mainCanvas?.width || 1;
    const docH = state.imgHeight || state.mainCanvas?.height || 1;
    return Math.min(navCanvas.width / docW, navCanvas.height / docH);
  };
  const drawNavigator = () => {
    const ctx = navCanvas.getContext('2d');
    if (!ctx) return;
    ctx.clearRect(0, 0, navCanvas.width, navCanvas.height);
    ctx.fillStyle = '#0b0d10';
    ctx.fillRect(0, 0, navCanvas.width, navCanvas.height);
    const source = state.mainCanvas;
    if (source) {
      try {
        const s = navScale();
        const w = (state.imgWidth || source.width) * s;
        const h = (state.imgHeight || source.height) * s;
        ctx.drawImage(source, 0, 0, source.width, source.height, 0, 0, w, h);
        const area = canvasArea?.getBoundingClientRect();
        if (area && area.width && area.height) {
          const frame = canvasFrame(source);
          ctx.strokeStyle = '#ff5a5f';
          ctx.lineWidth = 1.5;
          ctx.beginPath();
          for (const [x, y] of [[area.left, area.top], [area.right, area.top], [area.right, area.bottom], [area.left, area.bottom]]) {
            const corner = clientToCanvas(frame, source, x, y);
            ctx.lineTo(corner.x * s, corner.y * s);
          }
          ctx.closePath();
          ctx.stroke();
        }
      } catch { /* not ready */ }
    }
  };
  const panFromNavigator = (event) => {
    const rect = navCanvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const mx = (event.clientX - rect.left) / rect.width * navCanvas.width;
    const my = (event.clientY - rect.top) / rect.height * navCanvas.height;
    const s = navScale();
    const area = canvasArea;
    if (!area || !state.mainCanvas) return;
    const box = area.getBoundingClientRect();
    const point = canvasToClient(canvasFrame(state.mainCanvas), state.mainCanvas, mx / s, my / s);
    applyCanvasPan(
      state, area,
      (state.panX || 0) + box.left + box.width / 2 - point.x,
      (state.panY || 0) + box.top + box.height / 2 - point.y,
    );
    drawNavigator();
  };
  let navDragging = false;
  navCanvas.addEventListener('pointerdown', (event) => { navDragging = true; navCanvas.setPointerCapture?.(event.pointerId); panFromNavigator(event); });
  navCanvas.addEventListener('pointermove', (event) => { if (navDragging) panFromNavigator(event); });
  navCanvas.addEventListener('pointerup', (event) => { navDragging = false; navCanvas.releasePointerCapture?.(event.pointerId); });
  navCanvas.addEventListener('pointerleave', () => { navDragging = false; });

  // Follow zooming, and draw once when the panel is opened.
  if (typeof ResizeObserver !== 'undefined') {
    const observer = new ResizeObserver(drawNavigator);
    observer.observe(navCanvas);
    if (state.mainCanvas) observer.observe(state.mainCanvas);
  }

  const refresh = () => {
    refreshSwatches();
    renderChannels();
    redrawHistogram();
    refreshInfo();
    drawNavigator();
  };
  refresh();

  return { swatches, gradients, channels, histogram, info, navigator, drawNavigator, refresh };
}
