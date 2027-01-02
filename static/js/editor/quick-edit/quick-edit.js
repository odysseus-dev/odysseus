/**
 * Quick Edit, the image editor's AI command box: the endpoint and model
 * getters, the busy glow and progress line, the suggestion catalog and
 * matchers, recent prompts, the phone footer placement, and
 * `_wireAiCommandBox`, which wires the box and holds the local executor
 * (`_executeQuickEditLocal`), the router (`executeQuickEdit`), the image
 * model path, the opt-in VL self-check and the prompt job stack.
 *
 * The factory takes the coordinator functions this code calls; they keep
 * their names, so the body is the code that used to live in
 * galleryEditor.js. Two of its module-level variables are read or written
 * by `_buildEditor`'s image edit request, so they are reached through
 * accessors: `_getAiEditAbort` / `_setAiEditAbort` for the in-flight
 * request's AbortController and `_getQuickEditActiveJob` for the running
 * prompt job. The catalog, the matchers and the recent-prompt helpers are
 * returned too, for the Node contract test.
 *
 * `uiModule` is passed in rather than imported so this module does not load
 * ui.js under a second cache-busting URL.
 */
import spinnerModule from '../../spinner.js';
import { TOOLS as _TOOLS } from '../build/toolbar.js?v=20261010brushpresets';
import { state } from '../state.js';
import { createApplyImageTool } from '../ai-tool-runner.js';
import { colorForName as _colorForName, formatCropRect as _formatCropRect } from '../nl-edit.js';
import { isHostedEditEndpoint, resolveInpaintModel, resolveQuickEditModel, resolveQuickEditAgentModel } from '../ai-models.js?v=20261231release104';
import { finishQuickEditJob } from '../quick-edit-job.js';
import { lookRecipeSteps } from '../look-recipes.js';
import { combineLayers as _combineLayers } from '../shape-boolean.js';
import { refineSelectionMask as _refineSelectionMask } from '../selection-mask.js';

export function createQuickEdit({
  flatten,
  _saveState,
  createLayer,
  composite,
  _renderLayerPanel,
  _openCookbookForDependency,
  _openCookbookForImg2img,
  _fitZoom,
  _editorSessionSignal,
  _onEditorSessionEnd,
  _runQuickControlOp,
  _layerReorderDirection,
  _detectAdjustmentType,
  activeLayer,
  _findColorPoint,
  _namedRgb,
  _reselectSelection,
  _saveNamedSelection,
  _loadNamedSelection,
  _selectionMaskAsDocument,
  _rerenderTextLayer,
  _selectionBounds,
  _contentBounds,
  _startSelectionTransform,
  _isGenOfflineMsg,
  uiModule,
}) {
  /** Get the selected AI endpoint+model. Returns { endpoint, model }.
   * Dropdown values are encoded as "<base_url>::<model_id>" so users can pick
   * a specific model on a multi-model endpoint (e.g. dall-e-2 vs gpt-image-1). */
  function _getSelectedAIEndpoint(type) {
    let raw = '';
    if (type === 'inpaint') {
      const option = resolveInpaintModel(document.getElementById('ge-ai-inpaint'));
      if (!option) throw new Error('No available inpaint model. Select or connect an image-editing endpoint.');
      raw = option.value;
    } else if (type) {
      // Per-tool dropdowns (harmonize/upscale/style). Each lives in its
      // own section's panel and is marked with data-ge-tool-model="<name>".
      const sel = document.querySelector(`select[data-ge-tool-model="${type}"]`);
      raw = sel?.value || '';
    }
    if (!raw) raw = document.getElementById('ge-ai-model')?.value || '';
    if (!raw) return { endpoint: '', model: '' };
    const idx = raw.indexOf('::');
    if (idx < 0) return { endpoint: raw, model: '' };
    return { endpoint: raw.slice(0, idx), model: raw.slice(idx + 2) };
  }

  /** The model the Quick Edit box will use (explicit picker, else inpaint/Auto). */
  function _getSelectedQuickEditModel() {
    try { return resolveQuickEditModel(); } catch (_) { return { endpoint: '', model: '', label: '' }; }
  }

  /** The AGENT (planner) model the Quick Edit box will use. */
  function _getSelectedQuickEditAgentModel() {
    try { return resolveQuickEditAgentModel(); } catch (_) { return { agent: '', endpoint: '', label: '' }; }
  }

  /**
   * Quick Edit routing mode (from the box's mode selector):
   *   'auto' – deterministic local ops first, else send to the image model
   *   'gen'  – generate a brand-new image (text-to-image) on a new layer
   *   'edit' – always the image edit model, skipping the local fast path
   * Older builds stored 'quick' / 'agent' / 'image'; those map onto the
   * three-way selector so an existing preference keeps working.
   */
  function _getQuickEditMode() {
    const sel = document.getElementById('ge-ai-command-mode');
    const v = sel && sel.value;
    if (v === 'image') return 'gen';
    if (v === 'quick') return 'auto';
    if (v === 'agent') return 'edit';
    return (v === 'gen' || v === 'edit') ? v : 'auto';
  }

  /** Shared helper: flatten layers → POST to API → add result as new layer. */
  // Maps a layer-name (the past-participle returned from each AI tool —
  // "BG Removed", "Sharpened", etc.) into a present-progressive label for
  // the busy button state ("Removing…", "Sharpening…"). Falls back to a
  // neutral "Processing…" when the layer name doesn't match a known verb.
  const _BUSY_LABELS = {
    'bg removed': 'Removing…',
    'sharpened': 'Sharpening…',
    'enhanced': 'Enhancing…',
    'harmonized': 'Harmonizing…',
    'upscaled': 'Upscaling…',
    'styled': 'Styling…',
  };
  function _deriveBusyLabel(layerName) {
    if (!layerName) return 'Processing…';
    return _BUSY_LABELS[String(layerName).toLowerCase()] || 'Processing…';
  }

  // AI-tool runner — sharpen / harmonize / upscale / style / bg-remove
  // all flatten the doc, POST a PNG to a server endpoint, and drop the
  // result back as a new layer. Full implementation in editor/ai-tool-
  // runner.js; instantiated lazily (so it can reference function decls
  // that haven't hoisted at module load time? — actually all named
  // function decls hoist, so we instantiate at module top).
  const _applyImageTool = createApplyImageTool({
    flatten: () => flatten(),
    saveState: _saveState,
    createLayer,
    composite,
    renderLayerPanel: () => _renderLayerPanel(),
    deriveBusyLabel: (name) => _deriveBusyLabel(name),
    getSelectedAIEndpoint: (type) => _getSelectedAIEndpoint(type),
    openCookbookForDependency: (pkg) => _openCookbookForDependency(pkg),
    openCookbookForImg2img: () => _openCookbookForImg2img(),
    spinnerModule,
    uiModule,
  });

  let _quickEditActiveJob = null;
  // The in-flight image-model request (if any) so Cancel can abort the
  // network call itself, not just drop the row from the job list.
  let _aiEditAbort = null;

  // Screen-space rect (relative to .ge-canvas-area) of the region the busy glow
  // covers while an AI edit runs. We cover the WHOLE canvas area edge-to-edge
  // (not just the image, which is letterboxed inside the workspace) so the
  // skeleton always reaches the sides instead of reading as a small square.
  function _aiBusyTargetRect() {
    const area = state.container?.querySelector('.ge-canvas-area');
    if (!area) return null;
    return {
      left: 0,
      top: 0,
      width: Math.max(1, area.clientWidth),
      height: Math.max(1, area.clientHeight),
    };
  }

  // ASCII fireflies overlay shown over the edited region while an AI edit runs.
  // Mirrors the "yoyo"/terminal theme's ascii-fireflies background: a firefly
  // field is simulated on an offscreen canvas, then every 2x2 block is mapped to
  // a glyph of a monospace ramp and painted as text — scoped to the busy rect so
  // it reads as "the editor is thinking", in ASCII.
  let _aiFireflies = null;

  function _aiFirefliesStart() {
    const area = state.container?.querySelector('.ge-canvas-area');
    const r = _aiBusyTargetRect();
    if (!area || !r) return;
    // Remove any stray overlays (incl. legacy vector canvases) so no orphan
    // skeleton is left behind in a corner.
    area.querySelectorAll('.ge-ai-ascii-fireflies, .ge-ai-fireflies').forEach((node) => {
      if (node !== _aiFireflies?.el) { try { node.remove(); } catch (_) {} }
    });
    let el = area.querySelector('.ge-ai-ascii-fireflies');
    if (!el) {
      el = document.createElement('pre');
      el.className = 'ge-ai-ascii-fireflies';
      el.setAttribute('aria-hidden', 'true');
      area.appendChild(el);
    }
    const w = Math.max(1, Math.round(r.width));
    const h = Math.max(1, Math.round(r.height));
    el.style.left = Math.round(r.left) + 'px';
    el.style.top = Math.round(r.top) + 'px';
    el.style.width = w + 'px';
    el.style.height = h + 'px';
    const fontSize = h < 150 ? 8 : 11;
    el.style.fontSize = fontSize + 'px';
    const source = document.createElement('canvas');
    const sctx = source.getContext('2d', { willReadFrequently: true });
    const ramp = ' .,:;irsXA253hMHGS#9B&@';
    sctx.font = `${fontSize}px ui-monospace, SFMono-Regular, Menlo, monospace`;
    const charWidth = Math.max(4, sctx.measureText('M').width || 7);
    // Keep the raw (fractional) advance — rounding it up under-counts columns and
    // leaves a ~5% gap on the right. Add a spare column/row beyond the exact fit
    // too, because the browser rounds the monospace advance per line; the
    // overflow is clipped by the pre's `overflow: hidden`.
    const columns = Math.max(8, Math.ceil(w / charWidth) + 1);
    const rows = Math.max(4, Math.ceil(h / fontSize) + 1);
    source.width = columns * 2;
    source.height = rows * 2;
    if (_aiFireflies && _aiFireflies.raf) { cancelAnimationFrame(_aiFireflies.raf); }
    const st = { el, sctx, source, raf: 0, columns, rows, ramp, t: 0, sec: 0, last: 0, lastSample: 0, lum: null };
    _aiFireflies = st;
    // Sample the AFFECTED region of the live canvas into the small offscreen
    // buffer so the skeleton is the actual picture turned into ASCII.
    const sample = () => {
      const main = state.mainCanvas;
      if (!main || !main.width || !main.height) return false;
      sctx.clearRect(0, 0, source.width, source.height);
      // The skeleton covers the whole canvas area now, so stretch the entire
      // photo across the offscreen buffer — every glyph gets fed and there are no
      // bare strips at the sides/bottom where the image didn't reach.
      try { sctx.drawImage(main, 0, 0, main.width, main.height, 0, 0, source.width, source.height); }
      catch (_) { return false; }
      const W = source.width;
      const pixels = sctx.getImageData(0, 0, W, source.height).data;
      const lum = new Float32Array(columns * rows);
      for (let y = 0; y < rows; y++) {
        for (let x = 0; x < columns; x++) {
          let s = 0;
          for (let sy2 = 0; sy2 < 2; sy2++) for (let sx2 = 0; sx2 < 2; sx2++) s += pixels[((y * 2 + sy2) * W + x * 2 + sx2) * 4];
          lum[y * columns + x] = s / 4;
        }
      }
      st.lum = lum;
      return true;
    };
    // Map the sampled luminance to glyphs with a flowing diagonal wave so the
    // skeleton shimmers and drifts over the affected area (a "flowy skeleton
    // load"), rather than a frozen snapshot.
    const render = (t) => {
      const lum = st.lum;
      if (!lum) return;
      const lines = [];
      for (let y = 0; y < rows; y++) {
        let line = '';
        for (let x = 0; x < columns; x++) {
          const base = lum[y * columns + x] / 255;
          const wave = 0.5 + 0.5 * Math.sin(x * 0.42 + y * 0.6 - t * 2.6);
          // Normalise both terms to 0..1 before mixing. A raw additive blend of
          // a 0..255 base plus the wave saturates bright regions to the densest
          // glyph, so the wave vanishes there ("full" corner); mixing keeps the
          // full glyph swing in both dark and bright areas.
          const v = (base * 0.5 + wave * 0.5) * 255;
          line += ramp[Math.min(ramp.length - 1, Math.max(0, Math.floor(v / 256 * ramp.length)))];
        }
        lines.push(line);
      }
      st.el.textContent = lines.join('\n');
    };
    const step = (now) => {
      const host = state.container?.querySelector('.ge-canvas-area');
      if (!host || !host.classList.contains('ge-canvas-ai-busy') || st.el !== _aiFireflies?.el) { st.raf = 0; return; }
      st.raf = requestAnimationFrame(step);
      st.sec = now / 1000;
      if (now - st.lastSample > 420) { st.lastSample = now; sample(); }
      if (now - st.last < 80) return;
      st.last = now;
      render(st.sec);
    };
    st.lastSample = performance.now() - 1000;
    sample();
    render(0);
    st.raf = requestAnimationFrame(step);
  }

  function _aiFirefliesStop() {
    const st = _aiFireflies;
    if (st) {
      if (st.raf) { cancelAnimationFrame(st.raf); st.raf = 0; }
      try { st.el.remove(); } catch (_) { /* already gone */ }
    }
    // Sweep any orphaned overlays (e.g. from a previous editor session).
    try {
      state.container?.querySelectorAll('.ge-ai-ascii-fireflies, .ge-ai-fireflies')
        .forEach((node) => { try { node.remove(); } catch (_) {} });
    } catch (_) { /* noop */ }
    _aiFireflies = null;
  }

  function _setCanvasAiBusy(busy) {
    const area = state.container?.querySelector('.ge-canvas-area');
    if (!area) { if (!busy) _aiFirefliesStop(); return; }
    area.classList.toggle('ge-canvas-ai-busy', !!busy);
    if (!busy) { _aiFirefliesStop(); return; }
    const r = _aiBusyTargetRect();
    if (!r) return;
    area.style.setProperty('--ge-ai-busy-x', `${Math.round(r.left)}px`);
    area.style.setProperty('--ge-ai-busy-y', `${Math.round(r.top)}px`);
    area.style.setProperty('--ge-ai-busy-w', `${Math.round(r.width)}px`);
    area.style.setProperty('--ge-ai-busy-h', `${Math.round(r.height)}px`);
    _aiFirefliesStart();
  }

  let _aiProgressTimer = null;
  let _aiProgressEpoch = 0;
  function _setAiProgress(frac, label) {
    const wrap = document.getElementById('ge-ai-command-progress');
    if (!wrap) return;
    if (frac == null) {
      wrap.hidden = true;
      const lbl0 = document.getElementById('ge-ai-command-progress-label');
      if (lbl0) lbl0.textContent = '';
      return;
    }
    wrap.hidden = false;
    const fill = document.getElementById('ge-ai-command-progress-fill');
    if (fill) fill.style.width = `${Math.max(0, Math.min(1, frac)) * 100}%`;
    const lbl = document.getElementById('ge-ai-command-progress-label');
    if (lbl) lbl.textContent = label || '';
  }
  function _startAiProgress(requestId) {
    const endpointId = arguments[1] || '';
    _stopAiProgress();
    if (!requestId) return;
    const epoch = _aiProgressEpoch;
    let pending = false;
    const tick = async () => {
      if (pending || epoch !== _aiProgressEpoch) return;
      pending = true;
      try {
        const epQuery = endpointId ? `&endpoint_id=${encodeURIComponent(endpointId)}` : '';
        const r = await fetch(`/api/image/edit-progress?request_id=${encodeURIComponent(requestId)}` + epQuery, { credentials: 'same-origin' });
        if (!r.ok) return;
        const p = await r.json();
        if (epoch !== _aiProgressEpoch) return;
        const st = p.stage || '';
        if (st === 'done' || st === 'error') { _setAiProgress(1, st === 'done' ? 'Done' : 'Failed'); return; }
        const frac = typeof p.progress === 'number' ? p.progress : 0;
        const stepTxt = p.steps ? ` ${p.step || 0}/${p.steps}` : '';
        const eta = (typeof p.eta_s === 'number' && p.eta_s > 0) ? ` · ETA ${p.eta_s}s` : '';
        const verb = st === 'editing' ? 'Generating' : (st ? st[0].toUpperCase() + st.slice(1) : 'Working');
        _setAiProgress(frac, `${verb}…${stepTxt}${eta}`);
        _setAiCommandStatus(`${verb}…${stepTxt}${eta}`, 'running');
      } catch (_) {} finally { pending = false; }
    };
    _aiProgressTimer = setInterval(tick, 1000);
    tick();
  }
  function _stopAiProgress() {
    _aiProgressEpoch++;
    if (_aiProgressTimer) { clearInterval(_aiProgressTimer); _aiProgressTimer = null; }
    _setAiProgress(null);
  }

  function _setAiCommandStatus(text, kind = '') {
    const el = document.getElementById('ge-ai-command-status');
    if (el) {
      el.textContent = text || '';
      el.dataset.kind = kind || '';
    }
    // While AI work is in flight, glow the image canvas so it's obvious the
    // editor is busy even when the status text is off-screen.
    _setCanvasAiBusy(kind === 'running');
    // While a stacked prompt is executing, mirror its progress into the job row
    // so the queue view shows queued / running / done / error for every prompt.
    const job = _quickEditActiveJob;
    if (job) {
      if (text) job.detail = text;
      if (kind === 'done') job.status = 'done';
      else if (kind === 'error') job.status = 'error';
      else if (kind === 'running' && job.status !== 'done' && job.status !== 'error') job.status = 'running';
      if (typeof job.onChange === 'function') job.onChange();
    }
  }

  function _escapeAiCommandText(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[ch]));
  }

  function _clickToolButton(toolId) {
    const btn = state.container?.querySelector(`.ge-tool-btn[data-tool="${toolId}"]`)
      || state.container?.querySelector(`[data-tool-option="${toolId}"]`);
    if (btn) btn.click();
  }

  function _openSamPrompt() {
    if (state.tool !== 'sam') {
      _clickToolButton('sam');
    } else {
      const controls = document.querySelector('.ge-controls');
      controls?.classList.remove('dismissed');
      document.getElementById('ge-sam-section')?.style.removeProperty('display');
    }
    requestAnimationFrame(() => {
      const input = document.getElementById('ge-sam-query');
      input?.focus();
      input?.select?.();
    });
  }

  // Quick Edit "Harmonize" action: hand the image-edit model a purpose-built
  // prompt that re-blends every composited layer into one coherent image. Kept
  // in one place so the suggestion, the router and the tests agree.
  const _HARMONIZE_PROMPT = 'Blend all the composited elements into one coherent, photorealistic image. '
    + 'Unify the global lighting direction, colour temperature and white balance across the whole frame; '
    + 'add matching shadows, contact shadows and reflections beneath each subject; unify perspective, scale and depth of field; '
    + 'clean up seams, halos and hard cutout edges between pasted layers. '
    + 'Keep every subject, its position and the overall composition unchanged.';

  // Detect an explicit "harmonize / blend the layers" instruction so it routes to
  // the image model with the crafted prompt above, in every routing mode.
  const _isHarmonizeIntent = (text) => {
    const t = String(text || '').toLowerCase();
    if (/\bharmoni[sz]e\b/.test(t)) return true;
    if (/\bseamless\s+blend\b/.test(t)) return true;
    if (/\bunify\s+(?:the\s+)?layers?\b/.test(t)) return true;
    if (/\bmake\s+it\s+(?:all\s+)?(?:cohesive|blend|seamless)\b/.test(t)) return true;
    return /\bblend\b[^.]*\b(?:layers?|elements?|everything|all|together|into one|cohesive)\b/.test(t);
  };

  // Recent Quick Edit prompts (most-recent-first, de-duplicated, capped). Photoshop
  // remembers your recent generative prompts; the Quick Edit box surfaces these as
  // suggestions the moment it is opened with an empty field, and ArrowUp/Down picks
  // one. Persisted per browser.
  const _AI_RECENT_KEY = 'ge-ai-command-recent';
  const _AI_RECENT_MAX = 8;
  const _getRecentPrompts = () => {
    try {
      const raw = JSON.parse(localStorage.getItem(_AI_RECENT_KEY) || '[]');
      if (!Array.isArray(raw)) return [];
      return raw.filter((v) => typeof v === 'string' && v.trim()).slice(0, _AI_RECENT_MAX);
    } catch (_) { return []; }
  };
  const _pushRecentPrompt = (prompt) => {
    const p = String(prompt || '').trim();
    if (!p) return;
    try {
      const list = _getRecentPrompts().filter((v) => v.toLowerCase() !== p.toLowerCase());
      list.unshift(p);
      localStorage.setItem(_AI_RECENT_KEY, JSON.stringify(list.slice(0, _AI_RECENT_MAX)));
    } catch (_) {}
  };

  function _buildAiCommandBox() {
    const wrap = document.createElement('div');
    wrap.className = 'ge-ai-command ge-ai-command-collapsed';
    wrap.id = 'ge-ai-command';
    wrap.innerHTML = `
    <button type="button" class="ge-ai-command-toggle" id="ge-ai-command-toggle" aria-expanded="false">
      <span class="ge-btn-ai-mark" aria-hidden="true">✦</span>
      <span>Quick Edit</span>
      <svg class="ge-ai-command-toggle-caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <polyline points="6 15 12 9 18 15"></polyline>
      </svg>
    </button>
    <div class="ge-ai-command-head">
      <span class="ge-btn-ai-mark" aria-hidden="true">✦</span>
      <span class="ge-ai-command-title">Quick Edit</span>
      <select class="ge-ai-command-mode ge-ctl-select" id="ge-ai-command-mode" title="How your prompt is handled" aria-label="Quick Edit routing">
        <option value="auto">Auto</option>
        <option value="gen">Img Gen</option>
        <option value="edit">Img Edit</option>
      </select>
      <select class="ge-ai-command-scope ge-ctl-select" id="ge-ai-command-scope" title="What the edit model sees" aria-label="Edit input">
        <option value="all">All layers</option>
        <option value="layer">This layer</option>
      </select>
      <button type="button" class="ge-ai-command-close" id="ge-ai-command-close" title="Collapse Quick Edit" aria-label="Collapse Quick Edit">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <polyline points="6 9 12 15 18 9"></polyline>
        </svg>
      </button>
    </div>
    <form class="ge-ai-command-form" id="ge-ai-command-form">
      <input type="text" class="ge-ai-command-input" id="ge-ai-command-input" autocomplete="off" aria-label="Describe the image edit" placeholder="Describe an edit, or press ↑ for your last prompt" title="Tip: press ↑ to reuse your last prompt, Tab to switch routing mode" />
      <button type="button" class="ge-ai-command-clear" id="ge-ai-command-clear" title="Clear command" aria-label="Clear command" hidden>
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
      </button>
      <button type="submit" class="ge-ai-command-run" id="ge-ai-command-run" title="Run AI edit" aria-label="Run AI edit">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <line x1="12" y1="19" x2="12" y2="5"></line>
          <polyline points="5 12 12 5 19 12"></polyline>
        </svg>
      </button>
    </form>
    <div class="ge-ai-command-suggestions" id="ge-ai-command-suggestions" hidden></div>
    <div class="ge-ai-command-progress" id="ge-ai-command-progress" hidden>
      <div class="ge-ai-command-progress-fill" id="ge-ai-command-progress-fill"></div>
      <span class="ge-ai-command-progress-label" id="ge-ai-command-progress-label"></span>
    </div>
    <div class="ge-ai-command-status" id="ge-ai-command-status" aria-live="polite"></div>
    <div class="ge-ai-command-stack" id="ge-ai-command-stack" aria-label="Edit queue" hidden></div>
  `;
    return wrap;
  }

  const _AI_COMMAND_SUGGESTIONS = [
    { label: 'Undo', insert: 'undo', hint: 'Revert the last change', kind: 'Local', aliases: ['undo', 'revert', 'go back', 'step back'] },
    { label: 'Redo', insert: 'redo', hint: 'Re-apply the last undone change', kind: 'Local', aliases: ['redo'] },
    { label: 'Rotate 90', insert: 'rotate 90', hint: 'Turn the image clockwise', kind: 'Local', aliases: ['ro', 'rotate', 'right', 'clockwise', 'turn', 'flip 90'] },
    { label: 'Rotate left', insert: 'rotate left', hint: 'Turn the image counter-clockwise', kind: 'Local', aliases: ['rotate left', 'left', 'counter clockwise', 'ccw'] },
    { label: 'Rotate 180', insert: 'rotate 180', hint: 'Flip the canvas upside down', kind: 'Local', aliases: ['rotate 180', 'upside down', 'flip 180'] },
    { label: 'Flip horizontal', insert: 'flip horizontal', hint: 'Mirror left to right', kind: 'Local', aliases: ['flip', 'mirror', 'horizontal'] },
    { label: 'Flip vertical', insert: 'flip vertical', hint: 'Mirror top to bottom', kind: 'Local', aliases: ['flip vertical', 'vertical'] },
    { label: 'New layer', insert: 'new layer', hint: 'Add an empty layer', kind: 'Local', aliases: ['new layer', 'add layer', 'create layer', 'blank layer'] },
    { label: 'Duplicate layer', insert: 'duplicate layer', hint: 'Copy the active layer', kind: 'Local', aliases: ['duplicate layer', 'copy layer', 'clone layer'] },
    { label: 'Delete layer', insert: 'delete layer', hint: 'Remove the selected layer', kind: 'Local', aliases: ['delete layer', 'remove layer', 'trash layer'] },
    { label: 'Hide layer', insert: 'hide layer', hint: 'Toggle layer visibility', kind: 'Local', aliases: ['hide layer', 'show layer', 'toggle layer'] },
    { label: 'Merge down', insert: 'merge down', hint: 'Merge into the layer below', kind: 'Local', aliases: ['merge down', 'merge layer', 'flatten', 'merge all'] },
    { label: 'Fill canvas', insert: 'fill the canvas with ', hint: 'Fill the whole canvas with a colour', kind: 'Local', aliases: ['fill canvas', 'fill layer', 'fill everything', 'fill with', 'bucket', 'fill'] },
    { label: 'AI fill', insert: 'ai fill', hint: 'Fill the empty areas with generated content', kind: 'AI', aliases: ['ai fill', 'fill empty', 'fill the gaps', 'complete the canvas', 'outpaint'] },
    { label: 'Harmonize', insert: 'harmonize the layers', hint: 'Blend every layer into one coherent image with the AI model', kind: 'AI', aliases: ['harmonize', 'harmonise', 'blend layers', 'blend into one', 'unify layers', 'seamless blend', 'blend everything', 'make it cohesive'] },
    { label: 'Remove background', insert: 'remove background', hint: 'Make the background transparent', kind: 'AI', aliases: ['remove bg', 'background', 'transparent', 'cut out'] },
    { label: 'Upscale', insert: 'upscale 2x', hint: 'Increase image resolution', kind: 'AI', aliases: ['upscale', 'bigger', 'larger', '2x', '4x'] },
    { label: 'Denoise', insert: 'denoise', hint: 'Reduce grain and noise', kind: 'AI', aliases: ['denoise', 'noise', 'grain', 'clean up'] },
    { label: 'Sharpen', insert: 'sharpen', hint: 'Make details crisper', kind: 'AI', aliases: ['sharpen', 'sharp', 'clearer', 'crisp', 'enhance'] },
    { label: 'Enhance face', insert: 'enhance face', hint: 'Restore portrait and skin detail', kind: 'AI', aliases: ['face', 'portrait', 'skin', 'selfie', 'restore'] },
    { label: 'Style edit', insert: 'style: ', hint: 'Run a full-image prompt edit', kind: 'AI', aliases: ['style', 'paint', 'anime', 'photo', 'prompt'] },
  ];

  // Every toolbar tool is available from Quick Edit too, carrying its SVG icon so
  // the command list matches the toolbar. Selecting one switches the active tool.
  const _QUICK_EDIT_TOOL_SUGGESTIONS = Object.entries(_TOOLS).map(([id, t]) => ({
    label: t.label || id,
    insert: (t.label || id).toLowerCase(),
    hint: 'Tool',
    kind: 'Tool',
    icon: t.icon || '',
    toolId: id,
    toolAction: id === 'rembg' ? '#ge-rembg-run' : null,
    aliases: [id],
  }));
  const _QUICK_EDIT_CATALOG = [..._QUICK_EDIT_TOOL_SUGGESTIONS, ..._AI_COMMAND_SUGGESTIONS];

  // Resolve a prompt like "use the eraser tool" / "switch to marquee" / a bare
  // tool name to a toolbar tool id. Only tool-verb phrasing or an exact name
  // matches, so ordinary edit prompts never trip it.
  function _matchTool(text) {
    const q = String(text || '').toLowerCase().trim();
    if (!q) return null;
    const names = _QUICK_EDIT_TOOL_SUGGESTIONS.map((item) => [item.toolId, item.label.toLowerCase(), item.toolId.toLowerCase()]);
    for (const [id, label, tid] of names) {
      if (q === label || q === tid) return id;
    }
    // The whole rest of the prompt first, so names of two words match too.
    const rest = q.replace(/^(?:use|select|switch\s+to|open|pick|choose|activate)\s+(?:the\s+)?/, '');
    if (rest !== q) {
      const wanted = [rest, rest.replace(/\s+tool$/, ''), rest.replace(/\s+(?:tool|brush)$/, '')];
      const hit = names.find(([, label, tid]) => wanted.includes(label) || wanted.includes(tid));
      if (hit) return hit[0];
    }
    const m = q.match(/\b(?:use|select|switch\s+to|open|pick|choose|activate|apply)\b\s+(?:the\s+)?(.+?)\s*(?:tool|brush)?\b/);
    if (m) {
      const want = m[1].replace(/\s+tool$/, '').trim();
      for (const [id, label, tid] of names) {
        if (want === label || want === tid) return id;
      }
    }
    return null;
  }

  function _matchAiCommandSuggestions(query) {
    const q = (query || '').trim().toLowerCase();
    if (!q) return [];
    return _QUICK_EDIT_CATALOG
      .map((item) => {
        const hay = [item.label, item.insert, ...(item.aliases || [])].map(v => String(v || '').toLowerCase());
        const starts = hay.some(v => v.startsWith(q));
        const contains = hay.some(v => v.includes(q));
        if (!starts && !contains) return null;
        return { item, score: starts ? 0 : 1 };
      })
      .filter(Boolean)
      .sort((a, b) => a.score - b.score || a.item.label.localeCompare(b.item.label))
      .slice(0, 4)
      .map(hit => hit.item);
  }

  // Height of the open tool options sheet. Its entrance slides up from below
  // the screen, so the height is read instead of the moving top edge.
  const _toolSheetHeight = () => {
    const controls = document.querySelector('.ge-controls');
    return controls && !controls.classList.contains('dismissed') ? controls.offsetHeight : 0;
  };
  // On phones the layers and tool options are bottom sheets that can cover the
  // editor footer (zoom / setup). Float the footer just above the upper one so
  // its controls stay tappable and the canvas fills the rest; restore it to
  // normal flow when the layers are expanded or on desktop.
  let _lastFooterDelta = 0;
  // Top edge of the layers sheet once its slide has ended. Fitting the picture
  // to the moving edge would resize it again and again under the finger.
  const _restingSheetTop = (sheet) => {
    const shown = sheet.classList.contains('minimized') ? 24
      : parseFloat(getComputedStyle(sheet).getPropertyValue('--peek-height')) || 110;
    return window.innerHeight - Math.min(sheet.offsetHeight, shown);
  };
  const _placeMobileFooter = () => {
    const footer = document.querySelector('.ge-editor-footer');
    if (!footer) return;
    const area = document.querySelector('.ge-canvas-area');
    const _clear = () => {
      footer.classList.remove('ge-footer-floating');
      footer.style.position = ''; footer.style.left = ''; footer.style.right = '';
      footer.style.bottom = ''; footer.style.zIndex = '';
      document.body.classList.remove('ge-footer-docked');
      state._footerDocked = false;
      if (area && (area.style.marginBottom || area.style.height || area.style.flex || area.style.minHeight)) {
        area.style.marginBottom = ''; area.style.height = ''; area.style.flex = ''; area.style.minHeight = '';
        _lastFooterDelta = 0;
        // The sheet may have squeezed fit view to a few pixels. Restore fit
        // after releasing that constraint, while retaining an explicit zoom.
        if (state.zoomViewMode === 'fit') {
          try { _fitZoom(); } catch (_) {}
        }
      }
    };
    if (window.innerWidth > 700) { _clear(); return; }
    const sheet = document.querySelector('.ge-right-panel');
    if (!sheet || sheet.classList.contains('expanded')) { _clear(); return; }
    const vh = window.innerHeight;
    const sheetTop = Math.min(_restingSheetTop(sheet), vh - _toolSheetHeight());
    if (!sheet.offsetHeight || sheetTop >= vh || sheetTop <= 140) { _clear(); return; }
    footer.classList.add('ge-footer-floating');
    footer.style.position = 'fixed';
    footer.style.left = '0';
    footer.style.right = '0';
    footer.style.zIndex = '60';
    // Dock the footer flush to the sheet top: no seam / dead space between them.
    footer.style.bottom = Math.max(0, Math.round(vh - sheetTop)) + 'px';
    // A minimized sheet keeps its handle, which is the way to bring it back.
    document.body.classList.toggle('ge-footer-docked', !sheet.classList.contains('minimized'));
    // Dock the canvas image flush too: with the dock padding off, the image
    // fills the region so its bottom meets the footer top (no dead space).
    state._footerDocked = true;
    // Size the canvas region so it ends exactly where the footer begins:
    // canvas bottom == footer top == sheet top. (Its mobile min-height:40vh
    // would otherwise keep it running under the footer and the sheet.) The
    // ge-footer-docked class also hides the sheet grab handle.
    if (area) {
      const footerH = footer.getBoundingClientRect().height || 0;
      const desiredBottom = Math.round(sheetTop - footerH);
      const want = Math.max(0, Math.round(desiredBottom - area.getBoundingClientRect().top));
      if (want !== _lastFooterDelta) {
        area.style.flex = want ? '0 0 auto' : '';
        area.style.minHeight = want ? '0px' : '';
        area.style.height = want ? want + 'px' : '';
        _lastFooterDelta = want;
        if (state.zoomViewMode === 'fit') {
          try { _fitZoom(); } catch (_) {}
        }
      }
    }
  };

  function _wireAiCommandBox() {
    const signal = _editorSessionSignal();
    const wrap = document.getElementById('ge-ai-command');
    const toggle = document.getElementById('ge-ai-command-toggle');
    const closeBtn = document.getElementById('ge-ai-command-close');
    const form = document.getElementById('ge-ai-command-form');
    const input = document.getElementById('ge-ai-command-input');
    const clearBtn = document.getElementById('ge-ai-command-clear');
    const runBtn = document.getElementById('ge-ai-command-run');
    const suggestions = document.getElementById('ge-ai-command-suggestions');
    if (!wrap || !form || !input || !runBtn) return;
    // Opt-in "Double-check AI edits": off by default (the VL review added no
    // measurable quality gain for ~15% more latency). Persisted per browser.
    const selfCheckToggle = document.getElementById('ge-ai-command-selfcheck');
    try {
      window.geQuickEditSelfCheck = localStorage.getItem('ge-ai-self-check') === '1';
    } catch (_) { window.geQuickEditSelfCheck = false; }
    if (selfCheckToggle) {
      selfCheckToggle.checked = !!window.geQuickEditSelfCheck;
      selfCheckToggle.addEventListener('change', () => {
        window.geQuickEditSelfCheck = !!selfCheckToggle.checked;
        try { localStorage.setItem('ge-ai-self-check', selfCheckToggle.checked ? '1' : '0'); } catch (_) {}
      });
    }
    // Routing mode: Auto (deterministic → image model), Gen, Edit.
    const modeSelect = document.getElementById('ge-ai-command-mode');
    if (modeSelect) {
      try {
        const saved = localStorage.getItem('ge-ai-command-mode');
        const migrated = saved === 'image' ? 'gen'
          : saved === 'agent' ? 'edit'
            : saved === 'quick' ? 'auto'
              : saved;
        if (migrated === 'auto' || migrated === 'gen' || migrated === 'edit') {
          modeSelect.value = migrated;
          if (migrated !== saved) localStorage.setItem('ge-ai-command-mode', migrated);
        }
      } catch (_) {}
      modeSelect.addEventListener('change', () => {
        try { localStorage.setItem('ge-ai-command-mode', modeSelect.value); } catch (_) {}
        syncEditScope();
      });
    }
    // Edit scope: send the flattened document (all visible layers) or only the
    // selected layer to the image edit model. Gen always uses the flattened
    // canvas, so the scope control is hidden in that mode.
    const scopeSelect = document.getElementById('ge-ai-command-scope');
    const syncEditScope = () => {
      if (!scopeSelect) return;
      if (modeSelect) scopeSelect.hidden = modeSelect.value === 'gen';
    };
    if (scopeSelect) {
      try {
        const savedScope = localStorage.getItem('ge-ai-command-edit-scope');
        if (savedScope === 'layer' || savedScope === 'all') scopeSelect.value = savedScope;
      } catch (_) {}
      scopeSelect.addEventListener('change', () => {
        try { localStorage.setItem('ge-ai-command-edit-scope', scopeSelect.value); } catch (_) {}
      });
      syncEditScope();
    }
    let suggestionItems = [];
    let suggestionIndex = 0;
    let historyIndex = -1;
    let historyDraft = '';
    // Terminal-style prompt recall: ArrowUp walks back through the recent
    // prompts, ArrowDown walks forward, and stepping past the newest prompt
    // restores whatever was half-typed.
    const recallPromptHistory = (dir) => {
      const recents = _getRecentPrompts();
      if (!recents.length) return false;
      if (historyIndex === -1) {
        if (dir > 0) return false;
        historyDraft = input.value;
        historyIndex = 0;
      } else {
        const next = historyIndex + (dir < 0 ? 1 : -1);
        if (next >= recents.length) return true;
        if (next < 0) {
          historyIndex = -1;
          input.value = historyDraft;
          syncClearButton();
          hideSuggestions();
          renderSuggestions();
          return true;
        }
        historyIndex = next;
      }
      input.value = recents[historyIndex];
      syncClearButton();
      hideSuggestions();
      try { input.setSelectionRange(input.value.length, input.value.length); } catch (_) {}
      return true;
    };
    const syncClearButton = () => {
      if (clearBtn) clearBtn.hidden = !input.value;
    };
    const hideSuggestions = () => {
      suggestionItems = [];
      suggestionIndex = 0;
      if (suggestions) {
        suggestions.hidden = true;
        suggestions.innerHTML = '';
      }
    };
    const renderSuggestions = () => {
      if (!suggestions || wrap.classList.contains('ge-ai-command-collapsed')) return;
      if (!input.value.trim()) {
        // Keep the empty box clean: recent prompts stay recallable with
        // ArrowUp, but they are not dumped as a list.
        hideSuggestions();
        return;
      }
      suggestionItems = _matchAiCommandSuggestions(input.value);
      suggestionIndex = Math.min(suggestionIndex, Math.max(0, suggestionItems.length - 1));
      if (!suggestionItems.length) {
        hideSuggestions();
        return;
      }
      suggestions.hidden = false;
      suggestions.innerHTML = suggestionItems.map((item, idx) => `
      <button type="button" class="ge-ai-command-suggestion${idx === suggestionIndex ? ' active' : ''}" data-ai-command-suggestion="${idx}">
        <span class="ge-ai-command-suggestion-icon" aria-hidden="true">${item.icon || ''}</span>
        <span class="ge-ai-command-suggestion-kind">${_escapeAiCommandText(item.kind || 'Edit')}</span>
        <span class="ge-ai-command-suggestion-main">${_escapeAiCommandText(item.label)}</span>
        <span class="ge-ai-command-suggestion-hint">${_escapeAiCommandText(item.hint || item.insert)}</span>
      </button>
    `).join('');
    };
    const pickSuggestion = (idx, run = false) => {
      const item = suggestionItems[idx];
      if (!item) return false;
      if (item.toolId) {
        _clickToolButton(item.toolId);
        hideSuggestions();
        input.value = '';
        syncClearButton();
        input.focus();
        if (run && item.toolAction) {
          const action = document.querySelector(item.toolAction);
          const runRow = action?.closest('#ge-rembg-run-row');
          const unavailable = runRow && runRow.style.display === 'none';
          if (action && !unavailable && !action.disabled) {
            requestAnimationFrame(() => action.click());
            return true;
          }
        }
        _setAiCommandStatus(`${item.label} tool`, 'done');
        return true;
      }
      input.value = item.insert;
      hideSuggestions();
      input.focus();
      if (run) form.requestSubmit();
      return true;
    };
    wrap.addEventListener('pointerdown', (e) => e.stopPropagation());
    wrap.addEventListener('click', (e) => e.stopPropagation());
    // Clicking anywhere outside the Quick Edit box dismisses the suggestions
    // popup. Use capture so it still fires when another handler stops
    // propagation first; clicks inside `wrap` (input, clear/run, the popup
    // itself) are skipped so picking a suggestion is never lost.
    document.addEventListener('pointerdown', (e) => {
      if (!suggestions || suggestions.hidden) return;
      if (!wrap.contains(e.target)) hideSuggestions();
    }, { capture: true, signal });
    suggestions?.addEventListener('pointerdown', (e) => e.preventDefault());
    suggestions?.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-ai-command-suggestion]');
      if (!btn) return;
      pickSuggestion(Number(btn.dataset.aiCommandSuggestion), false);
    });
    const setOpen = (open) => {
      wrap.classList.toggle('ge-ai-command-collapsed', !open);
      toggle?.setAttribute('aria-expanded', open ? 'true' : 'false');
      document.body.classList.toggle('ge-qe-open', !!open);
      if (open) {
        // On phones the layers sheet and the Quick Edit bar both live at the
        // bottom; if the sheet is expanded there is no room for the bar (it would
        // have to cover either the tool rail or the sheet), so drop the sheet back
        // to its peek height and let the bar sit above it.
        if (window.innerWidth <= 700) {
          const sheet = document.querySelector('.ge-right-panel');
          if (sheet) { sheet.classList.remove('expanded'); sheet.classList.remove('minimized'); }
        }
        requestAnimationFrame(() => {
          input.focus();
          renderSuggestions();
        });
      }
      else hideSuggestions();
    };
    wrap.addEventListener('ge-ai-command-close', () => setOpen(false));
    wrap.addEventListener('ge-ai-command-open', () => setOpen(true));
    toggle?.addEventListener('click', () => setOpen(wrap.classList.contains('ge-ai-command-collapsed')));
    closeBtn?.addEventListener('click', () => setOpen(false));
    clearBtn?.addEventListener('click', () => {
      input.value = '';
      historyIndex = -1;
      historyDraft = '';
      syncClearButton();
      _setAiCommandStatus('', '');
      hideSuggestions();
      input.focus();
      renderSuggestions();
    });
    input.addEventListener('input', () => {
      historyIndex = -1;
      syncClearButton();
      renderSuggestions();
    });
    input.addEventListener('keydown', (e) => {
      if ((historyIndex !== -1 || !input.value.trim()) && (e.key === 'ArrowUp' || e.key === 'ArrowDown')) {
        if (recallPromptHistory(e.key === 'ArrowUp' ? -1 : 1)) {
          e.preventDefault();
          return;
        }
      }
      const open = suggestions && !suggestions.hidden && suggestionItems.length;
      if (open && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
        e.preventDefault();
        suggestionIndex = e.key === 'ArrowDown'
          ? (suggestionIndex + 1) % suggestionItems.length
          : (suggestionIndex - 1 + suggestionItems.length) % suggestionItems.length;
        renderSuggestions();
        return;
      }
      if (open && e.key === 'Enter') {
        e.preventDefault();
        pickSuggestion(suggestionIndex, true);
        return;
      }
      if (e.key === 'Tab' && !e.shiftKey) {
        // Tab cycles the routing mode (Auto → Gen → Edit) so you can
        // re-route the prompt without submitting it. It no longer sends.
        const ms = document.getElementById('ge-ai-command-mode');
        if (!ms) return;
        e.preventDefault();
        hideSuggestions();
        const opts = Array.from(ms.options).map((o) => o.value);
        const cur = Math.max(0, opts.indexOf(ms.value));
        ms.value = opts[(cur + 1) % opts.length];
        try { localStorage.setItem('ge-ai-command-mode', ms.value); } catch (_) {}
        ms.dispatchEvent(new Event('change', { bubbles: true }));
        return;
      }
      if (open && e.key === 'Escape') {
        e.preventDefault();
        hideSuggestions();
      }
    });
    // Window/keyboard aware: keep the docked Quick Edit bar sitting just above
    // the on-screen keyboard (chat-box style) by measuring how far its host
    // extends past the *visible* (visualViewport) area and lifting the bar by
    // that overlap. While the prompt is focused we also poll for a moment, since
    // iOS fires visualViewport resize/scroll late as the keyboard slides up.
    const _liftQuickEdit = () => {
      if (!wrap.isConnected) { _stopLift(); return; }
      const vv = window.visualViewport;
      const visibleBottom = vv ? (vv.offsetTop + vv.height) : window.innerHeight;
      const host = wrap.parentElement || wrap;
      const hostBottom = host.getBoundingClientRect().bottom || window.innerHeight;
      let lift = Math.max(0, Math.round(Math.min(hostBottom, window.innerHeight) - visibleBottom));
      // On phones the layers panel is a bottom sheet that can sit over the bar;
      // keep the bar clear of the sheet's top edge so its input stays tappable.
      if (window.innerWidth <= 700) {
        const hostTop = Math.min(hostBottom, window.innerHeight);
        const sheet = document.querySelector('.ge-right-panel');
        if (sheet) {
          const r = sheet.getBoundingClientRect();
          if (r.height > 0) lift = Math.max(lift, Math.round(hostTop - r.top - 8));
        }
        // …but never lift so far that the bar rides up over the tool rail.
        const rail = document.querySelector('.ge-toolbar');
        if (rail && !wrap.classList.contains('ge-ai-command-collapsed')) {
          const barH = wrap.offsetHeight || 0;
          const maxLift = Math.round(hostTop - 14 - barH - rail.getBoundingClientRect().bottom - 8);
          lift = Math.min(lift, Math.max(0, maxLift));
        }
      }
      wrap.style.setProperty('--ge-ai-lift', lift + 'px');
      wrap.classList.toggle('ge-ai-command-lifted', lift > 0);
    };
    let _liftPoller = null;
    const _stopLift = () => {
      if (_liftPoller) { clearInterval(_liftPoller); _liftPoller = null; }
      window.visualViewport?.removeEventListener('resize', _liftQuickEdit);
      window.visualViewport?.removeEventListener('scroll', _liftQuickEdit);
      window.removeEventListener('resize', _liftQuickEdit);
    };
    const _trackLift = () => {
      _liftQuickEdit();
      if (_liftPoller) clearInterval(_liftPoller);
      let n = 0;
      _liftPoller = setInterval(() => { _liftQuickEdit(); if (++n >= 30) { clearInterval(_liftPoller); _liftPoller = null; } }, 100);
    };
    if (window.visualViewport) {
      window.visualViewport.addEventListener('resize', _trackLift, { signal });
      window.visualViewport.addEventListener('scroll', _liftQuickEdit, { signal });
    }
    window.addEventListener('resize', _liftQuickEdit, { signal });
    document.addEventListener('focusin', (e) => { if (wrap.contains(e.target)) _trackLift(); }, { signal });
    input.addEventListener('focus', _trackLift);
    input.addEventListener('click', _trackLift);
    wrap.addEventListener('focusin', _trackLift);
    requestAnimationFrame(() => requestAnimationFrame(_liftQuickEdit));
    // The layers sheet expands/collapses (and its peek height grows as layers
    // render) independently of the keyboard; watch it so the bar and the footer
    // keep clear of the sheet's top edge as it moves.
    const _syncMobileChrome = () => { _liftQuickEdit(); _placeMobileFooter(); };
    // The sheet animates (transform .22s), so a single sample lands mid-flight;
    // re-sample for a moment after it changes.
    const _settleMobileChrome = () => {
      _syncMobileChrome();
      let n = 0;
      const t = setInterval(() => { _syncMobileChrome(); if (++n >= 14) clearInterval(t); }, 60);
    };
    const _watchSheetForLift = () => {
      const sheet = document.querySelector('.ge-right-panel');
      if (!sheet || sheet.__geQeLiftWatched) return;
      sheet.__geQeLiftWatched = true;
      try {
        const mo = new MutationObserver(_settleMobileChrome);
        mo.observe(sheet, { attributes: true, attributeFilter: ['class', 'style'] });
        const controls = document.querySelector('.ge-controls');
        if (controls) mo.observe(controls, { attributes: true, attributeFilter: ['class'] });
        _onEditorSessionEnd(() => mo.disconnect());
      } catch (_) {}
      if (typeof ResizeObserver !== 'undefined') {
        try {
          const ro = new ResizeObserver(_settleMobileChrome);
          _onEditorSessionEnd(() => ro.disconnect());
          ro.observe(sheet);
          const layers = sheet.querySelector('.ge-layers');
          if (layers) ro.observe(layers);
          const controls = document.querySelector('.ge-controls');
          if (controls) ro.observe(controls);
        } catch (_) {}
      }
    };
    _watchSheetForLift();
    window.addEventListener('resize', _syncMobileChrome, { signal });
    signal?.addEventListener('abort', () => {
      clearInterval(_liftPoller);
      _liftPoller = null;
      clearInterval(_chromeSettleId);
    }, { once: true });
    requestAnimationFrame(() => { _watchSheetForLift(); _syncMobileChrome(); });
    let _chromeSettle = 0;
    const _chromeSettleId = setInterval(() => { _watchSheetForLift(); _syncMobileChrome(); if (++_chromeSettle >= 12) clearInterval(_chromeSettleId); }, 150);
    // Client-side fallback planner. Quick Edit normally delegates the routing
    // decision to the server planner (`window.geEditorAgent`, HARNESS-owned) —
    // that planner decides deterministic-ops-first and always sends generative
    // intents (remove/replace/add, background/scene change, extend, generate) to
    // the AI model. This local path only runs when the server planner is
    // unreachable, so it must never *fake* a generative request with a local
    // adjustment; a generative prompt that lands here falls through to the AI
    // model (window.geEditorAI) just like the server would route it.
    const _executeQuickEditLocal = async (prompt) => {
      const p = prompt.toLowerCase();
      // Background-removal intent (shared with the routing guard so the regex
      // can never drift between the two call sites).
      if (_looksBackgroundRemoval(p)) {
        await _runQuickControlOp('ai.removeBackground', {});
        // Chain a tone step when the prompt also asks for one
        // ("remove the background and make it brighter", "...and warm it up").
        if (/\b(bright(?:er|en)?|lighten|exposure|well[-\s]*lit)\b/.test(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'brightness-contrast', params: { brightness: 16, contrast: 4 } });
        } else if (/\b(dark(?:er|en)?|dimmer)\b/.test(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'brightness-contrast', params: { brightness: -14, contrast: 4 } });
        } else if (/\b(warm(?:er)?)\b/.test(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'white-balance', params: { temperature: 18 } });
        } else if (/\b(cool(?:er)?)\b/.test(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'white-balance', params: { temperature: -18 } });
        }
        _setAiCommandStatus('Background removal finished.', 'done');
        return;
      }
      // A targeted recolour ("make only the red car blue", "recolour the rock to
      // teal") needs the model to repaint a specific object — never fake it with a
      // global colour tweak from the deterministic fast path.
      if (_looksRecolor(p)) return false;
      // ── Deterministic document / effect / grade commands ──
      // These MUST never reach the image model: a local control op expresses them
      // exactly. Keep this BEFORE the creative-repaint branch so a plain tone word
      // ("cinematic", "moody") grades rather than repaints.
      // Resize: "resize to 1920 wide", "resize to 1080 tall", "resize to 1200x800".
      const resizeM = p.match(/\bresize\b[^.]*?\b(\d{2,5})\s*(?:px|pixels?)?\s*(wide|width|tall|height|high)?\b/)
        || p.match(/\bresize\b[^.]*?\b(\d{2,5})\s*[x×]\s*(\d{2,5})\b/);
      if (/\bresize\b/.test(p) && resizeM) {
        const n = Number(resizeM[1]);
        const second = Number(resizeM[2]);
        const ar = state.imgWidth / state.imgHeight;
        let w, h;
        if (Number.isFinite(second) && /^\d{2,5}$/.test(String(resizeM[2]))) { w = n; h = second; }
        else if (/tall|height|high/i.test(String(resizeM[2] || ''))) { h = n; w = Math.round(h * ar); }
        else { w = n; h = Math.round(w / ar); }
        await _runQuickControlOp('document.resizeCanvas', { width: w, height: h });
        _setAiCommandStatus(`Resized to ${w}×${h}.`, 'done');
        return;
      }
      // Export: "save as PSD", "export to photoshop".
      if (/\bpsd\b|\bphotoshop\s+document\b/.test(p) || (/\b(?:save|export)\b/.test(p) && /\b(?:psd|photoshop|layered)\b/.test(p))) {
        await _runQuickControlOp('document.savePsd', {});
        _setAiCommandStatus('Exported a layered PSD.', 'done');
        return;
      }
      // Photoshop one-click Image ▸ Adjustments commands. These are exact,
      // deterministic edits, so they must never reach the image model:
      //   Desaturate (Cmd/Ctrl+Shift+U) → Hue/Saturation with the saturation
      //   multiplier at 0 (the internal scale is 1 = neutral, 0 = grayscale —
      //   see fx/pixel-pass.js). Guard the phrase so "remove the colour cast"
      //   (a white-balance fix) is not mistaken for a desaturate.
      if (/\bde-?satur\w*/.test(p)
        || /\b(?:remove|strip|drop|take\s+out)\s+(?:all\s+|the\s+)?colou?rs?\b(?!\s*cast)/.test(p)) {
        await _runQuickControlOp('adjustments.apply', { type: 'hue-saturation', params: { saturation: 0 } });
        _setAiCommandStatus('Desaturated the photo.', 'done');
        return;
      }
      // Auto Tone / Auto Levels / Auto Color → the Camera-Raw-style autoTone op
      // (per-channel levels + auto white balance + exposure/contrast).
      if (/\bauto[-\s]?tone\b|\bauto[-\s]?levels?\b|\bauto[-\s]?colou?rs?\b/.test(p)) {
        await _runQuickControlOp('photo.autoTone', {});
        _setAiCommandStatus('Auto-toned the photo.', 'done');
        return;
      }
      // Auto Contrast → the Levels auto-contrast endpoint stretch (in 12 / 243).
      if (/\bauto[-\s]?contrast\b/.test(p)) {
        await _runQuickControlOp('adjustments.apply', { type: 'levels', params: { inBlack: 12, inWhite: 243 } });
        _setAiCommandStatus('Added auto contrast.', 'done');
        return;
      }
      // Motion / zoom blur → the real Filter-menu blur variants (deterministic).
      // Placed before the generic blur branch so a specific kind wins over the
      // default Gaussian. The ids resolve via the filters.apply alias map.
      if (/\b(?:motion|directional|panning)\s*blur\b/.test(p)) {
        await _runQuickControlOp('filters.apply', { id: 'motion-blur' });
        _setAiCommandStatus('Applied a motion blur.', 'done');
        return;
      }
      if (/\b(?:zoom|radial)\s*blur\b/.test(p)) {
        await _runQuickControlOp('filters.apply', { id: 'zoom-blur' });
        _setAiCommandStatus('Applied a zoom blur.', 'done');
        return;
      }
      // Blur / bokeh / depth-of-field → a real Gaussian blur (masked to the
      // background when the prompt says so). This must run before the generative
      // gate: "blur the background" mentions the background but is NOT a scene
      // replacement, so it must not be routed to ai.replaceBackground.
      if (/\bblur\b|\bbokeh\b|\bdepth\s*of\s*field\b|\bdof\b/.test(p)) {
        const _strong = /\b(?:strong|heavy|lots|very|much|blurrier)\b/.test(p);
        const _soft = /\b(?:subtle|slight|light|soft|gentle|little)\b/.test(p);
        const radius = _strong ? 26 : _soft ? 8 : 16;
        const _bg = /\b(?:background|backdrop|\bbg\b|behind)\b/.test(p);
        if (_bg) {
          await _runQuickControlOp('selection.background', {});
          await _runQuickControlOp('filters.applyMasked', { id: 'blur-gaussian', radius, invert: true });
          _setAiCommandStatus('Blurred the background.', 'done');
        } else {
          await _runQuickControlOp('filters.applyMasked', { id: 'blur-gaussian', radius, invert: true, full: true });
          _setAiCommandStatus('Blurred the image.', 'done');
        }
        return;
      }
      // Vignette / darken-edges.
      if (/\bvignette\b|\bdarken\s+(?:the\s+)?edges?\b/.test(p)) {
        await _runQuickControlOp('filters.apply', { id: 'vignette' });
        _setAiCommandStatus('Added a vignette.', 'done');
        return;
      }
      // --- Filter menu: specialty filters (deterministic, no model call) ---
      // Real Photoshop Filter-menu effects that are unambiguous and do not
      // overlap the blur / sharpen / vignette branches above. A null matcher
      // uses the shared _specNoise test (an "add noise / film grain" phrase).
      {
        const _specNoise = /\b(?:add|apply|give|more)\b[^.]*\b(?:film\s+)?(?:noise|grain)\b/.test(p)
          || /\bfilm\s+grain\b/.test(p);
        const SPECIALTY_FILTERS = [
          [/\bunsharp(?:\s+mask)?\b/, 'unsharp-mask', 'Unsharp Mask'],
          [/\bpixelate\b|\bmosaic\b/, 'pixelate-mosaic', 'Pixelate'],
          [/\bcrystalli[sz]e\b/, 'pixelate-crystallize', 'Crystallize'],
          [/\bemboss\b/, 'stylize-emboss', 'Emboss'],
          [/\bfind\s*edges?\b|\bedge\s*detect(?:ion)?\b/, 'stylize-find-edges', 'Find Edges'],
          [/\bsolari[sz]e\b/, 'stylize-solarize', 'Solarize'],
          [/\btwirl\b/, 'distort-twirl', 'Twirl'],
          [/\bpinch\b/, 'distort-pinch', 'Pinch'],
          [/\bspheri[sz]e\b/, 'distort-spherize', 'Spherize'],
          [/\bripple\b/, 'distort-ripple', 'Ripple'],
          [/\bdespeckle\b/, 'noise-despeckle', 'Despeckle'],
          [null, 'noise-add', 'Noise'],
        ];
        const hit = SPECIALTY_FILTERS.find(([re]) => (re ? re.test(p) : _specNoise));
        if (hit && !_looksGenerative(p)) {
          await _runQuickControlOp('filters.apply', { id: hit[1] });
          _setAiCommandStatus(`Applied the ${hit[2]} filter.`, 'done');
          return;
        }
      }
      // "punchy / pop" → vibrance + a little contrast (a grade, never a repaint).
      if (/\bpunch(?:y|ier)?\b|\bmake\s+it\s+pop\b|\bmore\s+pop\b/.test(p)) {
        await _runQuickControlOp('adjustments.apply', { type: 'vibrance', params: { vibrance: 40 } });
        await _runQuickControlOp('adjustments.apply', { type: 'brightness-contrast', params: { contrast: 14 } });
        _setAiCommandStatus('Added punch.', 'done');
        return;
      }
      // Cinematic / moody / dramatic / dreamy → a deterministic film grade.
      if (/\bcinematic\b|\bmoody\b|\bdramatic\b|\bdreamy\b|\bethereal\b|\batmospheric\b|\bfilmic\b/.test(p)) {
        await _runQuickControlOp('adjustments.apply', { type: 'white-balance', params: { temperature: -16, tint: 8 } });
        await _runQuickControlOp('adjustments.apply', { type: 'brightness-contrast', params: { brightness: -10, contrast: 20 } });
        await _runQuickControlOp('adjustments.apply', { type: 'vibrance', params: { vibrance: -10 } });
        _setAiCommandStatus('Applied a cinematic grade.', 'done');
        return;
      }
      // History: "undo" / "redo" are simple deterministic actions, never a model call.
      if (/\bredo\b/.test(p)) {
        await _runQuickControlOp('history.redo', {});
        _setAiCommandStatus('Redone.', 'done');
        return;
      }
      if (/\b(undo|revert|go\s*back|step\s*back)\b/.test(p)) {
        await _runQuickControlOp('history.undo', {});
        _setAiCommandStatus('Undone.', 'done');
        return;
      }
      // Every toolbar tool is reachable from Quick Edit: "use the eraser tool",
      // "switch to marquee", or just the tool name switches the active tool.
      const toolId = _matchTool(p);
      if (toolId) {
        _clickToolButton(toolId);
        _setAiCommandStatus(`${_TOOLS[toolId]?.label || toolId} tool`, 'done');
        return;
      }
      // Named looks (film / photographer / era / colour style) render as an
      // explicit deterministic grade instead of a random tweak or a full repaint.
      // Content-change looks (neon, Blade Runner, Ghibli, painting, ...) return
      // null here and fall through to the creative repaint just below.
      const _lookRec = lookRecipeSteps(prompt, { strength: _lookStrength() });
      if (_lookRec) {
        _setAiCommandStatus(`Applying ${_lookRec.name} look…`, 'running');
        try {
          for (const step of _lookRec.steps) {
            try { await _runQuickControlOp(step.op, step.params || {}); }
            catch (err) { console.warn('[ge-ai-command] look step failed', step.op, err); }
          }
        } finally {
          _setAiCommandStatus('', '');
        }
        return;
      }
      // Creative / artistic intent ("turn it into a painting", "make it
      // cinematic", "anime style", "make it dramatic") must REPAINT the image
      // with the model. Doing it here (select-all + generative fill) is
      // deterministic and skips the planner's generic vibrance/brightness tweak,
      // which users perceive as "nothing creative".
      if (_looksCreative(p) && !/\b(?:remove|erase|delete|replace)\b/.test(p)) {
        try {
          _setAiCommandStatus('Creating…', 'running');
          await _runQuickControlOp('selection.selectAll', {});
          await _runQuickControlOp('ai.generativeFill', { prompt });
          await _runQuickControlOp('selection.deselect', {});
          _setAiCommandStatus('', '');
          return;
        } catch (err) {
          console.warn('[ge-ai-command] creative repaint failed', err);
          try { await _runQuickControlOp('selection.deselect', {}); } catch (_) {}
          _setAiCommandStatus('', '');
          return false;
        }
      }
      // "rotate/flip the whole image/canvas/photo" targets the whole document
      // (all layers + canvas, like Image > Image Rotation); everything else
      // targets the active layer (like Edit > Transform).
      const wholeImage = /\b(?:whole|entire|full)\s+(?:image|canvas|photo|picture|document)\b/.test(p)
        || /\b(?:rotate|flip|mirror|turn)\s+the\s+(?:whole\s+)?(?:image|canvas|photo|picture|document)\b/.test(p)
        || (/\b(?:canvas|document)\b/.test(p) && /\b(?:rotate|flip|mirror|turn)\b/.test(p));
      const doRotate = async (deg) => {
        await _runQuickControlOp(wholeImage ? 'document.rotate' : 'layer.rotate', { degrees: deg });
      };
      const doFlip = async (axis) => {
        await _runQuickControlOp(wholeImage ? 'document.flip' : 'layer.flip', { axis });
      };
      try {
        const degMatch = p.match(/\b(?:flip|rotate|turn)\b[^a-z0-9]*(90|180|270)\b/);
        if (degMatch) {
          const deg = Number(degMatch[1]);
          await doRotate(deg);
          requestAnimationFrame(() => _setAiCommandStatus(`Rotated ${deg}\u00b0.`, 'done'));
          return;
        }
        if (/\brotate\b.*\b180\b|\bupside\s*down\b/.test(p)) {
          await doRotate(180);
          requestAnimationFrame(() => _setAiCommandStatus('Rotated 180.', 'done'));
          return;
        }
        if (/\brotate\b.*\b(left|ccw|counter)\b|\bturn\s+left\b/.test(p)) {
          await doRotate(270);
          requestAnimationFrame(() => _setAiCommandStatus('Rotated left.', 'done'));
          return;
        }
        if (/\brotate\b|\bturn\s+right\b|\bclockwise\b/.test(p)) {
          await doRotate(90);
          requestAnimationFrame(() => _setAiCommandStatus('Rotated 90.', 'done'));
          return;
        }
        if (/\bflip\b.*\b(vertical|v)\b|\bmirror\b.*\b(vertical|v)\b/.test(p)) {
          await doFlip('v');
          _setAiCommandStatus('Flipped vertical.', 'done');
          return;
        }
        if (/\bflip\b|\bmirror\b/.test(p)) {
          await doFlip('h');
          _setAiCommandStatus('Flipped horizontal.', 'done');
          return;
        }
        // --- Edit ▸ Free Transform (deterministic) ---
        // Photoshop Edit ▸ Free Transform (Ctrl/Cmd+T). "free transform" acts on
        // the active layer; "transform the selection" acts on the marquee's pixel
        // contents. Requires an explicit free-transform / selection phrase so a
        // generative "transform the photo into a painting" still reaches the model.
        if (/\bfree[-\s]*transform\b/.test(p)
          || (/\btransform\b/.test(p) && /\b(?:selection|selected|marquee)\b/.test(p))) {
          if (/\b(?:selection|selected|marquee)\b/.test(p) && state.wandMask && typeof _startSelectionTransform === 'function') {
            _startSelectionTransform();
            _setAiCommandStatus('Transforming the selection. Drag the handles, then press Enter.', 'done');
          } else {
            await _runQuickControlOp('transform.start', {});
            _setAiCommandStatus('Started a free transform. Drag the handles, then press Enter.', 'done');
          }
          return;
        }
        // --- Layer ▸ Combine (unite / subtract / intersect / exclude) ---
        // Photoshop Layer ▸ Combine Shapes boolean. Requires an explicit combine
        // verb AND a shape noun so it never collides with "merge down" / "flatten"
        // (handled by the layer-visibility block below) or plain "subtract".
        if (/\b(?:unite|combine|merge|intersect|exclude|subtract)\b[^.]*\b(?:shapes?|rectangles?|ellipses?|circles?)\b/.test(p)) {
          const _combineShapes = (state.layers || []).filter((l) => l && (l.kind === 'shape' || l.shape));
          if (_combineShapes.length < 2) {
            _setAiCommandStatus('Add at least two shapes to combine.', '');
            return;
          }
          const _combineOp = /\bintersect\b/.test(p) ? 'intersect'
            : /\bexclude\b/.test(p) ? 'exclude'
            : (/\bsubtract\b/.test(p) || /\bminus\b/.test(p)) ? 'subtract'
            : 'unite';
          const _cOrder = new Map(state.layers.map((l, i) => [l.id, i]));
          _combineShapes.sort((a, b) => (_cOrder.get(a.id) ?? 0) - (_cOrder.get(b.id) ?? 0));
          const _cOffsets = _combineShapes.map((l) => state.layerOffsets.get(l.id) || { x: 0, y: 0 });
          const _cResult = _combineLayers(_combineShapes, _combineOp, { width: state.imgWidth, height: state.imgHeight, offsets: _cOffsets });
          if (_cResult) {
            const _cBase = _combineShapes[0];
            _saveState('Combine shapes');
            _cBase.kind = 'raster';
            _cBase.text = null;
            _cBase.shape = null;
            _cBase.canvas.width = state.imgWidth;
            _cBase.canvas.height = state.imgHeight;
            _cBase.ctx = _cBase.canvas.getContext('2d');
            _cBase.ctx.clearRect(0, 0, _cBase.canvas.width, _cBase.canvas.height);
            _cBase.ctx.drawImage(_cResult, 0, 0);
            state.layerOffsets.set(_cBase.id, { x: 0, y: 0 });
            const _cRemove = new Set(_combineShapes.slice(1).map((l) => l.id));
            state.layers = state.layers.filter((l) => !_cRemove.has(l.id));
            if (state.layers[0]?.id !== _cBase.id) state.layers = [_cBase, ...state.layers.filter((l) => l.id !== _cBase.id)];
            state.selectedLayerIds = [_cBase.id];
            state.activeLayerId = _cBase.id;
            composite();
            _renderLayerPanel();
            _setAiCommandStatus(`Combined the shapes (${_combineOp}).`, 'done');
          } else {
            _setAiCommandStatus('Could not combine those shapes.', '');
          }
          return;
        }
        // --- Rasterize (Layer ▸ Rasterize) ---
        // "rasterize the text/shape/logo" quotes a live text/shape/placed layer;
        // bake it to pixels. Routed here (independent of the layer-word guard
        // below) so it never falls through to the image model.
        if (/\brasteri[sz]e\b/.test(p)) {
          await _runQuickControlOp('layers.rasterize', {});
          _setAiCommandStatus('Rasterized the layer.', 'done');
          return;
        }
        // --- Layer ▸ Layer Mask (deterministic) ---
        // "add a layer mask" / "mask the selection" — Photoshop's Layer ▸
        // Layer Mask ▸ Reveal/Hide Selection. Requires an explicit mask word so
        // it never collides with the Filter "unsharp mask" (matched earlier) or
        // the layer-visibility branch below.
        if (/\bmask\b/.test(p)) {
          if (/\b(?:remove|delete|discard|drop)\b/.test(p)) {
            await _runQuickControlOp('layers.removeMask', {});
            _setAiCommandStatus('Removed the layer mask.', 'done');
            return;
          }
          if (/\bapply\b|\bbake\b/.test(p)) {
            await _runQuickControlOp('layers.applyMask', {});
            _setAiCommandStatus('Applied the layer mask.', 'done');
            return;
          }
          if (/\binvert\b|\binverse\b/.test(p)) {
            await _runQuickControlOp('mask.invert', {});
            _setAiCommandStatus('Inverted the layer mask.', 'done');
            return;
          }
          if (/\bfeather\b|\bsoften\b/.test(p)) {
            const _mAmt = p.match(/\b(?:by\s+)?(\d{1,3})\s*(?:px|pixels?)?\b/);
            const _mRadius = _mAmt ? Math.max(0, Math.round(Number(_mAmt[1]))) : 8;
            await _runQuickControlOp('mask.feather', { radius: Math.min(100, _mRadius) });
            _setAiCommandStatus('Feathered the layer mask.', 'done');
            return;
          }
          if (/\b(?:add|create|make|new|reveal|show|hide|mask|conceal)\b/.test(p)) {
            const _mHide = /\b(?:hide|conceal|mask\s*out|mask\s*away|invert)\b/.test(p) && !/\breveal\b|\bshow\b/.test(p);
            await _runQuickControlOp('layers.addMaskFromSelection', _mHide ? { invert: true } : {});
            _setAiCommandStatus(_mHide ? 'Added a layer mask (hiding the selection).' : 'Added a layer mask (revealing the selection).', 'done');
            return;
          }
        }
        // --- Layer ▸ Opacity (Photoshop Layers-panel Opacity field, deterministic) ---
        // "set the layer opacity to 50%" / "make it 30% opaque" / "make the layer
        // 60% transparent". Requires an opacity word AND a number, so a bare
        // "50%" or a tone request ("make it darker") is unaffected.
        {
          const _opWord = /\b(?:opacity|opaque|transparen(?:t|cy))\b/.test(p);
          const _opNum = p.match(/(\d{1,3})\s*(?:%|percent)?/);
          if (_opWord && _opNum && !_looksGenerative(p)) {
            const _pct = Math.max(0, Math.min(100, Number(_opNum[1])));
            const _val = /\btransparen(?:t|cy)\b/.test(p) ? (100 - _pct) / 100 : _pct / 100;
            await _runQuickControlOp('layers.setOpacity', { opacity: _val });
            _setAiCommandStatus(`Set the layer opacity to ${Math.round(_val * 100)}%.`, 'done');
            return;
          }
        }
        // --- Layer ▸ Blend Mode (Photoshop Layers-panel blend dropdown, deterministic) ---
        // "set the blend mode to multiply" / "change the blending to screen".
        // Needs the word "blend" AND a known mode name, so an Image ▸ Mode request
        // ("make it grayscale") or a tone prompt ("make it darker") is unaffected.
        if (/\bblend(?:ing)?\b/.test(p) && !_looksGenerative(p)) {
          const _BLEND = [
            ['linear dodge', 'linear-dodge'], ['linear burn', 'linear-burn'],
            ['darker color', 'darker-color'], ['darker colour', 'darker-color'],
            ['lighter color', 'lighter-color'], ['lighter colour', 'lighter-color'],
            ['vivid light', 'vivid-light'], ['linear light', 'linear-light'],
            ['pin light', 'pin-light'], ['hard mix', 'hard-mix'],
            ['color dodge', 'color-dodge'], ['colour dodge', 'color-dodge'],
            ['color burn', 'color-burn'], ['colour burn', 'color-burn'],
            ['hard light', 'hard-light'], ['soft light', 'soft-light'],
            ['source over', 'source-over'],
            ['multiply', 'multiply'], ['screen', 'screen'], ['overlay', 'overlay'],
            ['darken', 'darken'], ['lighten', 'lighten'],
            ['difference', 'difference'], ['exclusion', 'exclusion'],
            ['luminosity', 'luminosity'], ['saturation', 'saturation'],
            ['color', 'color'], ['colour', 'color'],
            ['subtract', 'subtract'], ['divide', 'divide'], ['dissolve', 'dissolve'],
            ['add', 'linear-dodge'], ['normal', 'source-over'],
          ];
          const _hit = _BLEND.find(([word]) => new RegExp(`\\b${word.replace(/ /g, '\\s+')}\\b`).test(p));
          if (_hit) {
            await _runQuickControlOp('layers.setBlend', { blendMode: _hit[1] });
            _setAiCommandStatus(`Set the layer blend mode to ${_hit[1].replace(/-/g, ' ')}.`, 'done');
            return;
          }
        }
        // --- Layer management commands ---
        // A layer-style / effect request ("add a stroke to the layer") mentions
        // "layer" but is not a management command — let it fall through to the
        // keyword planner that emits layers.addStyle.
        const _styleOrEffect = /\b(stroke|outline|drop\s*shadow|shadow|overlay|glow|bevel|emboss|color\s*overlay|colour\s*overlay|gradient\s*map|blur|sharpen|vignette|effect|filter|align)\b/.test(p);
        if (!_styleOrEffect && (/\blayers?\b/.test(p) || /\bflatten\b|\bmerge\s+down\b|\bun\s*group\b/.test(p))) {
          const rm = p.match(/\b(?:rename|call)\b[^]*?\blayers?\b\s*(?:to|as)?\s*(.+)$/);
          if (rm) {
            const nm = rm[1].trim().replace(/^["']|["']$/g, '');
            if (nm) {
              await _runQuickControlOp('layers.rename', { name: nm });
              _setAiCommandStatus(`Renamed layer to “${nm}”.`, 'done');
              return;
            }
          }
          if (/\bun\s*group\b/.test(p)) {
            await _runQuickControlOp('layers.ungroup', {});
            _setAiCommandStatus('Ungrouped.', 'done');
            return;
          }
          if (/\bgroup\b/.test(p) && !/\bun\s*group\b/.test(p)) {
            await _runQuickControlOp('layers.group', {});
            _setAiCommandStatus('Grouped the selected layers.', 'done');
            return;
          }
          if (/\bflatten\b|\bmerge\s+all\b|\bmerge\s+everything\b/.test(p)) {
            await _runQuickControlOp('layers.flatten', {});
            _setAiCommandStatus('Flattened the image.', 'done');
            return;
          }
          if (/\bmerge\b/.test(p)) {
            await _runQuickControlOp('layers.mergeDown', {});
            _setAiCommandStatus('Merged the layer down.', 'done');
            return;
          }
          if (/\b(hide|hidden|invisible)\b/.test(p)) {
            await _runQuickControlOp('layers.setVisibility', { visible: false });
            _setAiCommandStatus('Hid the layer.', 'done');
            return;
          }
          if (/\b(show|unhide|visible|reveal)\b/.test(p)) {
            await _runQuickControlOp('layers.setVisibility', { visible: true });
            _setAiCommandStatus('Showed the layer.', 'done');
            return;
          }
          if (/\btoggle\b/.test(p)) {
            await _runQuickControlOp('layers.setVisibility', {});
            _setAiCommandStatus('Toggled layer visibility.', 'done');
            return;
          }
          if (/\b(duplicate|copy|clone|replicate)\b/.test(p)) {
            await _runQuickControlOp('layers.duplicate', {});
            _setAiCommandStatus('Duplicated the layer.', 'done');
            return;
          }
          if (/\b(delete|remove|drop|trash|discard)\b/.test(p) && !/\b(bg|background)\b/.test(p)) {
            await _runQuickControlOp('layers.delete', {});
            _setAiCommandStatus('Deleted the layer.', 'done');
            return;
          }
          const reorder = (/\b(new|add|create|make|blank|empty)\b/.test(p)) ? null : _layerReorderDirection(p);
          if (reorder) {
            await _runQuickControlOp('layers.reorder', { direction: reorder });
            _setAiCommandStatus(`Moved the layer ${reorder}.`, 'done');
            return;
          }
          const adj = _detectAdjustmentType(p);
          if (adj) {
            await _runQuickControlOp('layers.addAdjustment', { type: adj });
            _setAiCommandStatus(`Added a ${adj.replace(/-/g, ' ')} layer.`, 'done');
            return;
          }
          if (/\b(new|add|create|make|blank|empty)\b/.test(p)) {
            await _runQuickControlOp('layers.addRaster', {});
            _setAiCommandStatus('Added a new layer.', 'done');
            return;
          }
        }
        if (!/\b(text|title|caption|font|heading|subtitle)\b/.test(p)
          && /\b(upscale|higher\s*res|increase\s*resolution|bigger|2x|4x)\b/.test(p)) {
          // Use the real upscale op (Real-ESRGAN, basic-upscale fallback). The
          // old code clicked a #ge-upscale-ai button that no longer exists, so
          // every upscale prompt failed with an availability error.
          const scale = /\b4x\b|\b4\s*x\b|\bquadruple\b/.test(p) ? 4 : 2;
          _setAiCommandStatus('Upscaling image...', 'running');
          await _runQuickControlOp('ai.generativeUpscale', { scale });
          _setAiCommandStatus('Upscale finished.', 'done');
          return;
        }
        if (/\b(denoise|noise|grain|grainy|clean\s*up)\b/.test(p)) {
          _setAiCommandStatus('Denoising image...', 'running');
          await _applyImageTool('/api/image/denoise', { strength: 0.55 }, 'Denoised', runBtn, { busyLabel: 'Denoising...' });
          _setAiCommandStatus('Added denoised layer.', 'done');
          return;
        }
        // --- Portrait looks (deterministic, region-aware) ---
        // Specific portrait attributes must reach their handler rather than the
        // blanket "enhance face" AI pass further down.
        if (/\bteeth\b/.test(p) && /\b(whiten|white|whiter|bright|brighten|yellow|smile)\b/.test(p)) {
          await _runQuickControlOp('retouch.teeth', {});
          _setAiCommandStatus('Whitened the teeth.', 'done');
          return;
        }
        if (/\beyes?\b/.test(p) && /\b(bright|brighten|whiten|white|clear|sparkle|pop|catch\s*light)\b/.test(p)) {
          try { await _runQuickControlOp('selection.samText', { text: 'eyes' }); }
          catch (_) { try { await _runQuickControlOp('selection.face', {}); } catch (_) {} }
          await _runQuickControlOp('adjustments.applyMasked', { brightness: 18, contrast: 8 });
          _setAiCommandStatus('Brightened the eyes.', 'done');
          return;
        }
        if (/\b(shine|shiny|shinier|oily|oil|glossy|greasy|dewy|sweaty|glare|reflection)\b/.test(p)) {
          try { await _runQuickControlOp('selection.face', {}); } catch (_) {}
          await _runQuickControlOp('adjustments.apply', { type: 'shadows-highlights', params: { highlights: -40, shadows: 8 } });
          _setAiCommandStatus('Reduced the shine.', 'done');
          return;
        }
        if (/\b(warm|warmer|warmth)\b/.test(p) && !_looksGenerative(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'white-balance', params: { temperature: 22 } });
          _setAiCommandStatus('Warmed the photo.', 'done');
          return;
        }
        if (/\b(cool|cooler|colder|moody|teal)\b/.test(p) && !_looksGenerative(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'white-balance', params: { temperature: -22 } });
          _setAiCommandStatus('Cooled the photo.', 'done');
          return;
        }
        if (/\b(brighten|brighter|lighten|exposure|too\s+dark|backlit|well[-\s]*lit)\b/.test(p) && !_looksGenerative(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'brightness-contrast', params: { brightness: 14, contrast: 4 } });
          _setAiCommandStatus('Brightened the photo.', 'done');
          return;
        }
        if (/\b(darken|darker|dimmer|reduce\s+exposure|too\s+bright)\b/.test(p) && !_looksGenerative(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'brightness-contrast', params: { brightness: -12, contrast: 4 } });
          _setAiCommandStatus('Darkened the photo.', 'done');
          return;
        }
        const _portraitAttr = /\b(warm|cool|golden|bright|dark|exposure|shine|shiny|oily|glossy|teeth|eyes?|skin|smooth|blemish|acne|pores|sharpen|contrast|vivid|hdr|vintage|glow|blur|soft)\b/.test(p);
        if (/\b(face|portrait|selfie)\b/.test(p) && !_portraitAttr) {
          _setAiCommandStatus('Enhancing face/portrait...', 'running');
          await _applyImageTool('/api/image/enhance-face', {}, 'Enhanced Face', runBtn, { busyLabel: 'Enhancing...' });
          _setAiCommandStatus('Added enhanced layer.', 'done');
          return;
        }
        if (/\b(skin|complexion|retouch|blemishes?|acne|pores|blackheads?)\b/.test(p)) {
          await _runQuickControlOp('retouch.skin', {
            smooth: 24,
            opacity: 0.85,
            blemish: /\bblemi\w*|acne|pores|blackheads?\b/.test(p),
          });
          _setAiCommandStatus('Smoothed the skin.', 'done');
          return;
        }
        if (/\b(sharpen|sharp|crisp|clearer)\b/.test(p)) {
          await _runQuickControlOp('filters.apply', { id: 'sharpen' });
          _setAiCommandStatus('Sharpened.', 'done');
          return;
        }

        // --- AI fill: fill the empty/transparent parts of the canvas with
        //     generated content (deterministic empty-region mask + inpaint). ---
        const _extendAsk = /\b(?:extend|expand|outpaint|wider|taller|aspect|ratio)\b|\d{1,2}\s*[:\-x]\s*\d{1,2}\b/i.test(p);
        const _fillRegion = /\b(?:sky|clouds?|background|foreground|subject|water|mountains?|trees?|grass|field|meadow|person|face|portrait)\b/i.test(p);
        if ((/\b(?:ai|generative)\s*fill\b|\boutpaint\b/i.test(p) && !_extendAsk && !_fillRegion)
          || (/\bfill\b[^.]*\b(?:empty|gap|gaps|blank|missing|transparent|rest|remainder)\b/i.test(p) && !_fillRegion)
          || /\b(?:complete|finish)\s+the\s+(?:canvas|image|photo|picture)\b/i.test(p)) {
          _setAiCommandStatus('Filling with AI…', 'running');
          try {
            await _runQuickControlOp('ai.fillEmpty', { prompt: 'continue the surrounding scene and lighting naturally into the empty area' });
            _setAiCommandStatus('', '');
          } catch (err) {
            _setAiCommandStatus(`Could not fill — ${err && err.message ? err.message : 'failed'}`, 'error');
          }
          return;
        }

        // --- Fill / paint bucket (deterministic, no model call) ---
        const FILL_WORDS = 'red|blue|green|yellow|orange|purple|pink|black|white|grey|gray|cyan|magenta|brown|teal|#[0-9a-fA-F]{3,6}';
        const fillWith = p.match(new RegExp(`\\bfill\\b[^.]*?\\bwith\\s+(${FILL_WORDS})\\b`, 'i'))
          || p.match(new RegExp(`\\b(?:paint|flood\\s*fill|flood-fill|bucket)\\b[^.]*?\\b(${FILL_WORDS})\\b`, 'i'))
          || p.match(new RegExp(`\\bfill\\b[^.]*?\\b(${FILL_WORDS})\\b`, 'i'));
        // Photoshop Edit ▸ Fill ▸ Contents: "fill with the foreground/background
        // colour". Requires an explicit "with/using the …" so it never collides
        // with a background *region* phrase ("fill the background with blue").
        const _fillFgBg = /\b(?:with|using)\s+(?:the\s+)?foreground(?:\s*colou?r)?\b/.test(p) ? (state.color || '#000000')
          : /\b(?:with|using)\s+(?:the\s+)?background(?:\s*colou?r)?\b/.test(p) ? (state.bgColor || '#ffffff') : null;
        // A "fill the canvas" request must NOT swallow a generative extend/expand
        // ("extend the canvas to 16:9 with generative fill") — that needs the model.
        const _fillIsGenerative = /\b(?:extend|expand|generative|genfill|outpaint|aspect|ratio)\b|\d+\s*:\s*\d+/.test(p);
        if (!_fillIsGenerative && (/\bfill\b|\bflood\s*fill\b|\bpaint\s*bucket\b/.test(p)) && /\b(?:canvas|whole|entire|everything|all|layer)\b/.test(p)) {
          // "fill the canvas/layer" — fill everything, defaulting to the current
          // foreground colour when the prompt names no colour (e.g. the
          // "Fill canvas" suggestion inserts "fill the canvas with ").
          const fillAllColor = fillWith ? _colorForName(fillWith[1]) : (_fillFgBg || state.color || '#000000');
          await _runQuickControlOp('selection.selectAll', {});
          await _runQuickControlOp('selection.fill', { color: fillAllColor });
          await _runQuickControlOp('selection.deselect', {});
          _setAiCommandStatus('Filled the canvas.', 'done');
          return;
        }
        if (/\bfill\b|\bflood\s*fill\b|\bpaint\s*bucket\b/.test(p) && (fillWith || _fillFgBg)) {
          const color = fillWith ? _colorForName(fillWith[1]) : _fillFgBg;
          if (/\bselection\b|\bselected\b/.test(p) && state.wandMask) {
            // Photoshop Edit ▸ Fill: fill only the active selection.
            await _runQuickControlOp('selection.fill', { color });
            _setAiCommandStatus('Filled the selection.', 'done');
            return;
          }
          if (/\bsky\b/.test(p)) {
            await _runQuickControlOp('selection.sky', {});
            await _runQuickControlOp('selection.fill', { color });
            _setAiCommandStatus('Filled the sky.', 'done');
            return;
          }
          if (/\bbackground\b/.test(p)) {
            await _runQuickControlOp('selection.background', {});
            await _runQuickControlOp('selection.fill', { color });
            _setAiCommandStatus('Filled the background.', 'done');
            return;
          }
          if (/\bsubject\b|\bperson\b|\bpeople\b/.test(p)) {
            await _runQuickControlOp('selection.subject', { label: 'person' });
            await _runQuickControlOp('selection.fill', { color });
            _setAiCommandStatus('Filled the subject.', 'done');
            return;
          }
          const regionColor = p.match(new RegExp(`\\b(?:the\\s+)?(${FILL_WORDS})\\s+(?:area|region|part|background|section|block)\\b`, 'i'));
          const layer = activeLayer();
          if (regionColor && layer) {
            const pt = _findColorPoint(layer, _namedRgb(regionColor[1]));
            if (pt) {
              await _runQuickControlOp('fill.flood', { x: pt.x, y: pt.y, color, tolerance: 60 });
              _setAiCommandStatus('Filled the area.', 'done');
              return;
            }
          }
          if (layer) {
            if (_fillFgBg) {
              // Edit ▸ Fill with an explicit foreground/background colour and no
              // selection: fill the whole layer so the status can name the exact
              // colour that was used.
              await _runQuickControlOp('selection.selectAll', {});
              await _runQuickControlOp('selection.fill', { color });
              await _runQuickControlOp('selection.deselect', {});
              const _fgBgLabel = /\bbackground\b/.test(p) ? 'background' : 'foreground';
              _setAiCommandStatus(`Filled the layer with the ${_fgBgLabel} colour (${color}).`, 'done');
              return;
            }
            await _runQuickControlOp('fill.flood', { x: Math.round(layer.canvas.width / 2), y: Math.round(layer.canvas.height / 2), color, tolerance: 40 });
            _setAiCommandStatus('Filled from the centre.', 'done');
            return;
          }
        }

        // --- Layer ▸ Select ▸ All Layers (deterministic) ---
        // Photoshop Layer ▸ Select ▸ All Layers. Requires an explicit layer noun
        // so a plain "select all" still means the pixel marquee (handled by the
        // selection block just below); clicking the real button runs the same
        // multi-select + re-render as the Layer menu item.
        if (/\bselect\b[^.]*\b(?:all|every|everything)\b[^.]*\blayers?\b/.test(p)) {
          document.getElementById('ge-select-all-layers')?.click();
          _setAiCommandStatus('Selected all layers.', 'done');
          return;
        }

        // --- Image ▸ Adjustments ▸ Invert (Cmd/Ctrl+I, deterministic) ---
        // Colour-inverts the active layer. Requires an explicit colour/image noun
        // so "invert the selection" still routes to Select ▸ Inverse (handled by
        // the selection block just below). Sits before it so the plain "invert"
        // keyword cannot hijack an image invert.
        if (/\binvert\b[^.]*\b(?:colou?rs?|tones?|image|photo|picture)\b/.test(p)
          || /\b(?:colou?rs?|image|photo|picture)\b[^.]*\binvert\b/.test(p)) {
          await _runQuickControlOp('adjustments.apply', { type: 'invert' });
          _setAiCommandStatus('Inverted the colours.', 'done');
          return;
        }

        // --- Layer ▸ Layer Style effects (deterministic, no model call) ---
        // Photoshop's one-click Layer ▸ Layer Style ▸ Drop Shadow / Stroke / Outer
        // Glow / Color Overlay. The layer-management block above deliberately lets
        // these fall through to the keyword planner, so route the unambiguous ones
        // straight to the non-destructive style op. Each needs a specific noun (and
        // an add-ish verb for the shadow/glow/stroke cases) so a plain "shadow" /
        // "stroke" filter word cannot hijack an unrelated edit.
        {
          const _STYLE_COLOURS = 'red|blue|green|yellow|orange|purple|pink|black|white|grey|gray|cyan|magenta|brown|teal|#[0-9a-fA-F]{3,6}';
          const _addVerb = /\b(?:add|apply|give|put|create|cast|with)\b/.test(p);
          let styleType = null;
          if (/\bcolou?r\s*overlay\b/.test(p)) styleType = 'color-overlay';
          else if (/\bgradient\s*overlay\b/.test(p)) styleType = 'gradient-overlay';
          else if (/\bdrop\s*shadow\b/.test(p)
            || (_addVerb && /\bshadow\b(?!\s*(?:detail|recovery|highlight|highlights))/i.test(p))) styleType = 'drop-shadow';
          else if (_addVerb && /\b(?:outer\s*)?glow\b/.test(p)) styleType = 'outer-glow';
          else if (_addVerb && /\b(?:stroke|outline)\b/.test(p)) styleType = 'stroke';
          if (styleType && !_looksGenerative(p)) {
            let params = {};
            if (styleType !== 'drop-shadow') {
              const cm = p.match(new RegExp(`\\b(${_STYLE_COLOURS})\\b`));
              const col = cm ? _colorForName(cm[1]) : null;
              if (col) params = { color: col };
            }
            await _runQuickControlOp('layers.addStyle', { type: styleType, params });
            _setAiCommandStatus(`Added a ${styleType.replace(/-/g, ' ')}.`, 'done');
            return;
          }
        }

        // --- Selection commands (deterministic, no model call) ---
        if (/\bselect\b|\bselection\b|\bdeselect\b|\binvert\b|\binverse\b|\breselect\b/.test(p)) {
          // Photoshop Select ▸ Reselect (Cmd/Ctrl+Shift+D): bring back the most
          // recently dismissed selection. Checked first, because "reselect" is the
          // only place the standalone word appears and it must not fall through.
          if (/\breselect\b|\bbring\s+back\s+(?:the\s+)?selection\b|\brestore\s+(?:the\s+)?selection\b/.test(p)) {
            if (_reselectSelection()) _setAiCommandStatus('Reselected the last selection.', 'done');
            else _setAiCommandStatus('There is nothing to reselect yet.', '');
            return;
          }
          // Photoshop Select ▸ Save Selection: remember the current marquee under a
          // name ("…as sky") so Select ▸ Load Selection can bring it back later.
          // Falls back to an auto-numbered name; reports a hint when nothing is
          // selected rather than escalating to the model.
          if (/\b(?:save|store)\b/.test(p)) {
            const nm = p.match(/\b(?:as|named?|called)\s+([^.,;]+?)\s*$/i);
            const name = nm ? nm[1].trim() : '';
            if (_saveNamedSelection(name)) {
              const count = (state.savedSelections || []).length;
              _setAiCommandStatus(`Saved the selection as “${name || `Selection ${count}`}”.`, 'done');
            } else {
              _setAiCommandStatus('There is no active selection to save.', '');
            }
            return;
          }
          // Photoshop Select ▸ Load Selection: bring back a previously saved
          // marquee ("load the selection as sky"). Resolve by name ("…as sky" or
          // "load the sky selection"); with no name, fall back to the only saved
          // selection, else the most recent one.
          if (/\bload\b/.test(p)) {
            const saved = state.savedSelections || [];
            if (!saved.length) {
              _setAiCommandStatus('There are no saved selections to load yet.', '');
              return;
            }
            let name = '';
            const nm = p.match(/\b(?:as|named?|called)\s+([^.,;]+?)\s*$/i);
            if (nm) name = nm[1].trim();
            if (!name) {
              const m2 = p.match(/\bload\s+(?:the\s+|my\s+)?([a-z0-9 _-]+?)\s+selection\b/i);
              if (m2) name = m2[1].trim();
            }
            const lc = name.toLowerCase();
            let target = name
              ? saved.find(s => s.name.toLowerCase() === lc) || saved.find(s => lc.includes(s.name.toLowerCase()))
              : null;
            if (!target && saved.length === 1) target = saved[0];
            if (!target) target = saved[saved.length - 1];
            if (_loadNamedSelection(target.id)) {
              _setAiCommandStatus(`Loaded the “${target.name}” selection.`, 'done');
            } else {
              _setAiCommandStatus('Could not load that selection.', '');
            }
            return;
          }
          if (/\bselect\s+(?:all|everything)\b|\bselect\s+the\s+(?:whole|entire)\b|\ball\b/.test(p) && /\bselect\b/.test(p)) {
            await _runQuickControlOp('selection.selectAll', {});
            _setAiCommandStatus('Selected all.', 'done');
            return;
          }
          if (/\bdeselect\b|\bclear\s+(?:the\s+)?selection\b|\bremove\s+(?:the\s+)?selection\b/.test(p)) {
            await _runQuickControlOp('selection.deselect', {});
            _setAiCommandStatus('Deselected.', 'done');
            return;
          }
          if (/\binvert\b|\binverse\b/.test(p)) {
            await _runQuickControlOp('selection.invert', {});
            _setAiCommandStatus('Inverted the selection.', 'done');
            return;
          }
          // Photoshop Select ▸ Modify: Feather / Expand / Contract. Parse an
          // optional pixel amount ("by 20px", "20 pixels"); fall back to the
          // Photoshop-style defaults (feather 8, expand/contract 4).
          const _selAmount = (def) => {
            const m = p.match(/\b(?:by\s+)?(\d{1,3})\s*(?:px|pixels?)?\b/);
            return m ? Math.max(0, Math.round(Number(m[1]))) : def;
          };
          if (/\bfeather\b|\bsoften\b/.test(p)) {
            const radius = Math.min(100, _selAmount(8));
            await _runQuickControlOp('selection.feather', { radius });
            _setAiCommandStatus(`Feathered the selection by ${radius}px.`, 'done');
            return;
          }
          if (/\bexpand\b|\bgrow\b|\benlarge\b|\bbigger\b/.test(p)) {
            const amount = Math.min(64, _selAmount(4));
            await _runQuickControlOp('selection.expand', { amount });
            _setAiCommandStatus(`Expanded the selection by ${amount}px.`, 'done');
            return;
          }
          if (/\bcontract\b|\bshrink\b|\btighten\b|\breduce\b/.test(p)) {
            const amount = Math.min(64, _selAmount(4));
            await _runQuickControlOp('selection.contract', { amount });
            _setAiCommandStatus(`Contracted the selection by ${amount}px.`, 'done');
            return;
          }
          // Select ▸ Modify ▸ Border: a ring of the selection edge (half inside,
          // half outside), and Smooth: rounds the selection corners. Both are
          // deterministic mask operations from the shared refine pipeline.
          if (/\bborder\b/.test(p)) {
            const base = _selectionMaskAsDocument({ materializeLasso: true });
            if (!base) { _setAiCommandStatus('There is no active selection to border.', ''); return; }
            const width = Math.min(100, Math.max(1, _selAmount(5)));
            _saveState('Border selection');
            state.wandMask = _refineSelectionMask(base, { border: width });
            state.wandMaskSpace = 'document';
            state.wandMaskVisible = true;
            composite();
            _setAiCommandStatus(`Added a ${width}px border to the selection.`, 'done');
            return;
          }
          if (/\bsmooth\b/.test(p)) {
            const base = _selectionMaskAsDocument({ materializeLasso: true });
            if (!base) { _setAiCommandStatus('There is no active selection to smooth.', ''); return; }
            const amount = Math.min(50, Math.max(1, _selAmount(4)));
            _saveState('Smooth selection');
            state.wandMask = _refineSelectionMask(base, { smooth: amount });
            state.wandMaskSpace = 'document';
            state.wandMaskVisible = true;
            composite();
            _setAiCommandStatus(`Smoothed the selection by ${amount}px.`, 'done');
            return;
          }
          // Edit ▸ Cut (Cmd/Ctrl+X) and Edit ▸ Clear (Delete): cut copies then
          // removes the selection pixels; clear just removes them.
          if (/\bcut\b/.test(p)) {
            await _runQuickControlOp('selection.copy', { cut: true });
            _setAiCommandStatus('Cut the selection.', 'done');
            return;
          }
          if (/\bdelete\b/.test(p)) {
            await _runQuickControlOp('selection.delete', {});
            _setAiCommandStatus('Deleted the selection.', 'done');
            return;
          }
          if (/\bsubject\b|\bperson\b|\bpeople\b/.test(p)) {
            await _runQuickControlOp('selection.subject', { label: 'person' });
            _setAiCommandStatus('Selected the subject.', 'done');
            return;
          }
          if (/\bsky\b/.test(p)) {
            await _runQuickControlOp('selection.sky', {});
            _setAiCommandStatus('Selected the sky.', 'done');
            return;
          }
          if (/\bbackground\b/.test(p)) {
            await _runQuickControlOp('selection.background', {});
            _setAiCommandStatus('Selected the background.', 'done');
            return;
          }
        }

        // --- Align (deterministic) ---
        // Skip when the prompt also asks to add text (e.g. "add a subtitle and
        // align it") so the keyword planner adds the text before aligning.
        const alignWantsText = /\b(?:add|create|write|put|insert)\b[^.]*\b(?:title|caption|label|text|word|subtitle)\b/.test(p)
          || /\bwith\s+the\s+(?:text|title|word|caption|label)\b/.test(p);
        const alignM = p.match(/\balign\b[^.]*?\b(centre|center|left|right|top|middle|bottom)\b/);
        if (/\balign\b/.test(p) && alignM && !alignWantsText) {
          const raw = alignM[1].toLowerCase();
          const mode = raw === 'centre' ? 'center' : raw === 'middle' ? 'center' : raw;
          await _runQuickControlOp('layers.align', { mode });
          _setAiCommandStatus(`Aligned ${raw}.`, 'done');
          return;
        }

        // --- Type ▸ Warp (deterministic) ---
        // Photoshop's Warp Text. A style word ("arch/wave/bulge/…") only counts
        // when the prompt also names text, so "wave" alone (e.g. a photo request)
        // isn't mistaken for a warp.
        const _warpWord = /\bwarp(?:ed)?\b/.test(p);
        const _warpStyleHit = /\b(?:arc|arch|arched|bulge|flag|wave|rise|fisheye|inflate|squeeze|twist)\b/.test(p);
        const _warpTextWord = /\b(?:text|title|caption|heading|word|lettering|type)\b/.test(p);
        if ((_warpWord || (_warpStyleHit && _warpTextWord)) && !/\b(?:add|create|write|put|insert)\b/.test(p)) {
          let style = 'arc';
          if (/\bremove\b|\bclear\b|\bundo\b|\bnone\b|\breset\b|\bstraighten\b|\bun-?warp\b/.test(p)) style = 'none';
          else if (/\barch/.test(p)) style = 'arch';
          else if (/\bbulge\b|\bballoon\b/.test(p)) style = 'bulge';
          else if (/\binflate\b/.test(p)) style = 'inflate';
          else if (/\bsqueeze\b/.test(p)) style = 'squeeze';
          else if (/\bfisheye\b/.test(p)) style = 'fisheye';
          else if (/\bwave\b/.test(p)) style = 'wave';
          else if (/\brise\b/.test(p)) style = 'rise';
          else if (/\btwist\b/.test(p)) style = 'twist';
          else if (/\bflag\b/.test(p)) style = 'flag';
          else if (/\barc\b/.test(p)) style = 'arc';
          const _wAm = p.match(/\b(?:by|amount|to)\s*(-?\d{1,3})\b/);
          const _wAmount = style === 'none' ? 0 : (_wAm ? Math.max(-100, Math.min(100, Math.round(Number(_wAm[1])))) : 50);
          const _wLayer = (state.layers || []).slice().reverse().find((l) => l && l.kind === 'text' && l.text);
          if (!_wLayer) {
            _setAiCommandStatus('There is no text layer to warp.', '');
            return;
          }
          _saveState('Warp text');
          _rerenderTextLayer(_wLayer, { ..._wLayer.text, warp: style, warpAmount: _wAmount });
          _renderLayerPanel();
          _setAiCommandStatus(style === 'none' ? 'Removed the text warp.' : `Warped the text (${style}).`, 'done');
          return;
        }

        // --- Text edit (deterministic) ---
        if (/\btext\b|\btitle\b|\bcaption\b|\bfont\b|\bheading\b/.test(p) && !/\b(add|create|write|put|insert)\b/.test(p)) {
          const tp = {};
          if (/\b(bigger|larger|increase|grow|enlarge)\b/.test(p)) tp.size = 96;
          else if (/\b(smaller|reduce|decrease|shrink|tiny)\b/.test(p)) tp.size = 28;
          const cm = p.match(new RegExp(`\\b(${FILL_WORDS})\\b`, 'i'));
          if (cm) tp.color = _colorForName(cm[1]);
          if (Object.keys(tp).length) {
            await _runQuickControlOp('text.edit', tp);
            _setAiCommandStatus('Updated the text.', 'done');
            return;
          }
        }

        // --- Crop to the active selection (Image ▸ Crop) ---
        if (/\bcrop\b/.test(p) && /\bselection\b|\bselected\b/.test(p) && state.wandMask) {
          const b = _selectionBounds(state.wandMask, state.imgWidth, state.imgHeight);
          if (b) {
            await _runQuickControlOp('document.crop', { x: b.x, y: b.y, width: b.width, height: b.height });
            _setAiCommandStatus(`Cropped to the selection (${b.width}×${b.height}).`, 'done');
            return;
          }
        }

        // --- Crop to a named aspect ratio (deterministic) ---
        // "extend/expand … to 16:9" grows the canvas (generative), not crops it.
        const cropRect = (/\bextend\b|\bexpand\b/.test(p)) ? null : _formatCropRect(prompt, state.imgWidth, state.imgHeight);
        if (cropRect) {
          await _runQuickControlOp('document.crop', { x: cropRect.x, y: cropRect.y, width: cropRect.width, height: cropRect.height });
          _setAiCommandStatus(`Cropped to ${cropRect.width}×${cropRect.height}.`, 'done');
          return;
        }

        // --- Clipboard (deterministic) ---
        if (/\bcopy\b/.test(p) && !/\bcopy\s+the\s+(?:image|layer)\b/.test(p)) {
          await _runQuickControlOp('selection.copy', {});
          _setAiCommandStatus('Copied the selection.', 'done');
          return;
        }
        if (/\bpaste\b/.test(p)) {
          await _runQuickControlOp('selection.paste', {});
          _setAiCommandStatus('Pasted.', 'done');
          return;
        }

        // --- Colour swatches (Photoshop: X swaps, D resets) ---
        if (/\bswap\b[^.]*\b(?:colou?rs?|foreground|background)\b|\b(?:colou?rs?)\b[^.]*\bswap\b/.test(p)) {
          window.geSwapColors?.();
          _setAiCommandStatus('Swapped the foreground and background colours.', 'done');
          return;
        }
        if (/\breset\b[^.]*\bcolou?rs?\b|\bdefault\b[^.]*\bcolou?rs?\b/.test(p)) {
          window.geResetColors?.();
          _setAiCommandStatus('Reset to the default colours.', 'done');
          return;
        }
        // --- View menu (Photoshop View ▸ Rulers / Grid / Snap / Clear guides) ---
        // Deterministic viewport toggles. Click the real View-menu item so the
        // exact same state flip + overlay refresh + persistence runs as a manual
        // click; require an explicit view verb (or the "snap to grid" phrase) so
        // a generative prompt ("add a grid of windows") is not mistaken for one.
        if (/\b(rulers?|grid|guides?|snap(?:ping)?)\b/.test(p)) {
          const viewItem = (action) => document.querySelector(`#ge-view-menu [data-view-action="${action}"]`);
          const viewIsOn = { rulers: !!state.rulersVisible, grid: !!state.gridVisible, snap: !!state.snapEnabled, 'snap-grid': !!state.snapToGrid };
          const viewOff = /\b(hide|turn\s+off|switch\s+off|disable|remove|clear)\b/.test(p);
          const viewToggle = /\btoggle\b/.test(p);
          const viewOn = /\b(show|display|reveal|turn\s+on|switch\s+on|enable)\b/.test(p);
          if (/\bguides?\b/.test(p) && viewOff) {
            viewItem('clear-guides')?.click();
            _setAiCommandStatus('Cleared the guides.', 'done');
            return;
          }
          if (/\bsnap\s*to\s*grid\b/.test(p) && !viewOff) {
            const want = viewToggle ? !viewIsOn['snap-grid'] : true;
            const item = viewItem('snap-grid');
            if (item && viewIsOn['snap-grid'] !== want) item.click();
            _setAiCommandStatus(`Snapping to the grid ${want ? 'is on' : 'is off'}.`, 'done');
            return;
          }
          if (viewOn || viewOff || viewToggle) {
            for (const [re, action, label] of [[/\bsnap(?:ping)?\b/, 'snap', 'Snapping'], [/\bgrid\b/, 'grid', 'Grid'], [/\brulers?\b/, 'rulers', 'Rulers']]) {
              if (!re.test(p)) continue;
              const want = viewOff ? false : viewToggle ? !viewIsOn[action] : true;
              const item = viewItem(action);
              if (item && viewIsOn[action] !== want) item.click();
              _setAiCommandStatus(action === 'snap' ? `Snapping ${want ? 'is on' : 'is off'}.` : `${label} ${want ? 'shown' : 'hidden'}.`, 'done');
              return;
            }
          }
        }

        // No deterministic local op matched. Signal the caller so it can
        // escalate to the server planner / AI model instead of guessing.
        return false;
      } catch (err) {
        console.error('[ge-ai-command] failed', err);
        _setAiCommandStatus(err?.message || 'AI edit failed', 'error');
        return true;
      }
    };

    // Prompts that must go to the generative model — never approximated with a
    // local adjustment/filter. Deterministic requests (colour, light, rotation,
    // layers, text, selection, …) are handled locally first.
    // Nouns/subjects that mean "add a real thing to the picture" -> generative.
    const GEN_ADD_NOUNS = 'person|man|woman|men|women|people|boy|girl|child|kid|dog|cat|animal|horse|bird|birds|car|truck|boat|ship|plane|balloon|tree|trees|forest|flower|flowers|wildflowers|plant|bush|moon|sun|stars?|clouds?|rainbow|building|house|castle|mountain|mountains|lake|river|waterfall|fog|mist|hat|sunglasses|glasses|beard|mustache|smile|tattoo|balloon|logo|object|snow|snowfall';
    const GEN_COLORS = 'red|blue|green|yellow|orange|purple|violet|pink|teal|cyan|magenta|brown|gold|golden|grey|gray|black|white|turquoise|azure';
    const GEN_RECOLOR = 'red|blue|green|yellow|orange|purple|violet|pink|teal|cyan|magenta|brown|gold|golden|turquoise|azure';
    const _looksGenerative = (text) => {
      const t = String(text || '');
      if (/\b(?:remove|erase|get\s+rid\s+of|replace|swap|change\s+(?:the\s+)?background|background|scene|sky|beach|mountain|forest|ocean|sea|desert|city|night|sunset|sunrise|stars?s|snowy?|rain(?:y)?|generate|generative\s*fill|inpaint|extend|expand\s+the|insert)\b/i.test(t)) return true;
      // "add <up to 3 words> <generative noun>" (covers adjectives: dramatic clouds, wildflowers, ...).
      if (new RegExp(`\\badd\\s+(?:a\\s+|an\\s+|the\\s+)?(?:\\w+\\s+){0,3}?(?:${GEN_ADD_NOUNS})\\b`, 'i').test(t)) return true;
      // "put <something> on <something>" (e.g. put sunglasses on her).
      if (/\bput\s+\w+(?:\s+\w+){0,2}\s+on\b/i.test(t)) return true;
      // "make it look/feel like X" or a scene/season change.
      if (/\bmake\s+(?:it|the\s+\w+)\s+(?:look|feel)\s+like\b/i.test(t)) return true;
      if (/\bmake\s+it\s+(?:look\s+)?(?:snowy|snow|autumn|fall|winter|spring|summer|rainy|rain|foggy|fog|misty|stormy|storm|sunny|tropical|desert|underwater)\b/i.test(t)) return true;
      if (/\bmake\s+it\s+(?:autumn|winter|spring|summer|snowy|rainy|stormy)\b/i.test(t)) return true;
      // Targeted recolour: only the model can repaint a specific object.
      if (/\brecolou?r\b/i.test(t)) return true;
      if (/\bmake\s+only\b/i.test(t)) return true;
      if (new RegExp(`\\b(?:change|turn|convert)\\b[^.]*\\b(?:to|into)\\s+(?:a\\s+|an\\s+|the\\s+)?(?:${GEN_COLORS})\\b`, 'i').test(t)) return true;
      // "make/turn <object> <colour>" repaints a specific object (exclude tone looks
      // like "make it black and white" and text-colour edits "make the title red").
      if (new RegExp(`\\b(?:make|turn)\\s+(?:the\\s+|only\\s+)?(?:\\w+\\s+){0,2}(?:${GEN_RECOLOR})\\b`, 'i').test(t)
        && !/\b(text|title|caption|font|heading|subtitle|label|black\s+and\s+white|b&w|grayscale|monochrome)\b/i.test(t)) return true;
      return false;
    };

    // A subset of the generative gate: prompts that repaint a specific object a
    // named colour. These must never be satisfied by a global local adjustment.
    const _looksRecolor = (text) => {
      const t = String(text || '');
      if (/\brecolou?r\b/i.test(t)) return true;
      if (/\bmake\s+only\b/i.test(t)) return true;
      if (new RegExp(`\\b(?:change|turn|convert|paint|colou?r)\\b[^.]*\\b(?:to|into)\\s+(?:a\\s+|an\\s+|the\\s+)?(?:${GEN_COLORS})\\b`, 'i').test(t)) return true;
      if (new RegExp(`\\b(?:make|turn)\\s+(?:the\\s+|only\\s+)?(?:\\w+\\s+){0,2}(?:${GEN_RECOLOR})\\b`, 'i').test(t)
        && !/\b(text|title|caption|font|heading|subtitle|label|black\s+and\s+white|b&w|grayscale|monochrome)\b/i.test(t)) return true;
      return false;
    };

    // Explicit background-removal intent. Broad on purpose: the old regex only
    // matched the exact word "remove", so "removal", "bg remov", "cutout",
    // "no background", "isolate the subject" etc. missed it. Shared by the
    // deterministic fast path and the routing guard that keeps these prompts
    // away from the generative model.
    const _looksBackgroundRemoval = (text) => {
      const p = String(text || '').toLowerCase();
      return /\b(?:remov\w*|erase|delete|drop|get\s*rid\s*of|cut\s*out|cutout|knock\s*out|isolate|strip|clear|transparent|no|without|rm)\b[^.]*\b(?:bg|background|backdrop|back\s*ground)\b/.test(p)
        || /\b(?:bg|background|backdrop|back\s*ground)\b[^.]*\b(?:remov\w*|erase|delete|drop|cut\s*out|cutout|transparent|gone|less|out)\b/.test(p)
        || /\b(?:cutout|cut\s*out|knock\s*out|isolate)\b[^.]*\b(?:subject|foreground|person|them|him|her|object|it)\b/.test(p);
    };

    const _isBareBackgroundRemoval = (text) =>
      /^\s*(?:please\s+)?(?:remove|delete|erase|cut\s*out|get\s+rid\s+of)\s+(?:the\s+)?(?:bg|background|backdrop)\s*[.!]?\s*$/i.test(String(text || ''));

    // Style/"look" edits: the whole feel changes (often generative or a heavy
    // grade). Used to decide when the VL self-check should run.
    const _looksLook = (text) => /\b(?:look|style|vintage|retro|cinematic|dramatic|moody|film|polaroid|glamou?r|glossy|editorial|headshot|poster|noir|neon|sepia|faded|washed|instagram|wes\s+anderson|ghibli|blade\s+runner|national\s+geographic)\b/i.test(String(text || ''));

    // The server has deterministic named-look recipes keyed on specific words
    // (cyberpunk, "vintage film", wes anderson, ghibli, film noir). Map common
    // phrasings that miss those keywords onto them so e.g. "Blade Runner neon
    // night" hits the cyberpunk instruction edit instead of a generic tweak.
    const _LOOK_ALIASES = [
      [/\b(blade\s*runner|neon\s*(?:night|city|glow|soaked)|synthwave|vaporwave|futuristic\s+(?:city|neon))\b/i, 'cyberpunk'],
      [/\b(1970s|70s|seventies|analog\s+film|film\s+photograph|polaroid|instant\s+camera|instant\s+photo|kodak)\b/i, 'vintage film'],
    ];
    const _enrichLookPrompt = (text) => {
      const t = String(text || '');
      for (const [re, canonical] of _LOOK_ALIASES) {
        const already = new RegExp(canonical.replace(/\s+/g, '\\s+'), 'i');
        if (re.test(t) && !already.test(t)) return `${t} (${canonical} look)`;
      }
      return t;
    };

    // Creative / artistic requests (art mediums and strong moods). These should
    // actually REPAINT the image with the model, never a quiet slider tweak
    // (vibrance + brightness), which is what users notice as "nothing creative".
    const _CREATIVE_STYLES = 'painting|watercolo?ur|oil\\s+paint|acrylic|gouache|pastel|sketch|pencil|charcoal|ink\\s+drawing|line\\s*art|comic(?:\\s*book)?|cartoon|anime|manga|illustration|illustrated|3d\\s*render|cgi|claymation|clay|pixel\\s*art|voxel|low\\s*poly|mosaic|stained\\s*glass|pop\\s*art|art\\s+nouveau|ukiyo|surreal|fantasy\\s+(?:art|landscape)|steampunk|cyberpunk|vaporwave|synthwave|graffiti|woodcut|linocut|etching|lithograph|impressionis\\w*|cubis\\w*|abstract|doodle|vector\\s*art|flat\\s+design|posteriz\\w*|neon\\s+sign|neon|blade\\s*runner|bloom|holograph\\w*|epic|painterly|artistic|psychedelic|trippy|gothic|retro\\s+future';
    const _looksCreative = (text) => new RegExp(`\\b(?:${_CREATIVE_STYLES})\\b`, 'i').test(String(text || ''));
    // Look-grade strength (localStorage, set by the AI settings Strength slider);
    // default strong enough that a grade reads at a glance.
    const _lookStrength = () => {
      try {
        const raw = parseFloat(localStorage.getItem('ge-look-strength'));
        if (Number.isFinite(raw) && raw > 0) return raw;
      } catch (_) {}
      return 1.4;
    };

    // Clearly vague / meaningless requests. The planner must not answer these
    // with a silent default brightness/vibrance tweak; ask what was meant and
    // offer a couple of concrete options instead.
    const _VAGUE_PATTERNS = /\b(?:make it better|make it nice|make it good|make it pretty|make it amazing|fix it|fix this|do the thing|do something|improve it|clean it up|edit this|edit the photo)\b/i;
    // Concrete named looks / styles we can actually honour. If a prompt says
    // "look ..." but names none of these, we do not know what to do.
    const _NAMED_LOOK = /\b(?:vintage|retro|cinematic|dramatic|moody|film|noir|polaroid|kodachrome|kodak|sepia|faded|glamou?r|glossy|editorial|headshot|poster|neon|instagram|wes\s*anderson|ghibli|blade\s*runner|national\s*geographic|natgeo|technicolor|kurosawa|wong\s*kar|vhs|ansel\s*adams|cyberpunk|synthwave|vaporwave|futuristic|dreamy|ethereal|golden\s*hour|teal\s*(?:and|&)\s*orange|western|documentary|disposable|camera|attenborough|super\s*8|8mm|16mm)\b/i;
    const _isVague = (text) => {
      const s = String(text || '').trim();
      if (!s || _VAGUE_PATTERNS.test(s)) return true;
      // A prompt a deterministic control op can handle is never "vague" — never
      // let the image-model fallback swallow a local command.
      if (/\b(?:psd|png|jpe?g|webp|export|save|resize|scale|vignette|punchy|cinematic|moody|dramatic|dreamy|ethereal|atmospheric|warmer|cooler|brighter|darker|brighten|darken|warm|cool|rotate|flip|mirror|crop|trim|blur|sharpen|upscale|denoise|grayscale|greyscale|monochrome|sepia|vibrance|saturation|contrast|auto[-\s]?tone|black\s*and\s*white)\b/.test(s)) return false;
      // "look <something we don't know>" — e.g. "make it look proffesional".
      if (_looksLook(s) && !_NAMED_LOOK.test(s) && !_looksGenerative(s)) return true;
      // Very short prompts the planner could not make sense of.
      const words = s.split(/\s+/).filter(Boolean);
      if (words.length <= 3 && !_looksGenerative(s) && !_looksCreative(s) && !_looksRecolor(s) && !_NAMED_LOOK.test(s)) return true;
      return false;
    };

    // Capture the current canvas as a data URL (before/after comparison).
    const _captureShot = async () => {
      try {
        const r = await window.geEditorControl?.invoke('screenshot');
        const res = (r && r.result) ? r.result : r;
        return (res && (res.dataUrl || res)) || null;
      } catch (_) { return null; }
    };

    // VL self-check: ask the agent VL model to compare BEFORE/AFTER and decide
    // done vs retry. The caller enforces a single retry (max 1).
    const _vlJudgeAfter = async (prompt, before, after) => {
      if (!before || !after) return { done: true };
      let ep = '';
      let model = 'Qwen3.5-9B';
      try {
        const info = _getSelectedQuickEditAgentModel();
        if (info && info.endpoint) ep = info.endpoint;
        if (info && info.agent) model = info.agent;
      } catch (_) {}
      const judgePrompt = `You are a strict photo-edit QA judge. You are given two images: the BEFORE image first, then the AFTER image. The user asked: "${prompt}". Reply with EXACTLY ONE word: "FAIL" only if the AFTER image is a clear failure — the requested change is missing, applied to the wrong region, or shows obvious artefacts — otherwise reply "OK". No other words.`;
      const parseJudge = (txt) => {
        const s = String(txt || '');
        if (/\bFAIL\b/i.test(s)) return { done: false, verdict: 'FAIL', retryPrompt: prompt };
        return { done: true, verdict: s.trim().slice(0, 160) || 'OK' };
      };
      const logJudge = (res) => {
        try {
          (window.__selfCheckLog = window.__selfCheckLog || []).push({
            prompt, verdict: res.verdict || (res.done ? 'DONE' : ''), retry: res.retryPrompt || null,
          });
        } catch (_) {}
        return res;
      };
      // Prefer a same-origin proxy (the VL server sends no CORS headers, so a
      // direct cross-origin call from the page fails). HARNESS provides
      // POST /api/editor/self-check {model,prompt,before,after} -> {text}.
      try {
        const r = await fetch('/api/editor/self-check', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ prompt: judgePrompt, before, after }),
        });
        if (r.ok) {
          const j = await r.json();
          return logJudge(parseJudge((j && (j.text || j.content || j.reply)) || ''));
        }
        if (r.status !== 404 && r.status !== 405) return logJudge({ done: true, verdict: 'proxy-error' });
      } catch (_) { /* proxy not available -> try direct */ }
      const body = {
        model,
        temperature: 0,
        max_tokens: 120,
        messages: [{ role: 'user', content: [
          { type: 'text', text: judgePrompt },
          { type: 'image_url', image_url: { url: before } },
          { type: 'image_url', image_url: { url: after } },
        ] }],
      };
      if (!ep) return { done: true };
      try {
        const resp = await fetch(ep.replace(/\/$/, '') + '/chat/completions', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        if (!resp.ok) return { done: true };
        const json = await resp.json();
        const txt = (json && json.choices && json.choices[0] && json.choices[0].message && json.choices[0].message.content) || '';
        return logJudge(parseJudge(txt));
      } catch (_) { return { done: true }; }
    };

    // Run the client's deterministic keyword planner (no server, no model) and
    // apply the resulting ops directly. Returns true when it applied something.
    const _runLocalPlan = async (prompt) => {
      const ai = window.geEditorAI;
      if (!ai || typeof ai.localPlan !== 'function') return false;
      let steps = [];
      try {
        // localPlan returns { reply, steps, planner } (or, in older builds, a
        // bare array) — accept both shapes.
        const planned = ai.localPlan(prompt, { width: state.imgWidth, height: state.imgHeight });
        // A generic fallback plan (localPlan could not match anything) must not
        // be applied — it would mask the request with a meaningless tweak. Let
        // the prompt escalate to the planner/AI instead.
        if (planned && planned.fallback) return false;
        steps = Array.isArray(planned) ? planned : (planned && Array.isArray(planned.steps) ? planned.steps : []);
      } catch (_) {
        steps = [];
      }
      steps = steps.filter((s) => s && s.op);
      if (!steps.length) return false;
      _setAiCommandStatus('Applying edit…', 'running');
      let ok = 0;
      for (const s of steps) {
        try {
          await window.geEditorControl?.invoke(s.op, s.params || {});
          ok += 1;
        } catch (err) {
          console.warn('[ge-ai-command] local step failed', s.op, err);
        }
      }
      _setAiCommandStatus(ok ? '' : 'Nothing to apply.', ok ? '' : 'error');
      return ok > 0;
    };

    // Quick Edit entry point — LOCAL-FIRST. A deterministic request (colour,
    // light, rotate/flip, layers, text, selection, adjust/filter, crop) is done
    // on the client with no round-trip. Only generative or unrecognised prompts
    // go to the server planner / AI model.
    // Send a prompt to the image edit model (generative instruction edit).
    // This is the generative fallback: the model understands free language, so
    // prompts that no deterministic op can express ("add a man", "make the sky
    // purple") go here directly — never to a filter/adjustment planner.
    const _regionSelectionOp = (text) => {
      const t = String(text || '').toLowerCase();
      if (/\b(?:sky|clouds?|sun(?:set|rise)?|moon|stars?|horizon|sunbeams?|night\s*sky|rainbow)\b/.test(t)) return 'selection.sky';
      // Background/scene/location replacement OR "put <subject> on/in <place>":
      // keep the subject and repaint only the background (subject-keeping pipeline).
      if (/\b(?:background|backdrop)\b/.test(t)) return 'selection.background';
      if (/\b(?:change|replace|swap|put|set)\b[^.]*\b(?:scene|setting|location|surroundings|beach|forest|mountains?|ocean|sea|desert|cityscape|street|field|meadow)\b/.test(t)) return 'selection.background';
      if (/\bput\s+(?:her|him|them|it|me|us|the\s+\w+)\s+(?:in|on|into|at)\b/.test(t)) return 'selection.background';
      return null;
    };

    // Plain-language image-generation failures live at module scope
    // (_generationErrorMessage / _GEN_OFFLINE_MSG / _GEN_DISABLED_MSG).

    const _runImageModelEdit = async (prompt, { signal = null } = {}) => {
      if (signal && signal.aborted) return { ok: false, cancelled: true };
      _setAiCommandStatus('Editing the image…', 'running');
      try {
        // One undo group for the whole generative edit (select → fill → deselect).
        let mark = null;
        try { mark = await _runQuickControlOp('history.mark', {}); } catch (_) {}
        // Extend/outpaint to a ratio → grow the canvas and generative-fill the
        // new border (the image model alone cannot change the canvas size).
        const ratioAsk = prompt.match(/\b(\d{1,2})\s*[:\-x]\s*(\d{1,2})\b/);
        if (ratioAsk && /\bextend|\bexpand|outpaint|wider|taller|more\s+(?:sky|room|space)\b/.test(prompt)) {
          const ar = Number(ratioAsk[1]) / Number(ratioAsk[2]);
          let tw = state.imgWidth, th = Math.round(tw / ar);
          if (th < state.imgHeight) { th = state.imgHeight; tw = Math.round(th * ar); }
          await _runQuickControlOp('ai.outpaint', { prompt, ratio: `${ratioAsk[1]}:${ratioAsk[2]}`, size: `${tw}x${th}`, steps: 4 });
          try { if (typeof mark === 'number') await _runQuickControlOp('history.collapse', { mark }); } catch (_) {}
          _setAiCommandStatus('', '');
          return { ok: true };
        }
        // Background/scene replacement has a dedicated server pipeline
        // (subject mask -> repaint the inverse -> harmonise + contact shadow ->
        // paste the subject back), which is better than a masked generative fill.
        // Only the user's own image server has that pipeline. A hosted model, or
        // Edit mode, gets the prompt as a normal whole-image edit.
        const namedRegion = _regionSelectionOp(prompt);
        const aboutBackground = namedRegion === 'selection.background' || /\b(?:bg|background|backdrop)\b/i.test(prompt);
        const wholeImage = aboutBackground
          && (_getQuickEditMode() === 'edit' || isHostedEditEndpoint(resolveQuickEditModel()?.endpoint));
        let regionOp = wholeImage ? null : namedRegion;
        if (regionOp === 'selection.background') {
          try {
            await _runQuickControlOp('ai.replaceBackground', { prompt, steps: 4 });
            try { if (typeof mark === 'number') await _runQuickControlOp('history.collapse', { mark }); } catch (_) {}
            _setAiCommandStatus('', '');
            return { ok: true };
          } catch (err) {
            if (signal && signal.aborted) throw err;
            regionOp = null;
            _setAiCommandStatus('Editing the image…', 'running');
          }
        }
        // Other named regions (sky) scope the generative edit so the model paints
        // only that area and the rest of the photo is preserved.
        let scoped = false;
        if (regionOp) {
          try { await _runQuickControlOp(regionOp, {}); } catch (_) {}
          scoped = !!(state.wandMask && state.wandMask.width && state.wandMask.height);
        }
        if (!scoped) await _runQuickControlOp('selection.selectAll', {});
        await _runQuickControlOp('ai.generativeFill', { prompt });
        await _runQuickControlOp('selection.deselect', {});
        try {
          if (typeof mark === 'number') await _runQuickControlOp('history.collapse', { mark });
        } catch (_) {}
        _setAiCommandStatus('', '');
        return { ok: true };
      } catch (err) {
        if (signal && signal.aborted) {
          _setAiCommandStatus('', '');
          return { ok: false, cancelled: true };
        }
        try { await _runQuickControlOp('selection.deselect', {}); } catch (_) {}
        const _genErr = err && err.message ? err.message : String(err);
        _setAiCommandStatus(_isGenOfflineMsg(_genErr) ? _genErr : `Could not generate that edit: ${_genErr}`, 'error');
        return { ok: false, error: _genErr };
      }
    };

    const executeQuickEdit = async (prompt, { forceAi = false, _noSelfCheck = false, _retried = false, signal = null } = {}) => {
      if (signal && signal.aborted) return { ok: false, cancelled: true };
      // Routing mode (chosen in the Quick Edit box):
      //   auto  – deterministic ops first, else the IMAGE MODEL (never a filter planner)
      //   gen   – generate a brand-new image on a new layer
      //   edit  – always the image edit model (skips the deterministic fast path)
      // forceAi (Tab) skips the deterministic fast path and goes to the model.
      const mode = _getQuickEditMode();
      const forceAgent = !forceAi && mode === 'agent';
      const quickOnly = !forceAi && mode === 'quick';
      // Only Auto tries the deterministic client ops first; Gen/Edit and Tab skip them.
      const tryLocal = !forceAi && mode === 'auto';
      // Deterministic crop: a bare "crop"/"trim" with no target ratio means
      // "remove the empty/uniform borders", which we can do exactly on the
      // client — never send it to the AI model.
      const cropText = String(prompt || '');
      const hasRatio = /\b(?:1:1|16:9|9:16|4:5|5:4|4:3|3:2|2:3|21:9|square|portrait|landscape|story|widescreen|banner|profile|instagram|facebook|twitter|youtube)\b/i.test(cropText)
        || /\b\d{2,4}\s*[x×]\s*\d{2,4}\b/i.test(cropText);
      if (tryLocal && /\b(?:crop|trim)\b/i.test(cropText) && !hasRatio && !/\bselection\b|\bselected\b/i.test(cropText)) {
        const b = _contentBounds();
        const full = !b || (b.x <= 0 && b.y <= 0 && b.w >= state.imgWidth && b.h >= state.imgHeight);
        if (full) {
          _setAiCommandStatus('Nothing to trim — the image already fills the canvas.', 'error');
          return { ok: false, blocked: true, message: 'Nothing to trim' };
        }
        _setAiCommandStatus('Trimming empty borders…', 'running');
        try {
          await window.geEditorControl?.invoke('document.crop', { x: b.x, y: b.y, width: b.w, height: b.h });
          _setAiCommandStatus(`Trimmed to ${b.w}×${b.h}.`, 'done');
          return { ok: true };
        } catch (err) {
          _setAiCommandStatus(`Crop failed: ${err && err.message ? err.message : err}`, 'error');
          return { ok: false, error: err && err.message ? err.message : String(err) };
        }
      }
      // Explicit background removal is a deterministic rembg op — never let it
      // reach the generative model. In Gen and Edit, where the user picked the
      // model, only the bare command counts: "a cup with no background clutter"
      // is a prompt. Previously an
      // Image/AI-mode prompt ("remove background") went to the model, so a rembg
      // outage turned into an AI repaint (often a blank canvas) instead of a
      // clear "rembg is unavailable" error.
      if (_looksBackgroundRemoval(prompt) && (!['gen', 'edit'].includes(mode) || _isBareBackgroundRemoval(prompt))) {
        _setAiCommandStatus('Removing the background…', 'running');
        try {
          await _executeQuickEditLocal(prompt);
          return { ok: true };
        } catch (err) {
          if (signal && signal.aborted) { _setAiCommandStatus('', ''); return { ok: false, cancelled: true }; }
          const msg = err && err.message ? err.message : String(err);
          _setAiCommandStatus(`Could not remove the background: ${msg}`, 'error');
          return { ok: false, error: msg };
        }
      }
      // Explicit "harmonize / blend the layers" → global re-blend with the image
      // model using a purpose-built prompt. It's a named action, so it runs in
      // every routing mode (unlike a free-form prompt, which Quick mode blocks).
      if (_isHarmonizeIntent(prompt)) {
        _setAiCommandStatus('Harmonizing layers…', 'running');
        return await _runImageModelEdit(_HARMONIZE_PROMPT, { signal });
      }
      // "Gen" routing mode: the user explicitly chose to send this prompt to the
      // image model to GENERATE a brand-new picture (text-to-image), placed as a
      // new layer — not an in-place edit. Run it before any deterministic/local
      // routing so "Gen" always means "generate".
      if (mode === 'gen') {
        _setAiCommandStatus('Generating an image…', 'running');
        try {
          const res = await _runQuickControlOp('ai.generateImage', { prompt });
          _setAiCommandStatus('Generated an image.', 'done');
          return { ok: true, image: res };
        } catch (err) {
          if (signal?.aborted) return { ok: false, cancelled: true };
          const msg = err && err.message ? err.message : String(err);
          _setAiCommandStatus(_isGenOfflineMsg(msg) ? msg : `Could not generate an image: ${msg}`, 'error');
          return { ok: false, error: msg };
        }
      }
      // "Edit" routing mode: always the image edit model, skipping the
      // deterministic fast path (same as Tab, but sticky).
      if (mode === 'edit' && !forceAi) {
        return await _runImageModelEdit(prompt, { signal });
      }
      // 1) Deterministic client ops (rotate/flip/layers/rembg/upscale/selection/
      //    fill/align/text/…) — fast path, no model call. The helper's contract is
      //    "return false only when nothing matched"; any other return means it
      //    handled the prompt.
      if (tryLocal) {
        const done = await _executeQuickEditLocal(prompt);
        if (done !== false) return { ok: true };
      }
      // 2) Keyword planner (still deterministic, no model) for the long tail:
      //    adjustments, filters, styles, extend-by-format, …  Generative prompts
      //    skip this so a content change ("add a full moon in the sky",
      //    "add wildflowers in the foreground") reaches the model, not a local
      //    region toning.
      if (tryLocal && !_looksGenerative(prompt)) {
        const planned = await _runLocalPlan(prompt);
        if (planned) return { ok: true };
      }
      // Legacy "quick" mode (no longer in the selector): deterministic only.
      if (quickOnly) {
        _setAiCommandStatus('No built-in quick action matched — switch to Auto, Gen or Edit.', 'error');
        return { ok: false, blocked: true, message: 'No quick action matched' };
      }
      // Unrecognised / short prompts are handed to the image model rather than
      // dead-ending with a clarification, so a rough instruction still does
      // something ("just fall back to image edit").
      if (mode === 'auto' && !forceAi && _isVague(prompt)) {
        _setAiCommandStatus('Interpreting with the image model…', 'running');
        return await _runImageModelEdit(prompt, { signal });
      }
      // 3) Agent mode → the planner. Generative/look edits get a VL self-check
      //    (opt-in): after the edit the VL compares before/after and may request
      //    one retry (max 1).
      if (forceAgent) {
        const selfCheckEligible = !_noSelfCheck
          && window.geQuickEditSelfCheck === true
          && (_looksGenerative(prompt) || _looksLook(prompt));
        const beforeShot = selfCheckEligible ? await _captureShot() : null;
        const agent = window.geEditorAgent;
        if (agent) {
          _setAiCommandStatus('Asking the editor agent…', 'running');
          let out = null;
          try {
            out = await agent.run(_enrichLookPrompt(prompt), {
              onStep: (entry) => _setAiCommandStatus(`Step: ${entry.op}${entry.ok ? '' : ' (failed)'}`, 'running'),
              signal,
            });
          } catch (err) {
            // A user cancel (AbortError) must stop here — never fall through to the
            // client planner and silently re-run the edit the user just cancelled.
            if (signal && signal.aborted) {
              _setAiCommandStatus('', '');
              return { ok: false, cancelled: true };
            }
            console.warn('[ge-ai-command] server planner unavailable', err);
          }
          if (out && !out.unavailable) {
            if (out.blocked) {
              const rolled = out.rolledBack ? ` (rolled back ${out.rolledBack} partial edit${out.rolledBack === 1 ? '' : 's'})` : '';
              _setAiCommandStatus(`${out.message || 'Could not complete that edit.'}${rolled}`, 'error');
            } else if (out.ok) {
              _setAiCommandStatus('', '');
              if (selfCheckEligible && !_retried) {
                const afterShot = await _captureShot();
                const judge = await _vlJudgeAfter(prompt, beforeShot, afterShot);
                if (!judge.done) {
                  _setAiCommandStatus('Retrying…', 'running');
                  const retryOut = await executeQuickEdit(judge.retryPrompt || prompt, { forceAi: true, _noSelfCheck: true, _retried: true, signal });
                  if (retryOut && retryOut.ok) return retryOut;
                  _setAiCommandStatus('', '');
                  return out;
                }
              }
            } else {
              _setAiCommandStatus(out.error || 'Could not complete that edit.', 'error');
            }
            return out;
          }
        }
        // Server planner unreachable — client planner (may hit the model).
        if (signal && signal.aborted) return { ok: false, cancelled: true };
        const ai = window.geEditorAI;
        if (!ai) {
          _setAiCommandStatus('Editor agent unavailable.', 'error');
          return { ok: false, blocked: true, message: 'Editor agent unavailable.' };
        }
        _setAiCommandStatus('Planning edits…', 'running');
        const out = await ai.execute(prompt, {
          onStep: (entry, i, n) => _setAiCommandStatus(`Step ${i}/${n}: ${entry.op}`, 'running'),
        });
        _setAiCommandStatus(
          out.ok ? ''
                 : `Stopped at ${out.failed?.op || 'step'}: ${out.failed?.error || 'failed'}`,
          out.ok ? '' : 'error',
        );
        return out;
      }
      // 4) Auto / Image / Tab → the image model (the generative fallback).
      return await _runImageModelEdit(prompt, { signal });
    };

    // Expose the real Quick Edit entry point (the local-first hybrid path) so the
    // benchmark/coverage runners and other callers exercise exactly what the
    // command box does, not the raw server agent.
    try { window.geQuickEditRun = (prompt, opts) => executeQuickEdit(prompt, opts || {}); } catch (_) {}

    // Stacked prompt queue. Prompts run one at a time (the document is a single
    // state), and the stack shows which are queued, running, done or failed —
    // jelly-style notifications so work can be lined up without blocking input.
    const jobs = [];
    let jobSeq = 0;
    let pumping = false;
    const stackEl = document.getElementById('ge-ai-command-stack');

    const jobIcon = (status) => (
      status === 'done' ? '\u2713'
        : status === 'error' ? '!'
          : status === 'running' ? ''
            : '<span class="ge-ai-job-dot" aria-hidden="true"></span>'
    );

    // Transient "jelly" notifications: a prompt shows a row while it is queued and
    // running, then fades out on completion and removes itself — no persistent
    // history to dismiss. Multiple prompts stack under each other.
    const renderJobStack = () => {
      if (!stackEl) return;
      if (!jobs.length) {
        stackEl.hidden = true;
        stackEl.innerHTML = '';
        wrap.classList.remove('ge-ai-command-busy');
        return;
      }
      stackEl.hidden = false;
      jobs.forEach((job, i) => {
        let el = job.el;
        if (!el) {
          el = document.createElement('div');
          el.dataset.aiJob = job.id;
          el.setAttribute('role', 'status');
          el.innerHTML = '<span class="ge-ai-job-icon" aria-hidden="true"></span>'
            + '<span class="ge-ai-job-body"><span class="ge-ai-job-prompt"></span>'
            + '<span class="ge-ai-job-detail"></span></span>'
            + '<button type="button" class="ge-ai-job-cancel" title="Cancel this request" aria-label="Cancel this request" hidden>Cancel</button>';
          job.el = el;
        }
        el.className = `ge-ai-job ge-ai-job-${job.status}${job.leaving ? ' ge-ai-job-leaving' : ''}`;
        const iconEl = el.querySelector('.ge-ai-job-icon');
        iconEl.innerHTML = jobIcon(job.status);
        if (job.status === 'running') {
          if (!job.spinner) {
            job.spinner = spinnerModule.createWhirlpool(16);
            try { job.spinner.start(); } catch (_) {}
          }
          if (iconEl.firstChild !== job.spinner.element) iconEl.appendChild(job.spinner.element);
        } else if (job.spinner) {
          try { job.spinner.destroy(); } catch (_) {}
          job.spinner = null;
        }
        el.querySelector('.ge-ai-job-prompt').textContent = job.prompt;
        const detail = el.querySelector('.ge-ai-job-detail');
        const showDetail = Boolean(job.detail) && job.detail !== job.prompt;
        detail.textContent = showDetail ? job.detail : '';
        detail.hidden = !showDetail;
        const cancelBtn = el.querySelector('.ge-ai-job-cancel');
        if (cancelBtn) cancelBtn.hidden = !(job.status === 'queued' || job.status === 'running');
        if (stackEl.children[i] !== el) stackEl.insertBefore(el, stackEl.children[i] || null);
      });
      Array.from(stackEl.children).forEach((child) => {
        if (!jobs.some(j => j.id === child.dataset.aiJob)) child.remove();
      });
      const running = jobs.some(j => j.status === 'running');
      wrap.classList.toggle('ge-ai-command-busy', running);
      if (runBtn) runBtn.title = running ? 'Editing — new prompts are queued' : 'Run AI edit';
    };

    // Fade a finished notification out, then drop it from the stack.
    const dismissJob = (job) => {
      if (!job || job.leaving) return;
      job.leaving = true;
      renderJobStack();
      setTimeout(() => {
        const idx = jobs.indexOf(job);
        if (job.spinner) { try { job.spinner.destroy(); } catch (_) {} job.spinner = null; }
        if (idx >= 0) jobs.splice(idx, 1);
        renderJobStack();
      }, 360);
    };


    // Cancel a queued or running request: abort the in-flight fetch, drop the row
    // immediately and clear the busy state so the box is free for the next prompt.
    const cancelJob = (job) => {
      if (!job || job.status === 'done' || job.status === 'error') return;
      job.cancelled = true;
      try { job.controller?.abort(); } catch (_) {}
      try { _aiEditAbort?.abort(); } catch (_) {}
      if (_quickEditActiveJob === job) _quickEditActiveJob = null;
      if (job.spinner) { try { job.spinner.destroy(); } catch (_) {} job.spinner = null; }
      const idx = jobs.indexOf(job);
      if (idx >= 0) jobs.splice(idx, 1);
      renderJobStack();
      _setAiCommandStatus('', '');
    };
    if (stackEl) {
      stackEl.addEventListener('click', (e) => {
        const btn = e.target.closest && e.target.closest('.ge-ai-job-cancel');
        if (!btn) return;
        const row = btn.closest('.ge-ai-job');
        const job = jobs.find(j => j.id === (row && row.dataset.aiJob));
        if (job) cancelJob(job);
      });
    }

    const pumpQuickEdit = async () => {
      if (pumping) return;
      pumping = true;
      try {
        for (;;) {
          const job = jobs.find(j => j.status === 'queued');
          if (!job) break;
          job.status = 'running';
          job.detail = 'Working\u2026';
          job.onChange = renderJobStack;
          const controller = (typeof AbortController === 'function') ? new AbortController() : null;
          job.controller = controller;
          renderJobStack();
          _quickEditActiveJob = job;
          let result;
          try {
            result = await executeQuickEdit(job.prompt, { forceAi: !!job.forceAi, signal: controller ? controller.signal : null });
          } catch (err) {
            if (!job.cancelled) {
              job.status = 'error';
              job.detail = err?.message || 'AI edit failed';
            }
          } finally {
            _stopAiProgress();
            finishQuickEditJob(job, result);
            _setAiCommandStatus(job.cancelled ? '' : job.detail, job.cancelled ? '' : job.status);
            if (_quickEditActiveJob === job) _quickEditActiveJob = null;
            job.onChange = null;
            job.controller = null;
            if (job.cancelled) continue;
            renderJobStack();
            setTimeout(() => dismissJob(job), job.status === 'error' ? 3200 : 1600);
          }
        }
      } finally {
        pumping = false;
      }
    };

    const enqueueQuickEditJob = (prompt, forceAi = false) => {
      const trimmed = String(prompt || '').trim();
      if (!trimmed) {
        _setAiCommandStatus('Type what you want changed.', 'error');
        input.focus();
        return;
      }
      input.value = '';
      syncClearButton();
      const job = {
        id: `job-${++jobSeq}`, prompt: trimmed, status: 'queued', detail: 'Queued', onChange: null, forceAi,
      };
      jobs.push(job);
      while (jobs.length > 12) jobs.shift();
      renderJobStack();
      // Hand focus back to the document once a prompt is sent: single-key tool
      // shortcuts (V for Move, B for Brush, …) should switch tools instead of
      // typing into the still-focused prompt box. The bar stays open for the
      // next click.
      input.blur();
      pumpQuickEdit();
    };
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      hideSuggestions();
      _pushRecentPrompt(input.value);
      historyIndex = -1;
      historyDraft = '';
      enqueueQuickEditJob(input.value, false);
    });
    syncClearButton();
  }

  // Read and written by _buildEditor's image edit request in galleryEditor.js.
  const _getAiEditAbort = () => _aiEditAbort;
  const _setAiEditAbort = (controller) => { _aiEditAbort = controller; };
  const _getQuickEditActiveJob = () => _quickEditActiveJob;

  return {
    _getSelectedAIEndpoint,
    _getSelectedQuickEditModel,
    _getSelectedQuickEditAgentModel,
    _applyImageTool,
    _setAiCommandStatus,
    _startAiProgress,
    _stopAiProgress,
    _clickToolButton,
    _openSamPrompt,
    _buildAiCommandBox,
    _placeMobileFooter,
    _wireAiCommandBox,
    _getAiEditAbort,
    _setAiEditAbort,
    _getQuickEditActiveJob,
    // For tests/test_editor_quick_edit_contract_js.py.
    _QUICK_EDIT_CATALOG,
    _matchTool,
    _matchAiCommandSuggestions,
    _getRecentPrompts,
    _pushRecentPrompt,
  };
}
