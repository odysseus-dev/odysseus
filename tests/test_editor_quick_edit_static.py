from pathlib import Path
from tests.helpers.stylesheets import app_css


ROOT = Path(__file__).resolve().parents[1]
EDITOR = (ROOT / "static/js/galleryEditor.js").read_text(encoding="utf-8")
WIRE_TOOLBAR = (ROOT / "static/js/editor/wire-toolbar.js").read_text(encoding="utf-8")
CONTROL_COMMANDS = (ROOT / "static/js/editor/control-commands.js").read_text(encoding="utf-8")
AGENT_SESSION = (ROOT / "static/js/editor/agent-session.js").read_text(encoding="utf-8")
QUICK_EDIT = (ROOT / "static/js/editor/quick-edit/quick-edit.js").read_text(encoding="utf-8")
CANVAS_ANALYSIS = (ROOT / "static/js/editor/canvas-analysis.js").read_text(encoding="utf-8")
CONTROL_OPS = (ROOT / "static/js/editor/quick-edit/control-ops.js").read_text(encoding="utf-8")
DRAW_DISPATCH = (ROOT / "static/js/editor/draw-dispatch.js").read_text(encoding="utf-8")
AI_SETTINGS = (ROOT / "static/js/editor/ai-settings.js").read_text(encoding="utf-8")
AGENT = (ROOT / "static/js/editor/editor-agent.js").read_text(encoding="utf-8")
STYLE = app_css()


def test_quick_edit_has_persistent_expanded_identity_and_labeled_input():
    assert 'class="ge-ai-command-head"' in QUICK_EDIT
    assert 'class="ge-ai-command-title">Quick Edit</span>' in QUICK_EDIT
    assert 'aria-label="Describe the image edit"' in QUICK_EDIT
    assert 'placeholder="Describe an edit, or press ↑ for your last prompt"' in QUICK_EDIT
    assert ".ge-ai-command-head" in STYLE


def test_quick_edit_exposes_initial_actions_without_running_them_on_click():
    assert "if (!q) return [];" in QUICK_EDIT
    assert ".slice(0, 4)" in QUICK_EDIT
    click_handler = QUICK_EDIT[
        QUICK_EDIT.index("suggestions?.addEventListener('click'") :
        QUICK_EDIT.index("const setOpen", QUICK_EDIT.index("suggestions?.addEventListener('click'"))
    ]
    assert "pickSuggestion(Number(btn.dataset.aiCommandSuggestion), false);" in click_handler


def test_quick_edit_has_clear_and_action_type_states():
    assert 'id="ge-ai-command-clear"' in QUICK_EDIT
    assert "await _runQuickControlOp('ai.generativeUpscale', { scale });" in QUICK_EDIT
    assert "not available in this editor state" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    assert "class=\"ge-ai-command-suggestion-kind\"" in QUICK_EDIT
    assert ".ge-ai-command-clear" in STYLE
    assert ".ge-ai-command-busy" in STYLE


def test_quick_edit_owns_escape_without_closing_the_editor():
    assert "ge-ai-command-close" in EDITOR
    assert "quickEdit.dispatchEvent(new CustomEvent('ge-ai-command-close'))" in EDITOR
    assert "top: -2px;" in STYLE[STYLE.index(".ge-ai-command-clear"):STYLE.index(".ge-ai-command-run")]


def test_quick_edit_flip_and_rotate_accept_numeric_degrees():
    assert "(?:flip|rotate|turn)" in QUICK_EDIT
    assert "(90|180|270)" in QUICK_EDIT
    assert "`Rotated ${deg}\\u00b0.`" in QUICK_EDIT
    assert "'flip 90'" in QUICK_EDIT
    assert "'flip 180'" in QUICK_EDIT


def test_quick_edit_transforms_do_not_add_a_second_undo_snapshot():
    start = QUICK_EDIT.index("if (/\\brotate\\b.*\\b180\\b")
    end = QUICK_EDIT.index("if (!/\\b(text|title|caption|font|heading|subtitle)", start)
    transform_block = QUICK_EDIT[start:end]
    assert "_saveState('Rotate" not in transform_block
    assert "_saveState('Flip" not in transform_block


def test_quick_edit_handles_layer_management_commands():
    for op in (
        "layers.addRaster",
        "layers.addAdjustment",
        "layers.duplicate",
        "layers.delete",
        "layers.rename",
        "layers.setVisibility",
        "layers.reorder",
        "layers.mergeDown",
        "layers.flatten",
        "layers.group",
        "layers.ungroup",
    ):
        assert f"'{op}'" in CONTROL_COMMANDS, op
    assert "function _detectAdjustmentType(" in CONTROL_OPS
    assert "function _layerReorderDirection(" in CONTROL_OPS
    assert "async function _runQuickControlOp(" in CONTROL_OPS
    assert "'new layer'" in QUICK_EDIT
    assert "'delete layer'" in QUICK_EDIT


def test_place_image_supports_instruction_difference_mask():
    assert "const _differenceMaskCanvas = (before, after," in CONTROL_COMMANDS
    assert "changedFraction" in CONTROL_COMMANDS
    assert "differenceMask === true" in CONTROL_COMMANDS
    assert "String(p.mode || '').toLowerCase() === 'instruction'" in CONTROL_COMMANDS
    assert "const beforeSnap = useDiff ? flatten() : null;" in CONTROL_COMMANDS
    # (A) adaptive edge handling: the difference mask's coverage decides whether
    # a thin edge band is dropped. Large coverage (scene/background replacement)
    # keeps generated pixels out to the edge (edge-filling the outer band from
    # nearest interior generated pixels); small local edits drop a 3px band
    # (provider resampling otherwise leaves a spurious frame). The result is
    # drawn back at the exact original document size with high-quality smoothing.
    assert "const diff = _differenceMaskCanvas(beforeSnap, layer.canvas, { threshold: p.diffThreshold, grow: p.diffGrow, feather: p.diffFeather, edgeExcludePx: 0 });" in CONTROL_COMMANDS
    assert "const sceneReplace = diff.changedFraction > 0.5;" in CONTROL_COMMANDS
    assert "const edgeExclude = sceneReplace ? 0 : (explicitEdge != null ? explicitEdge : 3);" in CONTROL_COMMANDS
    assert "if (edgeExclude > 0) _clearMaskEdgeBand(diff.mask, edgeExclude);" in CONTROL_COMMANDS
    assert "if (sceneReplace) _edgeFillFromInterior(layer.ctx, dw, dh, 3);" in CONTROL_COMMANDS
    assert "imageSmoothingQuality = 'high'" in CONTROL_COMMANDS


def test_generative_expand_inpaints_border_and_feathers_seam():
    assert "extend the scene seamlessly, continuing the surrounding content and lighting naturally" in CONTROL_COMMANDS
    assert "_bakeMaskIntoLayer(layer.ctx, blendMask)" in CONTROL_COMMANDS
    assert "const seam = Math.max(12," in CONTROL_COMMANDS
    # Wider feather + a colour-match tint pull the generated border toward the
    # original edge band so the rectangular seam is less visible.
    assert "Math.round(seam * 1.4)" in CONTROL_COMMANDS
    assert "function _edgeBandAverage(canvas, b)" in CANVAS_ANALYSIS
    assert "const edge = _edgeBandAverage(flat, b);" in CONTROL_COMMANDS
    # Border is pre-filled by stretching edge pixels before the inpaint, and
    # the request forwards an explicit step count.
    assert "const steps = Math.max(1, Math.round(Number(p && p.steps) || 4));" in CONTROL_COMMANDS
    assert "steps })" in CONTROL_COMMANDS
    assert "return { width: tw, height: th, layerId: layer.id, seam, steps }" in CONTROL_COMMANDS
    # Expand inpaints from the real content bounds, not the whole document, so
    # uniform blank-canvas margins (white Background) aren't stretched into the
    # new border and continued by the model.
    assert "function _contentBounds()" in CANVAS_ANALYSIS
    assert "function _layerIsUniform(canvas)" in CANVAS_ANALYSIS
    assert "const flat = flatten(); const b = _contentBounds();" in CONTROL_COMMANDS
    assert "mctx.clearRect(b.x, b.y, b.w, b.h);" in CONTROL_COMMANDS


def test_quick_edit_stacks_prompts_as_a_job_queue():
    assert 'class="ge-ai-command-stack" id="ge-ai-command-stack"' in QUICK_EDIT
    assert "let _quickEditActiveJob = null;" in QUICK_EDIT
    assert "const executeQuickEdit = async (prompt, { forceAi = false, _noSelfCheck = false, _retried = false, signal = null } = {})" in QUICK_EDIT
    assert "const renderJobStack = ()" in QUICK_EDIT
    assert "const pumpQuickEdit = async ()" in QUICK_EDIT
    assert "const jobIcon = (status)" in QUICK_EDIT
    assert "status: 'queued'" in QUICK_EDIT
    assert "_quickEditActiveJob = job;" in QUICK_EDIT
    # the old single-flight lock is gone so prompts can be stacked
    assert "let busy" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    assert "setBusy(" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    # finished prompts fade out and auto-dismiss (no persistent history row)
    assert "const dismissJob = (job) =>" in QUICK_EDIT
    assert "setTimeout(() => dismissJob(job), job.status === 'error' ? 3200 : 1600);" in QUICK_EDIT
    assert "ge-ai-job-remove" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    # queue styling ships with the editor stylesheet; the running row uses the
    # app's whirlpool spinner (canvas), not a CSS ring.
    assert ".ge-ai-command-stack" in STYLE
    assert "spinnerModule.createWhirlpool(16)" in QUICK_EDIT
    assert ".ge-ai-job-icon .ai-spinner-whirlpool" in STYLE
    assert ".ge-ai-job-spinner" not in STYLE
    assert "ge-ai-job-leaving" in STYLE
    assert "@keyframes ge-ai-job-in" in STYLE


def test_brush_preset_picker_is_visible_in_the_options_bar():
    # Painting tools surface the preset picker inline instead of hiding it
    # behind the "..." overflow button.
    assert "classList.toggle('ge-has-brush-presets', needsBrush)" in WIRE_TOOLBAR
    # Descendant form: `ge-controls--in-options` sits on the parent
    # `.ge-controls` while `ge-has-brush-presets` is on the child
    # `#ge-brush-controls`, so both classes are never on the same element.
    assert ".ge-controls--in-options .ge-has-brush-presets .ge-brush-preset-row" in STYLE
    assert ".ge-controls--in-options.ge-has-brush-presets .ge-brush-preset-row" not in STYLE


def test_pixel_brush_shows_a_square_cursor():
    # The pixel brush draws hard squares, so the cursor preview is a square
    # snapped to whole pixels rather than a feathered circle.
    assert "const pixelBrush = state.tool === 'pixel' || (!!state.brushPixel && (state.tool === 'brush' || state.tool === 'eraser'));" in DRAW_DISPATCH
    assert "state.cursorEl.classList.toggle('ge-brush-cursor--pixel', pixelBrush);" in DRAW_DISPATCH
    assert ".ge-brush-cursor.ge-brush-cursor--pixel" in STYLE
    assert "border-radius: 0;" in STYLE


def test_quick_edit_is_local_first_and_only_uses_ai_when_needed():
    # LOCAL-FIRST: deterministic client ops run first, then the keyword
    # planner, and only generative / unrecognised prompts reach the server
    # planner (window.geEditorAgent) / AI model.
    assert "_shouldUseAgentEdit" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    assert "const executeQuickEdit = async (prompt, { forceAi = false, _noSelfCheck = false, _retried = false, signal = null } = {})" in QUICK_EDIT
    assert "const _executeQuickEditLocal = async (prompt)" in QUICK_EDIT
    local_at = QUICK_EDIT.index("const _executeQuickEditLocal = async (prompt)")
    agent_at = QUICK_EDIT.index("const executeQuickEdit = async (prompt, { forceAi = false, _noSelfCheck = false, _retried = false, signal = null } = {})")
    assert local_at < agent_at  # deterministic helper defined first, then the wrapper
    wrapper = QUICK_EDIT[agent_at:QUICK_EDIT.index("// Stacked prompt queue", agent_at)]
    # The deterministic local op runs BEFORE the AI agent. Its contract is
    # "return false only when nothing matched" (deterministic branches bail with
    # a bare `return`, so undefined means handled).
    assert "const done = await _executeQuickEditLocal(prompt);" in wrapper
    assert "if (done !== false) return { ok: true };" in wrapper
    assert "agent.run(_enrichLookPrompt(prompt)" in wrapper
    assert wrapper.index("_executeQuickEditLocal(prompt)") < wrapper.index("agent.run(_enrichLookPrompt(prompt)")
    # The keyword planner is tried before the AI agent too, and is guarded
    # against faking generative requests locally.
    assert "const _runLocalPlan = async (prompt)" in QUICK_EDIT
    assert "const _looksGenerative = (text) => {" in QUICK_EDIT
    # The generative gate must catch "add <adjectives> <noun>" and scene changes
    # so they are never faked with a local adjustment.
    assert "const GEN_ADD_NOUNS = " in QUICK_EDIT
    assert r"add\\s+(?:a\\s+|an\\s+|the\\s+)?(?:\\w+\\s+){0,3}?" in QUICK_EDIT
    # Targeted recolours ("recolour ...", "make only ...", "change/turn ... <colour>")
    # must reach the model too, not a global tint.
    assert "const GEN_RECOLOR = " in QUICK_EDIT
    assert r"\brecolou?r\b" in QUICK_EDIT
    assert r"\bmake\s+only\b" in QUICK_EDIT
    # The deterministic fast path must bail out on those recolours instead of
    # satisfying them with a global local adjustment.
    assert "const _looksRecolor = (text) => {" in QUICK_EDIT
    assert "if (_looksRecolor(p)) return false;" in QUICK_EDIT
    assert "const planned = await _runLocalPlan(prompt);" in wrapper
    assert "if (tryLocal && !_looksGenerative(prompt)) {" in wrapper
    assert wrapper.index("_runLocalPlan(prompt)") < wrapper.index("agent.run(_enrichLookPrompt(prompt)")
    # Routing mode selector: auto / gen / edit, with a helper.
    assert "function _getQuickEditMode() {" in QUICK_EDIT
    assert "id=\"ge-ai-command-mode\"" in QUICK_EDIT
    assert "<option value=\"auto\">Auto</option>" in QUICK_EDIT
    assert "<option value=\"gen\">Img Gen</option>" in QUICK_EDIT
    assert "<option value=\"edit\">Img Edit</option>" in QUICK_EDIT
    assert QUICK_EDIT.index('<option value="auto">Auto</option>') < QUICK_EDIT.index('<option value="gen">Img Gen</option>')
    assert "const mode = _getQuickEditMode();" in wrapper
    # Auto/Image/Tab fall through to the IMAGE MODEL, not a filter planner.
    assert "const _runImageModelEdit = async (prompt, { signal = null } = {}) => {" in QUICK_EDIT
    assert "await _runQuickControlOp('ai.generativeFill', { prompt });" in QUICK_EDIT
    assert "return await _runImageModelEdit(prompt, { signal });" in wrapper
    # Agent (planner) is used only in Agent mode.
    assert "const forceAgent = !forceAi && mode === 'agent';" in wrapper
    assert "if (forceAgent) {" in wrapper
    # Quick mode is deterministic only — never a model.
    assert "const quickOnly = !forceAi && mode === 'quick';" in wrapper
    assert "No built-in quick action matched" in wrapper
    # Named-look aliases map phrasings onto the server's recipe keywords so
    # "Blade Runner neon night" hits the cyberpunk instruction edit.
    assert "const _LOOK_ALIASES = [" in QUICK_EDIT
    assert "const _enrichLookPrompt = (text) => {" in QUICK_EDIT
    assert "'cyberpunk'" in QUICK_EDIT
    assert "agent.run(_enrichLookPrompt(prompt)," in QUICK_EDIT
    # A bare crop is deterministic (trim empty borders), never sent to the AI.
    assert "const b = _contentBounds();" in wrapper
    assert "'Nothing to trim — the image already fills the canvas.'" in wrapper
    assert "invoke('document.crop', { x: b.x, y: b.y, width: b.w, height: b.h })" in wrapper
    # Deterministic ops are skipped in agent/image/Tab mode.
    # Deterministic ops run in Auto only; Gen/Edit/Tab skip them.
    assert "const tryLocal = !forceAi && mode === 'auto';" in wrapper
    # Gen = text-to-image on a new layer; Edit = the image edit model only.
    assert "if (mode === 'gen') {" in wrapper
    assert "if (mode === 'edit' && !forceAi) {" in wrapper
    assert "if (tryLocal && /\\b(?:crop|trim)\\b/i.test(cropText) && !hasRatio && !/\\bselection\\b|\\bselected\\b/i.test(cropText)) {" in wrapper


def test_tab_cycles_the_routing_mode():
    # Tab in the Quick Edit box cycles the routing mode (Auto/Quick/Agent/Image)
    # instead of sending the prompt; advertised as a tooltip.
    assert "if (e.key === 'Tab' && !e.shiftKey) {" in QUICK_EDIT
    assert "const opts = Array.from(ms.options).map((o) => o.value);" in QUICK_EDIT
    assert "ms.value = opts[(cur + 1) % opts.length];" in QUICK_EDIT
    assert "ms.dispatchEvent(new Event('change', { bubbles: true }));" in QUICK_EDIT
    assert 'title="Tip: press ↑ to reuse your last prompt, Tab to switch routing mode"' in QUICK_EDIT
    assert 'id="ge-ai-command-hint"' not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS


def test_image_ops_retry_transient_server_failures():
    # A transient 5xx/network hiccup from the image server must not silently
    # leave the canvas unchanged; retry a couple of times with backoff.
    assert "const _retryable = new Set([429, 500, 502, 503, 504]);" in CONTROL_COMMANDS
    assert "const maxAttempts = 3;" in CONTROL_COMMANDS
    assert "await new Promise((r) => setTimeout(r, 700 * attempt));" in CONTROL_COMMANDS
    assert "if (!_retryable.has(res.status)) break;" in CONTROL_COMMANDS


def test_quick_edit_lifts_above_the_mobile_keyboard():
    # Chat-style: the docked Quick Edit bar tracks the on-screen keyboard via
    # visualViewport, polling briefly after focus because iOS fires resize late.
    assert "const _liftQuickEdit = () => {" in QUICK_EDIT
    assert "const visibleBottom = vv ? (vv.offsetTop + vv.height) : window.innerHeight;" in QUICK_EDIT
    assert "wrap.style.setProperty('--ge-ai-lift', lift + 'px');" in QUICK_EDIT
    assert "wrap.classList.toggle('ge-ai-command-lifted', lift > 0);" in QUICK_EDIT
    assert "const _trackLift = () => {" in QUICK_EDIT
    assert "_liftPoller = setInterval(() => { _liftQuickEdit();" in QUICK_EDIT
    assert "input.addEventListener('focus', _trackLift);" in QUICK_EDIT


def test_deterministic_commands_never_reach_the_image_model():
    # resize / save-PSD / vignette / punchy / cinematic must run a local control
    # op, never the image model.
    assert "await _runQuickControlOp('document.resizeCanvas', { width: w, height: h });" in QUICK_EDIT
    assert "await _runQuickControlOp('document.savePsd', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('filters.apply', { id: 'vignette' });" in QUICK_EDIT
    assert "Added punch." in QUICK_EDIT
    assert "Applied a cinematic grade." in QUICK_EDIT
    # "blur the background" is a masked Gaussian blur, never a scene replace.
    assert "await _runQuickControlOp('filters.applyMasked', { id: 'blur-gaussian', radius, invert: true });" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.background', {});" in QUICK_EDIT
    # Tone adjectives are a deterministic grade, not a creative repaint.
    assert "|cinematic|dramatic|epic|dreamy|ethereal|moody|atmospheric|" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    # The vague->image fallback must not swallow a prompt a local op can handle.
    assert "A prompt a deterministic control op can handle is never \"vague\"" in QUICK_EDIT


def test_quick_edit_has_a_harmonize_action_that_prompts_the_model():
    # A named "Harmonize" action blends every layer into one coherent image via
    # the image model, using a purpose-built prompt and running in every mode.
    assert "const _HARMONIZE_PROMPT = 'Blend all the composited elements into one coherent" in QUICK_EDIT
    assert "const _isHarmonizeIntent = (text) => {" in QUICK_EDIT
    assert "if (_isHarmonizeIntent(prompt)) {" in QUICK_EDIT
    assert "return await _runImageModelEdit(_HARMONIZE_PROMPT, { signal });" in QUICK_EDIT
    assert "insert: 'harmonize the layers'" in QUICK_EDIT


def test_ai_work_glows_the_canvas():
    assert "function _setCanvasAiBusy(busy)" in QUICK_EDIT
    assert "area.classList.toggle('ge-canvas-ai-busy', !!busy);" in QUICK_EDIT
    assert "_setCanvasAiBusy(kind === 'running');" in QUICK_EDIT
    # The skeleton covers the WHOLE canvas area (edge to edge), not just the
    # letterboxed image, so it reaches the sides instead of reading as a square.
    assert "function _aiBusyTargetRect()" in QUICK_EDIT
    assert "width: Math.max(1, area.clientWidth)," in QUICK_EDIT
    assert "height: Math.max(1, area.clientHeight)," in QUICK_EDIT
    assert "area.style.setProperty('--ge-ai-busy-w'" in QUICK_EDIT
    assert ".ge-canvas-area.ge-canvas-ai-busy::after" in STYLE
    assert "background: color-mix(in srgb, var(--bg, #111) 62%, transparent);" in STYLE
    assert "left: var(--ge-ai-busy-x, 0px);" in STYLE
    assert "width: var(--ge-ai-busy-w, 100%);" in STYLE
    assert "@keyframes ge-ai-canvas-sheen" in STYLE
    # The busy glow is an ASCII rendering of the fireflies drift (the yoyo
    # theme's ascii-fireflies look), scoped to the same busy rect: the field is
    # simulated offscreen then mapped to a glyph ramp.
    assert "function _aiFirefliesStart()" in QUICK_EDIT
    assert "function _aiFirefliesStop()" in QUICK_EDIT
    assert "el.className = 'ge-ai-ascii-fireflies';" in QUICK_EDIT
    assert "const ramp = ' .,:;irsXA253hMHGS#9B&@';" in QUICK_EDIT
    assert "st.el.textContent = lines.join('\\n');" in QUICK_EDIT
    assert "_aiFirefliesStart();" in QUICK_EDIT
    assert "_aiFirefliesStop();" in QUICK_EDIT
    assert ".ge-canvas-area .ge-ai-ascii-fireflies" in STYLE
    assert ".ge-canvas-area.ge-canvas-ai-busy .ge-ai-ascii-fireflies { opacity: 1; }" in STYLE
    # The skeleton is the photo turned into ASCII (transparent glyphs + a glow
    # sweep), stretched across the whole canvas area, not a simulated firefly
    # field.
    assert "sctx.drawImage(main, 0, 0, main.width, main.height, 0, 0, source.width, source.height);" in QUICK_EDIT
    assert "background: transparent !important;" in STYLE
    # The old canvas-wide pulse is gone.
    assert ".ge-canvas-area.ge-canvas-ai-busy .ge-main-canvas" not in STYLE
    assert "@keyframes ge-ai-canvas-pulse" not in STYLE


def test_footer_shows_active_edit_model():
    topbar = (ROOT / "static/js/editor/build/topbar.js").read_text()
    models = (ROOT / "static/js/editor/ai-models.js").read_text()
    assert 'id="ge-status-model"' in topbar
    assert "class=\"ge-status-model\"" in topbar
    assert ".ge-status-model" in STYLE
    assert "export function updateFooterEditModel()" in models
    assert "export function resolveQuickEditModel()" in models
    assert "const info = resolveQuickEditModel();" in models
    assert "el.textContent = `Edit: ${label}`;" in models
    # Wired both after load and on inpaint-select change.
    assert "updateFooterEditModel();" in models
    assert "listen(aiInpaintSelect, 'change', () => updateFooterEditModel());" in models
    assert "signal: listeners.signal" in models


def test_quick_edit_has_a_model_picker():
    models = (ROOT / "static/js/editor/ai-models.js").read_text()
    # The picker lives in the AI settings dialog, opened from the editor
    # footer (the Quick Edit box itself holds no model UI).
    assert 'id="ge-ai-command-model"' in AI_SETTINGS
    assert 'class="ge-ai-command-model"' in AI_SETTINGS
    assert "ge-ai-command-modelrow" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    assert 'id="ge-ai-command-settings"' not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    assert "createAiSettings({ container })" in EDITOR
    assert "window.geEditorAiSettings = _aiSettings;" in EDITOR
    assert "aiBtn.id = 'ge-ai-settings-btn';" in EDITOR
    assert "aiBtn.addEventListener('click', () => _aiSettings?.open());" in EDITOR
    # The agent request carries the selected model.
    assert "function _getSelectedQuickEditModel()" in QUICK_EDIT
    assert "getModel: () => _getSelectedQuickEditModel()," in AGENT_SESSION
    # Populated from the provider list and persisted per user.
    assert "aiCommandSelect.innerHTML = '<option value=\"\">Same as generation</option>';" in models
    assert "localStorage.setItem('ge-ai-command-model'" not in models
    assert "localStorage.getItem('ge-ai-command-model')" not in models
    assert 'saveImagePreferences({ [key]: model })' in AI_SETTINGS
    # Styled.
    assert ".ge-ai-settings-card" in STYLE
    assert ".ge-ai-command-model" in STYLE
    assert ".ge-ai-command-settings" not in STYLE


def test_quick_edit_has_an_agent_model_picker():
    models = (ROOT / "static/js/editor/ai-models.js").read_text()
    agent = (ROOT / "static/js/editor/editor-agent.js").read_text()
    # The agent (planner) picker sits in the AI settings dialog.
    assert 'id="ge-ai-command-agent-model"' in AI_SETTINGS
    assert "Recommended, not required" in AI_SETTINGS
    assert "function _getSelectedQuickEditAgentModel()" in QUICK_EDIT
    assert "getAgentModel: () => _getSelectedQuickEditAgentModel()," in AGENT_SESSION
    # Local/hosted agent models are dynamically discovered via /api/editor/agent-models;
    # private Tailscale/CGNAT IPs must not be hardcoded in frontend source.
    assert "export function resolveQuickEditAgentModel()" in models
    assert "export const QUICK_EDIT_AGENT_OPTIONS" in models
    assert "Server default (hosted planner)" in models
    assert "100.69.120.65" not in models
    assert "/api/editor/agent-models" in models
    assert "localStorage.setItem('ge-ai-command-agent-model', aiCommandAgentSelect.value)" in models
    assert "localStorage.getItem('ge-ai-command-agent-model')" in models
    # The request carries the agent model.
    assert "agent_model: (agentInfo && agentInfo.agent) || ''" in agent
    assert "getAgentModel = null," in agent


def test_quick_edit_hybrid_fast_path_handles_deterministic_intents_without_ai():
    # Deterministic intents bypass the LLM entirely (no model call) so they are
    # fast and reliable regardless of the planner's quality.
    assert "window.geQuickEditRun = (prompt, opts) => executeQuickEdit(prompt, opts || {});" in QUICK_EDIT
    # Selection commands.
    assert "await _runQuickControlOp('selection.selectAll', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.deselect', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.invert', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.subject', { label: 'person' });" in QUICK_EDIT
    # Fill / paint bucket (canvas-colour targeting + region selection fallback).
    assert "function _namedRgb(name)" in CANVAS_ANALYSIS
    assert "function _findColorPoint(layer, rgb, tol = 60)" in CANVAS_ANALYSIS
    assert "await _runQuickControlOp('fill.flood', { x: pt.x, y: pt.y, color, tolerance: 60 });" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.fill', { color });" in QUICK_EDIT
    # "fill the canvas with <colour>" fills the WHOLE canvas (select all -> fill),
    # not just the connected region around the centre — but NOT when the request
    # is a generative extend/expand ("extend the canvas to 16:9 with generative fill").
    assert "const _fillIsGenerative = /\\b(?:extend|expand|generative|genfill|outpaint|aspect|ratio)\\b|\\d+\\s*:\\s*\\d+/.test(p);" in QUICK_EDIT
    assert "if (!_fillIsGenerative && (/\\bfill\\b|\\bflood\\s*fill\\b|\\bpaint\\s*bucket\\b/.test(p)) && /\\b(?:canvas|whole|entire|everything|all|layer)\\b/.test(p)) {" in QUICK_EDIT
    assert "const fillAllColor = fillWith ? _colorForName(fillWith[1]) : (_fillFgBg || state.color || '#000000');" in QUICK_EDIT
    assert "_setAiCommandStatus('Filled the canvas.', 'done');" in QUICK_EDIT
    assert "label: 'Fill canvas'" in QUICK_EDIT
    # Align + text edit.
    assert "await _runQuickControlOp('layers.align', { mode });" in QUICK_EDIT
    assert "await _runQuickControlOp('text.edit', tp);" in QUICK_EDIT
    # The command-box queue runs the same hybrid entry point.
    assert "await executeQuickEdit(job.prompt, { forceAi: !!job.forceAi, signal: controller ? controller.signal : null });" in QUICK_EDIT
    # Portrait attributes take dedicated, observable ops instead of the blanket
    # "enhance face" AI pass.
    assert "await _runQuickControlOp('retouch.teeth', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.samText', { text: 'eyes' });" in QUICK_EDIT
    assert "await _runQuickControlOp('adjustments.applyMasked', { brightness: 18, contrast: 8 });" in QUICK_EDIT
    assert "const _portraitAttr = /" in QUICK_EDIT
    assert "if (/\\b(face|portrait|selfie)\\b/.test(p) && !_portraitAttr) {" in QUICK_EDIT
    assert "blemishes?|acne|pores|blackheads?" in QUICK_EDIT
    # Tone branches must not swallow generative prompts (e.g. "replace the
    # background ... and make it cooler", "remove the person ... warm up").
    assert "if (/\\b(warm|warmer|warmth)\\b/.test(p) && !_looksGenerative(p)) {" in QUICK_EDIT
    assert "if (/\\b(cool|cooler|colder|moody|teal)\\b/.test(p) && !_looksGenerative(p)) {" in QUICK_EDIT
    assert "if (/\\b(brighten|brighter|lighten|exposure|too\\s+dark|backlit|well[-\\s]*lit)\\b/.test(p) && !_looksGenerative(p)) {" in QUICK_EDIT
    assert "if (/\\b(darken|darker|dimmer|reduce\\s+exposure|too\\s+bright)\\b/.test(p) && !_looksGenerative(p)) {" in QUICK_EDIT



def test_align_does_not_swallow_add_text_requests():
    editor = (ROOT / "static/js/galleryEditor.js").read_text()
    # "add a subtitle ... and align it" must add the text, not just align.
    assert "const alignWantsText = " in QUICK_EDIT
    assert "if (/\\balign\\b/.test(p) && alignM && !alignWantsText) {" in QUICK_EDIT
    nl = (ROOT / "static/js/editor/nl-edit.js").read_text()
    # add-text wins over effect/align words; only real text-edit attributes exclude it.
    assert "const existingText = " in nl
    assert "if (wantsAddText && !existingText && !/\\b(font|bigger|smaller|larger|colour|color)\\b/.test(p)) {" in nl
    assert "|| /\\bwith\\s+the\\s+(?:text|title|word|caption|label)\\b/i.test(prompt)" in nl


def test_quick_edit_vl_self_check_retries_once():
    # Generative and "look" edits get a VL self-check: the agent VL compares
    # BEFORE/AFTER and may request a single retry.
    assert "const _looksLook = (text) =>" in QUICK_EDIT
    assert "const _captureShot = async () => {" in QUICK_EDIT
    assert "const _vlJudgeAfter = async (prompt, before, after) => {" in QUICK_EDIT
    assert "const selfCheckEligible = !_noSelfCheck" in QUICK_EDIT
    assert "&& (_looksGenerative(prompt) || _looksLook(prompt));" in QUICK_EDIT
    assert "if (selfCheckEligible && !_retried) {" in QUICK_EDIT
    assert "const retryOut = await executeQuickEdit(judge.retryPrompt || prompt, { forceAi: true, _noSelfCheck: true, _retried: true, signal });" in QUICK_EDIT
    # A retry that does not succeed keeps the first accepted attempt (ok).
    assert "if (retryOut && retryOut.ok) return retryOut;" in QUICK_EDIT
    # The judge talks to the agent VL (OpenAI-compatible chat/completions).
    assert "ep.replace(/\\/$/, '') + '/chat/completions'" in QUICK_EDIT
    assert "Reply with EXACTLY ONE word: \"FAIL\"" in QUICK_EDIT
    # It prefers a same-origin proxy (the VL server has no CORS headers) and
    # falls back to the direct endpoint.
    assert "fetch('/api/editor/self-check'" in QUICK_EDIT
    assert "const parseJudge = (txt) => {" in QUICK_EDIT


def test_self_check_is_off_by_default_with_an_opt_in_toggle():
    # Self-check is opt-in: off unless the user enables "Double-check AI edits".
    assert "window.geQuickEditSelfCheck === true" in QUICK_EDIT
    # The toggle moved into the AI settings dialog.
    assert 'id="ge-ai-command-selfcheck"' in AI_SETTINGS
    assert "Double-check AI edits" in AI_SETTINGS
    assert "localStorage.getItem('ge-ai-self-check') === '1'" in QUICK_EDIT
    assert "localStorage.setItem('ge-ai-self-check', selfCheckToggle.checked ? '1' : '0')" in QUICK_EDIT


def test_remove_background_chains_a_tone_step():
    # "remove the background and make it brighter" must do both, not drop the tone.
    assert "await _runQuickControlOp('ai.removeBackground', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('adjustments.apply', { type: 'brightness-contrast', params: { brightness: 16, contrast: 4 } });" in QUICK_EDIT
    assert "await _runQuickControlOp('adjustments.apply', { type: 'white-balance', params: { temperature: 18 } });" in QUICK_EDIT


def test_remove_background_intent_matches_common_phrasings():
    # The bg-removal fast path must catch "removal" (not just "remove"),
    # "bg remov", "remove bg", "no background", "cutout", "isolate the
    # subject" etc. — otherwise these fall through to the AI agent.
    assert "const _looksBackgroundRemoval = " in QUICK_EDIT
    assert "remov\\w*|erase|delete|drop|get\\s*rid\\s*of|cut\\s*out|cutout|knock\\s*out|isolate|strip|clear|transparent|no|without|rm" in QUICK_EDIT
    assert "if (_looksBackgroundRemoval(p)) {" in QUICK_EDIT


def test_remove_background_never_falls_back_to_the_generative_model():
    # A rembg outage must report the failure, not send "remove background" to
    # the image model (which repainted a blank canvas instead).
    guard = QUICK_EDIT[QUICK_EDIT.index("if (_looksBackgroundRemoval(prompt) && "):]
    guard = guard[:guard.index("// Explicit \"harmonize / blend the layers\"")]
    assert "await _executeQuickEditLocal(prompt);" in guard
    assert "Could not remove the background:" in guard
    assert "_runImageModelEdit" not in guard


def test_remove_background_mask_is_a_layer_mask():
    # The removal cutout must be a real LAYER mask (applied with destination-in),
    # not a selection overlay — otherwise the background is never removed.
    assert "name: 'Background removed', canvas: cut, ctx: cctx, visible: true, mode: 'layer', space: 'layer', linked: true, offset: { x: 0, y: 0 } }" in CONTROL_COMMANDS
    assert "mode: 'selection' }" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS


def test_masked_adjust_supports_hue_rotation():
    # adjustments.applyMasked must accept a `hue` (degrees) that rotates hue in
    # HSL, preserving lightness/saturation — so a shaded object can be recoloured
    # (red car -> blue) instead of flattened to a fill.
    assert "const hue = Number(opts.hue) || 0;" in CONTROL_COMMANDS
    assert "hh = (hh + (hue * rotWeight) / 360) % 1;" in CONTROL_COMMANDS
    assert "hue rotation in degrees (0-360) that preserves lightness and saturation" in CONTROL_COMMANDS
    # The rotation is limited to pixels near the source hue (soft falloff) and
    # gated by saturation, so windows/chrome keep their colour.
    assert "let hueCenter = null;" in CONTROL_COMMANDS
    assert "const satW = Math.max(0, Math.min(1, (s - 0.12) / 0.18));" in CONTROL_COMMANDS
    assert "const inner = 0.06, outer = 0.17;" in CONTROL_COMMANDS
    assert "sourceHue" in CONTROL_COMMANDS


def test_sam_text_falls_back_to_color_range_when_empty():
    # When SAM returns an empty mask, selection.samText falls back to a
    # colour-range selection if the caller supplies fallbackColor.
    assert "selection.samText': { description:" in CONTROL_COMMANDS
    assert "fallbackColor" in CONTROL_COMMANDS
    assert "if (empty && p.fallbackColor) {" in CONTROL_COMMANDS
    assert "Color range selection (SAM fallback)" in CONTROL_COMMANDS
    assert "_colorRangeMask(src.data, src.w, src.h, target, fuzz)" in CONTROL_COMMANDS


def test_masked_hue_saturation_mode_uses_delta_saturation():
    # HARNESS sends {hue:<delta>, saturation:0, mode:'hue-saturation'} for a
    # recolour; saturation must be read as a delta (0 = unchanged), not a factor
    # (0 = grey), so the hue-rotated object keeps its colour.
    assert "if (opts.mode === 'hue-saturation') saturation = 1 + saturation / 100;" in CONTROL_COMMANDS


def test_quick_edit_handles_undo_and_redo_locally():
    # "undo"/"redo" are deterministic actions, never a model call.
    assert "await _runQuickControlOp('history.redo', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('history.undo', {});" in QUICK_EDIT
    assert "label: 'Undo'" in EDITOR
    # Completion feedback is silenced (no lingering "Done." text).
    assert "Agent applied" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    assert "_setAiCommandStatus('Done.', 'done');" not in EDITOR + QUICK_EDIT + CONTROL_COMMANDS
    assert QUICK_EDIT.count("_setAiCommandStatus('', '');") >= 2


def test_quick_edit_lists_every_tool_with_its_icon():
    # Every toolbar tool is offered in Quick Edit, carrying its SVG icon.
    assert "const _QUICK_EDIT_TOOL_SUGGESTIONS = Object.entries(_TOOLS).map(([id, t]) => ({" in QUICK_EDIT
    assert "const _QUICK_EDIT_CATALOG = [..._QUICK_EDIT_TOOL_SUGGESTIONS, ..._AI_COMMAND_SUGGESTIONS];" in QUICK_EDIT
    assert "toolId: id," in QUICK_EDIT
    assert "icon: t.icon || ''," in QUICK_EDIT
    assert "if (!q) return [];" in QUICK_EDIT
    # The suggestion row renders the icon and selecting a tool switches tools.
    assert '<span class="ge-ai-command-suggestion-icon" aria-hidden="true">${item.icon || \'\'}</span>' in QUICK_EDIT
    assert "if (item.toolId) {" in QUICK_EDIT
    assert "_clickToolButton(item.toolId);" in QUICK_EDIT
    # A deterministic tool-switch branch handles "use the eraser tool".
    assert "function _matchTool(text) {" in QUICK_EDIT
    assert "const toolId = _matchTool(p);" in QUICK_EDIT
    assert "_clickToolButton(toolId);" in QUICK_EDIT
    style = (ROOT / "static/css/13-image-editor.css").read_text(encoding="utf-8")
    assert ".ge-ai-command-suggestion-icon" in style
    assert "grid-template-columns: 22px 38px minmax(82px, auto) minmax(0, 1fr);" in style


def test_quick_edit_can_cancel_an_in_flight_ai_request():
    # A running Quick Edit job shows a Cancel button that aborts the request and
    # clears the row + status + canvas glow.
    assert 'class="ge-ai-job-cancel"' in QUICK_EDIT
    assert "const cancelJob = (job) => {" in QUICK_EDIT
    assert "job.cancelled = true;" in QUICK_EDIT
    assert "job.controller?.abort();" in QUICK_EDIT
    assert "_setAiCommandStatus('', '');" in QUICK_EDIT
    # A cancelled request must not fall through and silently re-run on the
    # client planner.
    assert "if (signal && signal.aborted) {" in QUICK_EDIT
    assert "return { ok: false, cancelled: true };" in QUICK_EDIT
    # Each job owns an AbortController threaded through executeQuickEdit/agent.run.
    assert "const controller = (typeof AbortController === 'function') ? new AbortController() : null;" in QUICK_EDIT
    assert "signal: controller ? controller.signal : null" in QUICK_EDIT
    assert "if (job.cancelled) continue;" in QUICK_EDIT
    # The agent forwards the abort signal to fetch.
    assert "async function run(prompt, { onStep: stepCb = null, signal = null } = {})" in AGENT
    assert "signal: signal || undefined," in AGENT


def test_quick_edit_repaints_creative_prompts_with_the_model():
    # Creative / artistic intent must repaint the image (select-all + generative
    # fill), not apply a generic vibrance/brightness tweak.
    assert "const _CREATIVE_STYLES = " in QUICK_EDIT
    assert "const _looksCreative = (text) =>" in QUICK_EDIT
    assert "cyberpunk|vaporwave|synthwave" in QUICK_EDIT
    assert "if (_looksCreative(p) && !/\\b(?:remove|erase|delete|replace)\\b/.test(p)) {" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.selectAll', {});" in QUICK_EDIT
    assert "await _runQuickControlOp('ai.generativeFill', { prompt });" in QUICK_EDIT
    assert "await _runQuickControlOp('selection.deselect', {});" in QUICK_EDIT


def test_quick_edit_falls_back_to_the_image_model_for_vague_prompts():
    assert "const _VAGUE_PATTERNS = " in QUICK_EDIT
    assert "const _isVague = (text) => {" in QUICK_EDIT
    # A recognized generative prompt ("make it look snowy") must NOT be treated
    # as a vague look just because it contains the word "look".
    assert "if (_looksLook(s) && !_NAMED_LOOK.test(s) && !_looksGenerative(s)) return true;" in QUICK_EDIT
    # A vague/unrecognised prompt is handed to the image model, not dead-ended.
    assert "if (mode === 'auto' && !forceAi && _isVague(prompt)) {" in QUICK_EDIT
    assert "Interpreting with the image model" in QUICK_EDIT
    assert "return await _runImageModelEdit(prompt, { signal });" in QUICK_EDIT


def test_auto_scopes_generative_edits_to_named_regions():
    # In Auto mode a generative prompt that names a region (sky/clouds/moon/
    # background) selects that region first, so the image model only repaints
    # that area (a whole-frame unmasked edit was the commonest weak case).
    assert "const _regionSelectionOp = (text) => {" in QUICK_EDIT
    assert "return 'selection.sky';" in QUICK_EDIT
    assert "return 'selection.background';" in QUICK_EDIT
    assert "const namedRegion = _regionSelectionOp(prompt);" in QUICK_EDIT
    assert "scoped = !!(state.wandMask && state.wandMask.width && state.wandMask.height);" in QUICK_EDIT
    assert "if (!scoped) await _runQuickControlOp('selection.selectAll', {});" in QUICK_EDIT
    # Generative prompts skip the client keyword planner (so a sky/foreground
    # "add X" reaches the model, not a local region toning).
    assert "if (tryLocal && !_looksGenerative(prompt)) {" in QUICK_EDIT
    # Extend/outpaint to a ratio grows the canvas and generative-fills the border.
    assert "const ratioAsk = prompt.match(" in QUICK_EDIT
    assert "await _runQuickControlOp('ai.outpaint', { prompt, ratio: `${ratioAsk[1]}:${ratioAsk[2]}`, size: `${tw}x${th}`, steps: 4 });" in QUICK_EDIT
    # The dedicated server outpaint pipeline (pad + strip inpaint + tone match).
    assert "const _aiOutpaint = async (prompt, opts = {}) => {" in CONTROL_COMMANDS
    assert "await _aiEditCanvas('/api/image/outpaint', payload, { keepNaturalSize: true });" in CONTROL_COMMANDS
    assert "const { canvas } = await _aiEditCanvas('/api/image/outpaint', payload, { keepNaturalSize: true });" in CONTROL_COMMANDS
    assert "'ai.outpaint': { description:" in CONTROL_COMMANDS


def test_background_replacement_uses_the_dedicated_server_pipeline():
    # 'put her on a beach' / 'replace the background with mountains' route to the
    # dedicated replace-background endpoint (server derives the subject mask,
    # repaints the inverse, harmonises + contact shadow, pastes the subject back)
    # instead of a masked generative fill.
    assert "const _aiReplaceBackground = async (prompt) => {" in CONTROL_COMMANDS
    assert "await _aiEditCanvas('/api/image/replace-background', {" in CONTROL_COMMANDS
    assert "const { canvas } = await _aiEditCanvas('/api/image/replace-background', {" in CONTROL_COMMANDS
    assert "_placeResultLayer(canvas, 'Background replaced')" in CONTROL_COMMANDS
    assert "'ai.replaceBackground': { description:" in CONTROL_COMMANDS
    assert "run: (p) => _aiReplaceBackground((p && p.prompt) || '')" in CONTROL_COMMANDS
    assert "if (regionOp === 'selection.background') {" in QUICK_EDIT
    assert "await _runQuickControlOp('ai.replaceBackground', { prompt, steps: 4 });" in QUICK_EDIT


def test_background_prompts_respect_the_chosen_mode_and_model():
    # The replace-background pipeline exists only on the user's own image server:
    # Edit mode and hosted models get a normal whole-image edit, and so does any
    # server that rejects the pipeline.
    assert "(_getQuickEditMode() === 'edit' || isHostedEditEndpoint(resolveQuickEditModel()?.endpoint))" in QUICK_EDIT
    assert "let regionOp = wholeImage ? null : namedRegion;" in QUICK_EDIT
    assert "(!['gen', 'edit'].includes(mode) || _isBareBackgroundRemoval(prompt))" in QUICK_EDIT


def test_quick_edit_can_ai_fill_the_empty_canvas():
    # "ai fill" / "fill the empty areas" / "complete the canvas" builds a mask
    # from the transparent pixels and inpaints them with the image model.
    assert "const _aiFillEmpty = async (prompt) => {" in CONTROL_COMMANDS
    assert "const on = data[i + 3] < 16 ? 255 : 0;" in CONTROL_COMMANDS
    assert "'the canvas has no empty areas to fill'" in CONTROL_COMMANDS
    assert "state.wandMask = mask;" in CONTROL_COMMANDS
    assert "await _aiInpaintSelection(prompt || 'continue the surrounding scene" in CONTROL_COMMANDS
    assert "'ai.fillEmpty': { description:" in CONTROL_COMMANDS
    assert "label: 'AI fill'" in QUICK_EDIT
    assert "await _runQuickControlOp('ai.fillEmpty'," in QUICK_EDIT
    # An extend/resize prompt ("extend to 16:9 with generative fill") must NOT
    # be swallowed by the AI-fill branch; it falls through to the extend logic.
    assert "const _extendAsk = " in QUICK_EDIT
    assert "\\boutpaint\\b/i.test(p) && !_extendAsk && !_fillRegion)" in QUICK_EDIT


def test_quick_edit_shows_a_real_progress_bar():
    # The Quick Edit box carries a progress bar (kept alongside the skeleton).
    assert 'id="ge-ai-command-progress"' in QUICK_EDIT
    assert 'id="ge-ai-command-progress-fill"' in QUICK_EDIT
    assert 'id="ge-ai-command-progress-label"' in QUICK_EDIT
    # Poller helpers and the poll itself.
    assert "function _startAiProgress(requestId)" in QUICK_EDIT
    assert "function _stopAiProgress()" in QUICK_EDIT
    assert "function _setAiProgress(frac, label)" in QUICK_EDIT
    assert "fetch(`/api/image/edit-progress?request_id=${encodeURIComponent(requestId)}`" in QUICK_EDIT
    # The edit request carries the request_id the server keys progress on.
    assert "const requestId = 'qe-' + Date.now().toString(36)" in CONTROL_COMMANDS
    assert "const body = JSON.stringify({ image, width: flat.width, height: flat.height, request_id: requestId, ...payload });" in CONTROL_COMMANDS
    assert "_startAiProgress(requestId);" in CONTROL_COMMANDS
    assert "_stopAiProgress();" in CONTROL_COMMANDS
    # Styling exists.
    assert ".ge-ai-command-progress {" in STYLE
    assert ".ge-ai-command-progress-fill {" in STYLE


def test_rulers_default_off_on_phones():
    # Audit 2026-10-11 #6: the rulers eat scarce canvas width on a phone, so
    # the editor opens with them hidden (View > Rulers can still enable them).
    assert "window.matchMedia('(max-width: 700px)').matches" in EDITOR
    assert "state.rulersVisible = false;" in EDITOR


def test_generation_503_is_handled_gracefully():
    # Image generation (/v1/images/generations) can be disabled server-side
    # (returns 503). Surface a clear message and do not retry immediately.
    assert "if (status === 503) return _GEN_DISABLED_MSG;" in EDITOR
    assert "_GEN_DISABLED_MSG = 'Image generation is switched off on the server at the moment.'" in EDITOR
    assert "formatError: _generationErrorMessage" in CONTROL_COMMANDS


def test_sending_a_prompt_returns_focus_to_the_document():
    # After Enter the prompt box used to keep focus, so pressing V (Move) or B
    # (Brush) typed into an empty prompt instead of switching tools.
    start = QUICK_EDIT.index("const enqueueQuickEditJob = (prompt, forceAi = false) => {")
    body = QUICK_EDIT[start:start + 1400]
    assert "input.blur();\n      pumpQuickEdit();" in body
    assert "input.focus();\n      pumpQuickEdit();" not in body


def test_edit_scope_control_chooses_all_layers_or_the_selected_layer():
    # "Edit" used to always send the flattened document; the scope control next
    # to the routing dropdown lets the selected layer be sent on its own.
    assert 'id="ge-ai-command-scope"' in QUICK_EDIT
    assert '<option value="all">All layers</option>' in QUICK_EDIT
    assert '<option value="layer">This layer</option>' in QUICK_EDIT
    assert "localStorage.getItem('ge-ai-command-edit-scope')" in CONTROL_COMMANDS
    assert "localStorage.setItem('ge-ai-command-edit-scope', scopeSelect.value);" in QUICK_EDIT
    assert "scopeSelect.hidden = modeSelect.value === 'gen';" in QUICK_EDIT
    assert "const _aiEditSourceCanvas = () => {" in CONTROL_COMMANDS
    assert "const flat = _aiEditSourceCanvas();" in CONTROL_COMMANDS
    assert "if (scope !== 'layer') return flatten();" in CONTROL_COMMANDS
    assert "out.getContext('2d').drawImage(layer.canvas, off.x, off.y);" in CONTROL_COMMANDS
    assert ".ge-ai-command .ge-ai-command-scope" in STYLE


def test_cancel_aborts_the_in_flight_image_request():
    # Cancel used to drop the row but leave the model call running, so the
    # result still landed on the canvas. The job must abort the actual fetch.
    assert "let _aiEditAbort = null;" in QUICK_EDIT
    # The request lives in galleryEditor.js and reaches the variable through
    # the accessors quick-edit.js returns.
    assert "const _setAiEditAbort = (controller) => { _aiEditAbort = controller; };" in QUICK_EDIT
    assert "_setAiEditAbort(_ctl);" in CONTROL_COMMANDS
    assert "if (_getAiEditAbort() === _ctl) _setAiEditAbort(null);" in CONTROL_COMMANDS
    cancel = QUICK_EDIT[QUICK_EDIT.index("const cancelJob = (job) => {"):]
    cancel = cancel[:cancel.index("_setAiCommandStatus('', '');")]
    assert "try { _aiEditAbort?.abort(); } catch (_) {}" in cancel
    css = (ROOT / "static/css/13-image-editor.css").read_text(encoding="utf-8")
    block = css[css.index(".ge-ai-job-cancel {"):]
    block = block[:block.index("}")]
    assert "top: -2px;" in block


def test_quick_edit_tool_suggestion_enter_launches_the_tool_action():
    # A filtered tool row + Enter should switch to the tool and, for tools with
    # a one-click action (Bg Remove), launch that action directly. It must not
    # enqueue a Quick Edit AI job for the tool name.
    assert "toolAction: id === 'rembg' ? '#ge-rembg-run' : null" in QUICK_EDIT
    assert "runPrompt" not in QUICK_EDIT
    branch = QUICK_EDIT[QUICK_EDIT.index("if (item.toolId) {"):QUICK_EDIT.index("input.value = item.insert;")]
    assert "input.value = '';" in branch
    assert "if (run && item.toolAction) {" in branch
    assert "requestAnimationFrame(() => action.click());" in branch
    assert "form.requestSubmit()" not in branch
