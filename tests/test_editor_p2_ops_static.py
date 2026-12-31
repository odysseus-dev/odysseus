from pathlib import Path

from tests.helpers.asset_versions import asset_ref


ROOT = Path(__file__).resolve().parents[1]

# New P2 (Photoshop/MCP parity) control ops that must be registered in the
# editor control handler map and advertised in the planner catalog.
P2_OPS = [
    'layers.rename', 'layers.setVisibility', 'layers.reorder', 'layers.rasterize',
    'layers.mergeDown', 'layers.flatten', 'layers.align',
    'selection.polygon', 'selection.fill', 'selection.delete', 'selection.copy',
    'selection.paste', 'selection.feather', 'selection.expand', 'selection.contract',
    'text.edit', 'document.crop', 'document.savePsd', 'document.exportLayers',
    'layers.addStyle',
    'document.list', 'document.duplicate', 'document.create', 'document.switch', 'document.openPsd',
    'document.extend',
]


def test_gallery_editor_registers_p2_ops():
    src = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    missing = [op for op in P2_OPS if f"'{op}':" not in src]
    assert not missing, f'control-commands.js missing P2 ops: {missing}'


def test_planner_catalog_advertises_p2_ops():
    src = (ROOT / 'static/js/editor/nl-edit.js').read_text(encoding='utf-8')
    missing = [op for op in P2_OPS if op not in src]
    assert not missing, f'nl-edit.js OP_CATALOG missing P2 ops: {missing}'


def test_selection_grow_helper_present():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert 'const _growMaskCanvas =' in control_commands
    assert "'selection.expand'" in control_commands and "'selection.contract'" in control_commands


def test_layer_mask_maps_document_selection_by_layer_offset():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert "'layers.addMaskFromSelection':" in control_commands
    assert 'const ox = -(off.x || 0)' in control_commands and 'oy = -(off.y || 0)' in control_commands
    assert 'mctx.drawImage(state.wandMask, ox, oy)' in control_commands


def test_paste_uses_params_and_upscale_has_basic_fallback():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert "run: (p = {}) => { if (!state.internalClipboard)" in control_commands
    assert 'imageSmoothingQuality' in control_commands and 'basic upscale' in control_commands
    assert "['checkpoint_unavailable', 'dependency_unavailable'].includes(e?.code)" in control_commands
    assert 'error.code = data.error_code' in control_commands


def test_run_editor_script_op_present_and_advertised():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    catalog = (ROOT / 'static/js/editor/nl-edit.js').read_text(encoding='utf-8')
    assert "'run_editor_script':" in control_commands
    assert 'control.describe(op)' in control_commands
    assert 'run_editor_script' in catalog


def test_layer_style_op_present():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    retained = (ROOT / 'static/js/editor/retained-effects.js').read_text(encoding='utf-8')
    assert "'layers.addStyle':" in control_commands
    assert 'function _applyLayerStyleNonInteractive' in retained


def test_layer_style_op_accepts_retained_effect_types():
    # The agent emits effect types like drop-shadow / stroke / color-overlay that
    # live in effects.js (EFFECT_TYPES), not in LAYER_STYLES; the op must accept both.
    retained = (ROOT / 'static/js/editor/retained-effects.js').read_text(encoding='utf-8')
    assert 'defaultEffectParams as _defaultEffectParams' in retained
    assert 'EFFECT_TYPES_LIST as _effectTypesList' in retained
    assert "_effectTypesList.includes(type)" in retained
    assert 'function _mergeEffectParams' in retained
    assert "'drop-shadow'" in (ROOT / 'static/js/editor/effects.js').read_text(encoding='utf-8')


def test_adjustments_apply_accepts_model_shorthand():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert 'const _ADJ_SHORTHAND =' in control_commands
    assert 'const _normalizeAdjustmentArgs =' in control_commands
    assert 'p.type || p.adjustment || p.adjustmentType' in control_commands
    assert "p.value != null" in control_commands
    assert "'adjustments.apply': { description: 'Add an adjustment layer and commit it with params ({type,params};" in control_commands


def test_adjustments_apply_clips_to_target_pixel_layer():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    # The agent's adjustments.apply must not bleed onto the document background /
    # letterbox: it is clipped to the target pixel layer and respects its alpha.
    assert 'l.clipped = true;' in control_commands
    assert '_guidedClarity(img.data' in control_commands
    assert 'edgeAware: true' in control_commands
    clipping = (ROOT / 'static/js/editor/layer-clipping.js').read_text(encoding='utf-8')
    assert "if (candidate.kind === 'adjustment') continue;" in clipping
    retouch = (ROOT / 'static/js/editor/retouch.js').read_text(encoding='utf-8')
    assert 'export function guidedClarity' in retouch
    assert 'varI / (varI + eps)' in retouch


def test_retouch_ops_and_agent_wiring_present():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    catalog = (ROOT / 'static/js/editor/nl-edit.js').read_text(encoding='utf-8')
    agent = (ROOT / 'static/js/editor/editor-agent.js').read_text(encoding='utf-8')
    assert "'photo.autoTone':" in control_commands
    assert "'retouch.skin':" in control_commands and "'retouch.blemish':" in control_commands and "'retouch.teeth':" in control_commands
    assert "from './retouch.js'" in control_commands
    assert 'photo.autoTone' in catalog and 'retouch.skin' in catalog and 'retouch.teeth' in catalog
    assert 'isGenericIntent' in agent and 'formatCropRect' in agent and 'dataUrlDelta' in agent



def test_photo_editor_apply_api_present():
    src = (ROOT / 'static/js/galleryEditor.js').read_text(encoding='utf-8')
    assert 'async function gePhotoEditorApply' in src
    assert 'window.gePhotoEditorApply = gePhotoEditorApply;' in src
    assert 'openInEditorAndApply: gePhotoEditorApply' in src
    assert "window.geEditorAgent.run(prompt, { onStep })" in src


def test_document_registry_ops_present():
    gallery = (ROOT / 'static/js/galleryEditor.js').read_text(encoding='utf-8')
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert 'const _openDocuments =' in gallery
    assert 'const _syncActiveDocument =' in control_commands
    assert "_parsePsd(bytes.buffer)" in control_commands
    assert "decodeLayeredPsd as _decodeLayeredPsd, parsePsd as _parsePsd } from './psd.js'" in control_commands
    assert 'documentId: null' in (ROOT / 'static/js/editor/state.js').read_text(encoding='utf-8')


def test_psd_payload_round_trip_and_extend_present():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    psd_export = (ROOT / 'static/js/editor/psd-export.js').read_text(encoding='utf-8')
    # _exportLayeredPsd split into a reusable payload builder.
    assert 'function _layeredPsdPayload(' in psd_export
    assert "'image/vnd.adobe.photoshop'" in psd_export
    # document.savePsd returns the payload (filename/size/dataUrl/layerNames).
    assert 'filename: payload.filename' in control_commands or 'filename, size: ' in control_commands or '{ filename, size, dataUrl, layerNames }' in control_commands
    assert 'layerNames' in control_commands
    # openPsd restores real PSD layers via decodeLayeredPsd -> _restoreDraft.
    assert '_decodeLayeredPsd(bytes.buffer)' in control_commands
    assert 'decodeLayeredPsd as _decodeLayeredPsd' in control_commands
    assert 'layerNames: records.map' in control_commands
    # document.extend resizes the canvas with an anchor.
    assert "'document.extend':" in control_commands
    assert '_resizeCanvasDocument(state, nw, nh, { anchorX: ax, anchorY: ay })' in control_commands


def test_draft_saving_can_be_disabled_for_test_harnesses():
    gallery = (ROOT / 'static/js/editor/draft-persistence.js').read_text(encoding='utf-8')
    assert 'function _draftSavingDisabled(' in gallery
    assert 'window.__geNoDraft' in gallery
    assert 'nodraft=1' in gallery
    assert gallery.count('if (_draftSavingDisabled()) return;') >= 2


def test_resize_canvas_op_resamples_image_content():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert "'document.resizeCanvas':" in control_commands
    assert 'resizeImageDocument as _resizeImageDocument' in control_commands
    assert '_resizeImageDocument(state, nw, nh, {})' in control_commands


def test_p3_filters_high_pass_and_lens_blur_present():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert "id === 'high-pass'" in control_commands
    assert "return { id: 'high-pass'" in control_commands
    assert "id === 'lens-blur'" in control_commands
    assert "return { id: 'lens-blur'" in control_commands
    assert "'high-pass': 'high-pass'" in control_commands
    assert "'lens-blur': 'lens-blur'" in control_commands


def test_screenshot_op_waits_for_async_composite():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert "while (!state.documentRenderReady && Date.now() < deadline)" in control_commands
    assert "'screenshot': { description: 'Return the current canvas as a PNG data URL (waits" in control_commands


def test_resize_canvas_preserves_aspect_ratio():
    # document.resizeCanvas must not stretch content: if the target aspect
    # differs it crops to that aspect (centred on the subject/selection) first,
    # then scales uniformly. allowDistort opts out.
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    assert "'document.resizeCanvas': { description: 'Resample the whole image to a new pixel size" in control_commands
    assert 'allowDistort' in control_commands
    assert 'const _contentFocusCenter =' in control_commands
    assert 'const _imageLayerBounds =' in control_commands
    assert 'const _layerDocBounds =' in control_commands
    # crop-to-aspect (via the pure aspect-fit helper) then uniform resample.
    assert "import { aspectFitCropRect as _aspectFitCropRect } from './aspect-fit.js'" in control_commands
    assert '_aspectFitCropRect({ width: state.imgWidth, height: state.imgHeight' in control_commands
    assert "_cropDocument(state, { x: rect.x, y: rect.y, width: rect.width, height: rect.height })" in control_commands


def test_text_layout_op_places_titles_in_image_bounds():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    catalog = (ROOT / 'static/js/editor/nl-edit.js').read_text(encoding='utf-8')
    agent = (ROOT / 'static/js/editor/editor-agent.js').read_text(encoding='utf-8')
    assert "'text.layout':" in control_commands
    assert 'text.layout' in catalog
    # agent title guard repositions the text layer relative to the image bounds
    assert 'titleIntent' in agent
    assert "control.invoke('text.layout'" in agent
    # local planner adds a layout step after text.add
    assert "op: 'text.layout'" in catalog


def test_text_layout_default_size_and_subject_avoidance():
    control_commands = (ROOT / 'static/js/editor/control-commands.js').read_text(encoding='utf-8')
    # size clamp raised and a larger default for the title
    assert 'Math.min(0.2, Math.max(0.08' in control_commands
    # when a subject/face selection exists the top-center title drops to bottom-center
    assert "anchor = 'bottom-center'" in control_commands
    assert '_maskAlphaBounds(md, mw, mh, 8)' in control_commands
    catalog = (ROOT / 'static/js/editor/nl-edit.js').read_text(encoding='utf-8')
    assert 'sizePct: 0.13' in catalog


def test_escape_guard_closes_floating_dialogs():
    gallery = (ROOT / 'static/js/galleryEditor.js').read_text(encoding='utf-8')
    # the editor Esc guard explicitly closes the floating export dialog,
    # adjustment popup and filter dialog before the modal guard can eat Escape
    assert "document.querySelector('.ge-export-overlay')" in gallery
    assert "document.querySelector('.ge-adj-popup')" in gallery
    assert "document.querySelector('.ge-filter-overlay')" in gallery
    assert ".ge-export-cancel" in gallery
    assert '[data-adj-action="cancel"]' in gallery


def test_topbar_menu_rows_keep_their_height():
    css = (ROOT / 'static/css/13-image-editor.css').read_text(encoding='utf-8')
    row = css[css.index('.ge-topbar .dropdown .dropdown-item-compact {'):]
    row = row[:row.index('}')]
    assert 'flex: 0 0 auto;' in row
    assert 'height: auto;' in row
    label = css[css.index('.ge-topbar .dropdown .ge-menu-label,'):]
    label = label[:label.index('}')]
    assert 'flex: 0 0 auto;' in label


def test_export_dialog_stacks_above_every_editor_window():
    css = (ROOT / 'static/css/13-image-editor.css').read_text(encoding='utf-8')
    rule = css[css.index('.ge-export-overlay {'):]
    rule = rule[:rule.index('}')]
    assert 'z-index: 1000000;' in rule
    index = (ROOT / 'static/index.html').read_text(encoding='utf-8')
    assert asset_ref("13-image-editor.css") in index
