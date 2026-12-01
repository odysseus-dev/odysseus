/**
 * Gallery Editor — canvas-based image editor with layers, brush, eraser, text, crop, inpaint mask.
 */

import uiModule from './ui.js?v=20260916largetoolscroll1';
import dragSortModule from './dragSort.js';
import spinnerModule from './spinner.js';
import { attachColorPicker } from './colorPicker.js?v=20260910eyedropper1';
import modalManager from './modalManager.js';
import { canvasCoords as _canvasCoords } from './editor/canvas-coords.js';
import { dilateMask as _dilateMask, applyInpaintFeather as _applyInpaintFeather } from './editor/mask-utils.js';
import { drawHistogram as _drawHistogram } from './editor/fx/histogram.js';
import {
  applyAdjustment as _applyAdjToCanvas,
} from './editor/fx/pixel-pass.js';
import {
  layerFilterString as _layerFilterString,
  fxFilterToSlider as _fxFilterToSlider,
} from './editor/fx/filter-string.js';
import {
  layerHasAdjustments as _layerHasAdjustments,
  layerNeedsPixelPass as _layerNeedsPixelPass,
  ADJ_ICONS as _ADJ_ICONS,
  HISTORY_ICON as _HISTORY_ICON,
  isMaskCanvasEmpty as _isMaskCanvasEmpty,
  isLayerEmpty as _isLayerEmpty,
  relTime as _relTime,
} from './editor/layer-helpers.js';
import {
  normalizeEffect as _normalizeEffect,
} from './editor/effects.js';
import {
  computeSnap as _computeSnapImpl,
  computeTransformSnap as _computeTransformSnapImpl,
  cursorForHandle as _cursorForHandle,
} from './editor/snap.js';
import { createFilterCommands } from './editor/filters/filter-commands.js';
import { createFilterPrompt } from './editor/filters/filter-prompt.js';
import {
  normalizeAdjustmentData as _normalizeAdjustmentData,
} from './editor/adjustment-layer.js';
import { buildToolbar as _buildToolbar, TOOLS as _TOOLS } from './editor/build/toolbar.js?v=20261010brushpresets';
import { renderOptionsBar as _renderOptionsBar } from './editor/build/options-bar.js?v=20261009autoselect';
import { buildZoomFooter as _buildZoomFooter } from './editor/build/topbar.js';
import {
  controlsHTML as _controlsHTML,
  layerPanelHTML as _layerPanelHTML,
} from './editor/build/controls.js?v=20260830editor2';
import {
  transformPopupHTML as _transformPopupHTML,
  attachSpinRepeat as _attachSpinRepeat,
} from './editor/build/transform-popup.js';
import {
  shortcutsPopupHTML as _shortcutsPopupHTML,
  historyPanelHTML as _historyPanelHTMLImpl,
} from './editor/build/popups.js';
import { createCanvasSizePrompt } from './editor/canvas-size-prompt.js';
import { createCookbookPrompts } from './editor/cookbook-prompts.js';
import { createExportCommands } from './editor/export-commands.js';
import { mountEditorLoading as _mountEditorLoading, unmountEditorLoading as _unmountEditorLoading } from './editor/loading-shell.js';
import { state } from './editor/state.js';
import { createDraftPersistence } from './editor/draft-persistence.js';
import { createPixelClipboard } from './editor/pixel-clipboard.js';
import {
  createDrawDispatch,
  invalidateCoordsCaches as _invalidateCoordsCaches,
  updateBrushCursor as _updateBrushCursor,
  resetBrushCursor as _resetBrushCursor,
} from './editor/draw-dispatch.js';
import { drawLassoOverlay as _drawLassoOverlay, buildLassoMask as _buildLassoMask } from './editor/lasso-overlay.js';
import {
  createWandSelection,
  invalidateWandCache as _invalidateWandCache,
  commitSelectionMask as _commitSelectionMask,
  wandHits as _wandHits,
} from './editor/wand-selection.js';
import { createSamSelection } from './editor/sam-selection.js';
import { createSelectionCommands } from './editor/selection-commands.js';
import { createSelectionToMask } from './editor/selection-to-mask.js';
import { createInpaintAutoMatch } from './editor/inpaint-auto-match.js';
import { createLayerThumb } from './editor/layer-thumb.js';
import { createToolClearIndicators } from './editor/tool-clear-indicators.js';
import { createRasterizePrompts } from './editor/rasterize-prompts.js';
import { createRetainedEffects } from './editor/retained-effects.js';
import { createZoom } from './editor/zoom.js';
import { installControlCommands } from './editor/control-commands.js';
import { buildEditorChrome } from './editor/editor-chrome.js';
import { wireDocumentTabs } from './editor/document-tabs.js';
import { startAgentSession } from './editor/agent-session.js';
import { createQuickMask } from './editor/quick-mask.js';
import { positionInpaintPanel as _positionInpaintPanel, wireInpaintPopoverWindow as _wireInpaintPopoverWindow } from './editor/inpaint-popover.js';
import { createDraftRestore } from './editor/draft-restore.js';
import {
  cloneDocumentValue as _cloneDocumentValue,
} from './editor/document-codec.js';

// Lightweight in-memory registry of documents open in this editor session
// (the editor mounts one document at a time; this lets the agent list,
//  duplicate, create and switch between them).
const _openDocuments = [];
import {
  snapshotByteSize as _snapshotByteSize,
  trimHistoryStack as _trimHistoryStack,
  shareSnapshotPixels as _shareSnapshotPixels,
} from './editor/history-budget.js';
import {
  normalizeTextData as _normalizeTextData,
} from './editor/text-layer.js';
import { createTextEditOverlay } from './editor/text-edit-overlay.js';
import { createShapeControls, syncShapeControls as _syncShapeControls } from './editor/shape-controls.js';
import {
  createTextControls,
  activeTextLayer as _activeTextLayer,
  syncTextControls as _syncTextControls,
} from './editor/text-controls.js';
import {
  normalizeShapeData as _normalizeShapeData,
} from './editor/shape-layer.js';
import {
  createPlacedData as _createPlacedData,
  renderPlacedLayer as _renderPlacedLayer,
} from './editor/placed-layer.js';
import { createMoveTool } from './editor/tools/move.js';
import { createLayerGeometryController } from './editor/layer-geometry.js';
import {
  isLayerTransparencyLocked as _isLayerTransparencyLocked,
  normalizeLayerLocks as _normalizeLayerLocks,
  normalizeLayerGroups as _normalizeLayerGroups,
} from './editor/layer-groups.js';
import { normalizeLayerClipping as _normalizeLayerClipping } from './editor/layer-clipping.js';
import { createCropTool } from './editor/tools/crop.js';
import { createCropCommands } from './editor/crop-commands.js';
import { createLassoTool } from './editor/tools/lasso.js';
import { createPenSelectionTool } from './editor/tools/pen-selection.js';
import { createLiquifyTool } from './editor/tools/liquify.js';
import { createPenPathTool } from './editor/tools/pen-path.js';
import { createPathDraft } from './editor/path-draft.js';
import { createPsdExport } from './editor/psd-export.js';
import { createMarqueeTool } from './editor/tools/marquee.js';
import { createWandTool } from './editor/tools/wand.js';
import { createQuickSelectTool } from './editor/tools/quick-select.js';
import { createObjectSelectTool } from './editor/tools/object-select.js';
import { createPatchTool } from './editor/tools/patch.js';
import { createPerspectiveCropTool } from './editor/tools/perspective-crop.js';
import { createPerspectiveCropCommands } from './editor/perspective-crop-commands.js';
import { createPatchCommands } from './editor/patch-commands.js';
import { drawMarqueeOverlay as _drawMarqueeOverlay } from './editor/marquee-overlay.js';
import { syncCloneSourceUi as _syncCloneSourceUi } from './editor/clone-source-ui.js';
import { createGradientFill } from './editor/gradient-fill.js';
import {
  ensureCursorLoupe as _ensureCursorLoupe,
  positionCursorLoupe as _positionCursorLoupe,
  setCursorLoupe as _setCursorLoupe,
  drawEyedropperLoupe as _drawEyedropperLoupe,
  isCursorLoupeVisible as _isCursorLoupeVisible,
} from './editor/cursor-loupe.js';
import { createSelectionCore } from './editor/selection-core.js';
import {
  selectionMaskForLayer as _selectionMaskForLayer,
} from './editor/selection-mask.js';
import { createCloneTool } from './editor/tools/clone.js';
import { createEyedropperTool, ALT_EYEDROPPER_TOOLS as _altEyedropperTools } from './editor/tools/eyedropper.js';
import { createBucketTool } from './editor/tools/bucket.js';
import { createGradientTool } from './editor/tools/gradient.js';
import { createTransformDragTool } from './editor/tools/transform-drag.js';
import { createStrokeTool } from './editor/tools/stroke.js';
import { createLayerPanelHost } from './editor/layer-panel-host.js';
import {
  createLayer,
  activeLayer,
  activeParentLayer as _activeParentLayer,
  getActiveMaskLayer as _getActiveMaskLayer,
  getStrokeTargetMask as _getStrokeTargetMask,
  ensureActiveMaskLayer as _ensureActiveMaskLayer,
  buildMergedMaskCanvas as _buildMergedMaskCanvas,
  hasRetainedEffects as _hasRetainedEffects,
} from './editor/layer-model.js';
import { showCanvasLoading as _showCanvasLoading, hideCanvasLoading as _hideCanvasLoading } from './editor/canvas-loading.js';
import {
  runQuickControlOp as _runQuickControlOp,
  detectAdjustmentType as _detectAdjustmentType,
  layerReorderDirection as _layerReorderDirection,
} from './editor/quick-edit/control-ops.js';
import {
  syncOverlay as _syncTransformOverlayImpl,
  drawHandles as _drawTransformHandlesImpl,
  getHandleAt as _getTransformHandleImpl,
  containsFramePoint as _containsTransformFramePoint,
} from './editor/tools/transform-handles.js';
import { createCanvasTransforms } from './editor/canvas-transforms.js';
import { createCompositor } from './editor/composite.js';
import {
  namedRgb as _namedRgb,
  findColorPoint as _findColorPoint,
  contentBounds as _contentBounds,
  buildSeamMask as _buildSeamMask,
  buildLayerBodyMask as _buildLayerBodyMask,
} from './editor/canvas-analysis.js';
import { createQuickEdit } from './editor/quick-edit/quick-edit.js';
import { createStrokePipeline } from './editor/stroke-pipeline.js';
import { createAdjustmentLayers } from './editor/adjustment-layers.js';
import { createHistoryPanel } from './editor/history-panel.js';
import { createTransformSession } from './editor/tools/transform-session.js';
import { wireCanvasEvents } from './editor/canvas-events.js';
import { buildRightPanel } from './editor/build/right-panel.js';
import * as panelVisibility from './editor/panel-visibility.js';
import { createColorPanels } from './editor/panels/panels.js';
import { createStudioPanels } from './editor/panels/studio-panels.js';
import { createActionsPanel } from './editor/actions-panel.js';
import { wireSliderUx } from './editor/slider-ux.js';
import { createShortcutsPopover } from './editor/shortcuts-popover.js';
import { wireKeyboardShortcuts } from './editor/keyboard-shortcuts.js';
import { installControlKit as _installControlKit, initControlKit as _initControlKit } from './editor/control-kit.js';
import { wireClipboardAndDrop } from './editor/clipboard-and-drop.js';
import { wireAIModelSelectors } from './editor/ai-models.js';
import { createAiSettings } from './editor/ai-settings.js';
import { wireInpaintButtons } from './editor/ai-inpaint.js?v=20260708match1';
import { wireAIToolsMisc } from './editor/ai-tools-misc.js';
import { wireRembgAndSharpen } from './editor/ai-rembg.js';
import { wireStrokeToolSliders } from './editor/stroke-tool-sliders.js';
import { wireImport } from './editor/wire-import.js';
import { wireMergeButtons } from './editor/wire-merge-buttons.js';
import { wireSelectionControls } from './editor/wire-selection-controls.js';
import { wireInpaintControls } from './editor/wire-inpaint-controls.js?v=20260708match1';
import { wireTopbar, closeOtherTopbarMenus as _closeOtherTopbarMenus } from './editor/wire-topbar.js';
import { wireTopbarOverflow } from './editor/wire-topbar-overflow.js';
import { wireTopbarMenus } from './editor/wire-topbar-menus.js';
import { wireExtraMenus } from './editor/wire-extra-menus.js';
import { combineLayers as _combineLayers } from './editor/shape-boolean.js';
import { attachScrollAffordance } from './editor/scroll-affordance.js';
import { applyColorMode as _applyColorMode } from './editor/color-mode.js';
import { createCommandPalette } from './editor/build/command-palette.js';
import { applyWorkspace as _applyWorkspace } from './editor/workspaces.js';
import { createPrecisionGuides } from './editor/precision-guides.js';
import { wireViewMenu } from './editor/wire-view-menu.js';

const API_BASE = window.location.origin;

// Plain-language image-generation failures — shared by the Quick Edit card and
// the low-level AI ops so a generation failure is NEVER silent, never spins
// forever, and never buries the reason in a generic message:
//   offline   - the image server could not be reached (or timed out)
//   disabled  - the image server is up but generation is switched off (HTTP 503)
//   otherwise - the server's own short reason, shown as-is
const _GEN_OFFLINE_MSG = 'Image server is offline right now, so I cannot generate. Try again later.';
const _GEN_DISABLED_MSG = 'Image generation is switched off on the server at the moment.';
const _isGenOfflineMsg = (m) => m === _GEN_OFFLINE_MSG || m === _GEN_DISABLED_MSG || /^Could not generate/.test(String(m || ''));
const _generationErrorMessage = ({ status = 0, detail = '', network = false, timedOut = false } = {}) => {
  const reason = String(detail || '').trim();
  const low = reason.toLowerCase();
  const unreachable = /unreachable|offline|timed out|timeout|connection|connect |refused|no route|network|failed to fetch/.test(low);
  if (network || timedOut || unreachable || status === 0) return _GEN_OFFLINE_MSG;
  if (status === 503) return _GEN_DISABLED_MSG;
  return reason ? `Could not generate: ${reason}` : 'Could not generate an image right now.';
};

// ── State ──
// Transform-overlay canvas — sits over the main canvas with extra margin
// so resize / rotation handles render OUTSIDE the image edges. Pointer
// events disabled; the main canvas still handles all input.
const _TRANSFORM_OVERLAY_MARGIN = 60; // screen-space px of slack on each side
// Thin wrappers around the transform-handles impls — the refactor
// imported them under *Impl aliases but several call sites still use
// the bare names. Without these, _startTransform threw a ReferenceError
// before opening the popup, so Transform showed no handles / no popup.
function _drawTransformHandles() { _drawTransformHandlesImpl(_TRANSFORM_OVERLAY_MARGIN); }
function _getTransformHandle(x, y, options) { return _getTransformHandleImpl(x, y, options); }
function _syncTransformOverlay() { _syncTransformOverlayImpl(_TRANSFORM_OVERLAY_MARGIN); }
function _computeTransformSnap(frame, center) {
  const selectedIds = new Set(state.selectedLayerIds || []);
  return _computeTransformSnapImpl(frame, center, {
    zoom: state.zoom,
    canvasW: state.imgWidth,
    canvasH: state.imgHeight,
    otherLayers: state.layers.filter(layer => !selectedIds.has(layer.id)).map(layer => ({
      visible: layer.visible,
      id: layer.id,
      canvas: layer.canvas,
      offset: state.layerOffsets.get(layer.id) || { x: 0, y: 0 },
    })),
    verticalGuides: state.guides?.vertical || [],
    horizontalGuides: state.guides?.horizontal || [],
    snapToGrid: !!state.snapToGrid,
    gridSize: state.gridSize || 16,
  });
}
// Inpaint uses a much bigger default brush — when the user enters
// the inpaint tool for the first time in this editor session we bump
// the slider to this value (without touching other tools).
const _INPAINT_DEFAULT_BRUSH = 100;
let _precisionGuides = null;
let _aiSettings = null;
let _renderSavedSelectionsMenu = null;
// One AbortController per openEditor() session. Every window/document
// listener, observer and body-level overlay installed for that session is
// tied to its signal, and closeEditor() aborts it. Without this they stayed
// registered across reopens and kept running against detached DOM.
let _editorSession = null;

function _editorSessionSignal() {
  return _editorSession?.signal;
}

function _onEditorSessionEnd(fn) {
  _editorSession?.signal.addEventListener('abort', fn, { once: true });
}

function _galleryEditMounted() {
  return !!document.querySelector('#gallery-editor-container .gallery-editor');
}

if (!window.__galleryEditEscHardGuardInstalled) {
  window.__galleryEditEscHardGuardInstalled = true;
  window.addEventListener('keydown', (e) => {
    const filterPrompt = _getActiveFilterPrompt();
    if (filterPrompt) {
      filterPrompt.handleKey(e);
      return;
    }
    if (_isRasterizePromptPending() && (e.key === 'Escape' || e.key === 'Enter')) {
      e.preventDefault();
      e.stopImmediatePropagation();
      const target = e.key === 'Escape' ? 'styled-confirm-cancel'
        : (e.target?.id === 'styled-confirm-cancel' ? 'styled-confirm-cancel' : 'styled-confirm-ok');
      document.getElementById(target)?.click();
      return;
    }
    if (e.target?.closest?.('#styled-confirm-overlay')) return;
    if (e.key === 'Escape') {
      const aiSettings = document.querySelector('.ge-ai-settings:not([hidden])');
      if (aiSettings) {
        e.preventDefault(); e.stopImmediatePropagation();
        aiSettings.querySelector('[data-ai-settings-close]')?.click();
        return;
      }
      // Floating dialogs/popups that live outside the editor modal must close on
      // Escape reliably (their document-capture handlers can miss when focus is
      // outside them). Close the top-most one and stop here.
      const exportOverlay = document.querySelector('.ge-export-overlay');
      if (exportOverlay) {
        e.preventDefault(); e.stopImmediatePropagation();
        (exportOverlay.querySelector('.ge-export-cancel') || exportOverlay.querySelector('.ge-export-close'))?.click();
        return;
      }
      const adjPopup = document.querySelector('.ge-adj-popup');
      if (adjPopup) {
        e.preventDefault(); e.stopImmediatePropagation();
        adjPopup.querySelector('[data-adj-action="cancel"]')?.click();
        return;
      }
      const filterOverlay = document.querySelector('.ge-filter-overlay');
      if (filterOverlay) {
        e.preventDefault(); e.stopImmediatePropagation();
        filterOverlay.querySelector('[data-action="cancel"]')?.click();
        return;
      }
    }
    if (state.editorOpen && state.tool === 'pen' && !e.target?.closest?.('input, textarea, select, [contenteditable="true"]') && _penTool.key(e)) return;
    if (state.editorOpen && state.tool === 'path' && e.key === 'Enter' && !e.target?.closest?.('input, textarea, select, [contenteditable="true"]')) {
      e.preventDefault();
      if (_pathTool.hasDraft()) _pathTool.finish();
      return;
    }
    const isSamCancel = _isSamQueryRunning()
      && (e.key === 'Escape' || ((e.ctrlKey || e.metaKey) && String(e.key || '').toLowerCase() === 'c'));
    if (isSamCancel) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _cancelSamQuery();
      return;
    }
    if (e.key !== 'Escape') return;
    // Quick Edit owns Escape while expanded. Dispatch a local close event
    // before the gallery-level guard can consume it for the whole editor.
    const quickEdit = e.target?.closest?.('#ge-ai-command');
    if (quickEdit && !quickEdit.classList.contains('ge-ai-command-collapsed')) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      quickEdit.dispatchEvent(new CustomEvent('ge-ai-command-close'));
      return;
    }
    const renameInput = e.target?.closest?.('.ge-layer-name-input');
    if (renameInput) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      renameInput.dataset.cancelRename = 'true';
      renameInput.blur();
      return;
    }
    // Resolve the New Project prompt before any outer modal handler can hide
    // it without completing the pending openEditor() promise.
    const sizePrompt = e.target?.closest?.('#ge-canvas-size-overlay');
    if (sizePrompt) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      sizePrompt._cancelCanvasSize?.();
      return;
    }
    // Window capture runs before Gallery's document-level Escape guard. Handle
    // the transform here so no surrounding modal can swallow the cancellation.
    if (state.transformActive) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _cancelTransform();
      return;
    }
    if (state.cropRect || state.cropping || state.cropMoving) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _cancelCrop('escape');
      return;
    }
    if (state.marqueeActive || state.selectionMoving) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _marqueeTool.cancel('escape');
      return;
    }
    if (state.lassoActive || state.lassoPoints.length) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _lassoTool.cancel();
      return;
    }
    if (state.gradientActive) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _gradientTool.cancel();
      return;
    }
    if (state.drawing) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _strokeTool.cancel();
      return;
    }
    if (state.tool === 'path' && _pathTool.hasDraft()) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _pathTool.cancel();
      return;
    }
    if (_hasShapeDraft()) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _cancelShapeDraft();
      return;
    }
    if (window.__galleryEditLive || _galleryEditMounted()) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
    }
  }, true);
}

// Document-level click-away handlers for topbar dropdowns. Each
// openEditor invocation adds 6 of these (save / edge / image / filter /
// resize / more), and without removal they accumulated across reopens.
// Tracked here and removed wholesale in closeEditor.
function _registerDocClickAway(handler) {
  document.addEventListener('click', handler);
  state.editorDocClickHandlers.push(handler);
}

// Drawing state

// Move tool state
// Crop state
// Persistent mode toggle for wand clicks. 'replace' = a new click
// replaces the selection (default); 'add' = always union; 'subtract' =
// always remove from the existing selection. Shift / Alt held during a
// click still override this transiently.
// Last seed click so the tolerance slider can re-run the wand live.
// Stored in canvas coords (same units `_runMagicWand` accepts).
// Lasso state

// Transform state
// Snapshot of the layer's pixels at the moment the transform started.
// Lets the popup live-preview by re-applying from the original on every
// input change instead of stacking destructive edits.
// Current popup-driven values (re-applied on every change).

// Inpaint mask (separate canvas, same dimensions as image)
// Cached canvas reused each composite() to merge every visible mask
// sub-layer into a single tinted overlay (avoids re-allocating on each
// frame). Recreated lazily if dimensions change.
// Softer default than the original full-saturation red — the user
// found the previous tint distracting. Tweakable via the color picker
// under the Paint/Erase row.
// Persistent paint/erase toggle for the Inpaint brush. False = paint
// (default), true = erase. Ctrl+Alt held during a stroke flips this
// transiently for the duration of that one stroke.
// Resolved per-stroke at pointerdown: state.inpaintEraseMode XOR (Ctrl+Alt).
// Most-recent inpaint result layer id — the post-generation Feather
// slider edits this layer's alpha edge live.

// _dilateMask + _applyInpaintFeather live in editor/mask-utils.js
// — see import at top of file.

// Eraser settings
// Edge softness, 0..100. 0 = hard pixel edge; higher values blur the
// stroke's alpha so the eraser fades out at the brush perimeter.
// Brush settings (same shape as eraser).
// Clone Stamp brush modifiers — independent from the Brush tool's
// settings so users can dial in cloning without losing their brush
// preset (and vice-versa).
// `state.cloneSourceX/Y` is the sample anchor set by Alt-click. While
// painting, the source point moves in lockstep with the brush so the
// sampled offset stays constant (Photoshop "aligned" mode).
// First brush coord of the current stroke — used to compute the
// running offset (`sample = source + (current - strokeStart)`).
// Snapshot of the source layer's pixels at stroke-start so we can keep
// sampling clean pixels even after the brush has painted over them
// (avoids feedback / smearing).
// Double-tap detection for the Clone tool on touch devices — sets the
// sample anchor without a keyboard Alt modifier.

// Undo/Redo snapshots are raw RGBA data, so entry count alone is not a safe
// bound for large layered documents. history-budget.js applies both limits.

// Selection indicators live in editor/tool-clear-indicators.js. Created before
// the compositor, whose dependency bag takes the sync.
const _toolClearIndicators = createToolClearIndicators({
  // Assigned by _buildEditor; resolved at call time.
  _renderSavedSelectionsMenu: () => _renderSavedSelectionsMenu?.(),
});
const _syncToolClearIndicators = _toolClearIndicators.syncToolClearIndicators;

// Composite and render dispatch lives in editor/composite.js. Created first:
// most of the dependency bags below take composite.
const _compositor = createCompositor({
  _getActiveMaskLayer,
  _activeParentLayer,
  _drawTransformHandles,
  _drawMarqueeOverlay,
  // Assigned further down, or by _buildEditor; resolved at call time.
  _refreshSelectionOverlay: () => _refreshSelectionOverlay(),
  _syncToolClearIndicators,
  _hasRetainedEffects,
  _layerPanelRenderer: { refreshPreviews: () => _layerPanelRenderer.refreshPreviews() },
  _penTool: { draw: () => _penTool.draw() },
  _getPrecisionGuides: () => _precisionGuides,
  uiModule,
});
const _renderLayerOutput = _compositor.renderLayerOutput;
const _drawDocumentLayers = _compositor.drawDocumentLayers;
const flatten = _compositor.flatten;
const composite = _compositor.composite;
const _toggleCompare = _compositor.toggleCompare;
const _syncCropFrame = _compositor.syncCropFrame;
const _resetCompositeState = _compositor.resetCompositeState;

// The layer hover thumbnail lives in editor/layer-thumb.js.
const _layerThumb = createLayerThumb({ _renderLayerOutput });
const _showLayerThumb = _layerThumb.showLayerThumb;
const _hideLayerThumb = _layerThumb.hideLayerThumb;

// Layer panel glue lives in editor/layer-panel-host.js. Created here because
// most of the dependency bags below take _renderLayerPanel.
const _layerPanelHost = createLayerPanelHost({
  _saveState,
  composite,
  _showLayerThumb,
  _hideLayerThumb,
  createLayer,
  _renderLayerOutput,
  _getActiveMaskLayer,
  _syncTextControls,
  _syncShapeControls,
  // Consts created further down; resolved at call time.
  _loadLayerAlphaAsSelection: (...args) => _loadLayerAlphaAsSelection(...args),
  _loadMaskAsSelection: (...args) => _loadMaskAsSelection(...args),
  _wandToMask: () => _wandToMask(),
  _schedulePersist: (...args) => _schedulePersist(...args),
  _addRetainedEffect: (...args) => _addRetainedEffect(...args),
  _selectionMaskAsDocument: (...args) => _selectionMaskAsDocument(...args),
  _openFxPopup: (...args) => _openFxPopup(...args),
  _editAdjLayer: (...args) => _editAdjLayer(...args),
  _editRetainedEffect: (...args) => _editRetainedEffect(...args),
  _addEffectMask: (...args) => _addEffectMask(...args),
  _rasterizeEffects: (...args) => _rasterizeEffects(...args),
  _lassoToMask: (...args) => _lassoToMask(...args),
  _syncFxPanelToActiveLayerIfPresent: (...args) => _syncFxPanelToActiveLayerIfPresent(...args),
  _layerGeometry: { sync: () => _layerGeometry.sync() },
  dragSortModule,
  uiModule,
});
const _layerPanelRenderer = _layerPanelHost.layerPanelRenderer;
const _renderLayerPanel = _layerPanelHost.renderLayerPanel;
const _revealLayerPanel = _layerPanelHost.revealLayerPanel;
const _setSidePanelRefresh = _layerPanelHost.setSidePanelRefresh;

// Filter prompt and live-filter runner live in editor/filters/filter-prompt.js.
// Created before the selection core, whose dependency bag takes the prompt.
const _filterPrompt = createFilterPrompt({
  _activeParentLayer,
  _getActiveMaskLayer,
  // Consts created further down (pixel clipboard); resolved at call time.
  _preparePixelTarget: (...args) => _preparePixelTarget(...args),
  _readPixelTarget: () => _readPixelTarget(),
  composite,
  _saveState,
  _renderLayerPanel,
  uiModule,
});
const _getActiveFilterPrompt = _filterPrompt.getActiveFilterPrompt;
const _filterSliderPrompt = _filterPrompt.filterSliderPrompt;
const _applyLiveBlur = _filterPrompt.applyLiveBlur;
const _applyGaussianBlur = _filterPrompt.applyGaussianBlur;
const _applyDehaze = _filterPrompt.applyDehaze;

// Selection core (document mask, select all, saved selections, refine, the
// marching ants overlay) lives in editor/selection-core.js. Created before
// Quick Edit, whose dependency bag takes five of these.
const _selectionCore = createSelectionCore({
  _buildLassoMask,
  composite,
  _syncToolClearIndicators,
  _saveState,
  _invalidateWandCache,
  _filterSliderPrompt,
  // Assigned further down; resolved at call time.
  _schedulePersist: () => _schedulePersist(),
  _renderSavedSelectionsMenu: () => _renderSavedSelectionsMenu?.(),
});
const _selectionMaskAsDocument = _selectionCore.selectionMaskAsDocument;
const _selectionBounds = _selectionCore.selectionBounds;
const _activateSelectionCanvas = _selectionCore.activateSelectionCanvas;
const _deselectSelection = _selectionCore.deselectSelection;
const _reselectSelection = _selectionCore.reselectSelection;
const _selectAllSelection = _selectionCore.selectAllSelection;
const _saveNamedSelection = _selectionCore.saveNamedSelection;
const _loadNamedSelection = _selectionCore.loadNamedSelection;
const _deleteNamedSelection = _selectionCore.deleteNamedSelection;
const _refineSelection = _selectionCore.refineSelection;
const _syncSelectionOverlay = _selectionCore.syncSelectionOverlay;
const _stopSelectionAnimation = _selectionCore.stopSelectionAnimation;
const _refreshSelectionOverlay = _selectionCore.refreshSelectionOverlay;
const _resetSelectionBoundaryCache = _selectionCore.resetSelectionBoundaryCache;

// Cookbook hand-offs (rembg install, img2img serve) live in
// editor/cookbook-prompts.js. Created before Quick Edit, whose dependency bag
// takes two of them.
const {
  openCookbookForDependency: _openCookbookForDependency,
  checkRembgInstalled: _checkRembgInstalled,
  openCookbookForImg2img: _openCookbookForImg2img,
} = createCookbookPrompts({ uiModule });

// Zoom lives in editor/zoom.js. Created before Quick Edit, whose dependency
// bag takes _fitZoom.
const _zoom = createZoom({
  _invalidateCoordsCaches,
  _syncSelectionOverlay,
  _drawTransformHandles,
  _getPrecisionGuides: () => _precisionGuides,
});
const _fitZoom = _zoom.fitZoom;
const _applyZoom = _zoom.applyZoom;
const _zoomToolClick = _zoom.zoomToolClick;
const _syncZoomControls = _zoom.syncZoomControls;

// ────────── Quick Edit (AI command box) ──────────
// Lives in editor/quick-edit/quick-edit.js. The names below are the ones
// this file and its dependency bags already call.
const {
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
} = createQuickEdit({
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
  // A const created further down; resolved at call time.
  _rerenderTextLayer: (...args) => _rerenderTextLayer(...args),
  _selectionBounds,
  _contentBounds,
  // A const assigned further down (transform session); resolved at call time.
  _startSelectionTransform: (...args) => _startSelectionTransform(...args),
  _isGenOfflineMsg,
  uiModule,
});


// Adjustment layers and their popups live in editor/adjustment-layers.js.
const _adjustmentLayers = createAdjustmentLayers({
  composite,
  _saveState,
  _renderLayerPanel,
  _renderLayerOutput,
  // A const created further down; resolved at call time.
  _schedulePersist: () => _schedulePersist(),
});
const _closeFxMenu = _adjustmentLayers.closeFxMenu;
const _openFxPopup = _adjustmentLayers.openFxPopup;
const _openAdjPopup = _adjustmentLayers.openAdjPopup;
const _editAdjLayer = _adjustmentLayers.editAdjLayer;
const _closeAdjPopup = _adjustmentLayers.closeAdjPopup;
const _syncFxPanelToActiveLayerIfPresent = _adjustmentLayers.syncFxPanelToActiveLayerIfPresent;
const _addAdjustmentLayer = _adjustmentLayers.addAdjustmentLayer;

// Document-wide rotate / flip — implementations in
// editor/canvas-transforms.js. Wrappers preserve the legacy names that
// the topbar Image menu and shortcuts already wire to.
const _canvasTransforms = createCanvasTransforms({
  saveState: _saveState,
  composite,
  fitZoom: () => _fitZoom(),
  showCanvasLoading: (label) => _showCanvasLoading(label),
  hideCanvasLoading: () => _hideCanvasLoading(),
  renderLayerPanel: () => _renderLayerPanel(),
});
function _rotateAllLayers(deg) { return _canvasTransforms.rotateAll(deg); }
function _rotateAllLayersArbitrary(deg) { return _canvasTransforms.rotateAllArbitrary(deg); }
function _flipAllLayers(axis)  { return _canvasTransforms.flipAll(axis); }
function _rotateActiveLayer(deg) { return _canvasTransforms.rotateLayer(deg); }
function _flipActiveLayer(axis)  { return _canvasTransforms.flipLayer(axis); }

// ── History ──

function _snapshotState(options = {}) {
  // Selection-only changes (pen/marquee/wand) do not touch layer pixels, so
  // reuse the previous snapshot's ImageData instead of re-reading every layer
  // — getImageData is the dominant cost of a pen close on a large canvas.
  const reuse = options.selectionOnly ? state.undoStack.at(-1) : null;
  const prevLayers = new Map((reuse?.layers || []).map(layer => [layer.id, layer]));
  let wand = null;
  if (state.wandMask) {
    try {
      const wctx = state.wandMask.getContext('2d');
      wand = {
        layerId: state.wandLayerId,
        space: state.wandMaskSpace || 'layer',
        source: state.selectionSource || null,
        w: state.wandMask.width,
        h: state.wandMask.height,
        imageData: wctx.getImageData(0, 0, state.wandMask.width, state.wandMask.height),
        seed: state.wandLastSeed ? { ...state.wandLastSeed } : null,
      };
    } catch {}
  }
  const snapshot = {
    imgWidth: state.imgWidth,
    imgHeight: state.imgHeight,
    activeLayerId: state.activeLayerId,
    selectedLayerIds: [...(state.selectedLayerIds || [])],
    selectionAnchorId: state.selectionAnchorId || null,
    layerGroups: (state.layerGroups || []).map(group => ({
      id: group.id,
      name: group.name,
      layerIds: [...(group.layerIds || [])],
      parentId: group.parentId || null,
      visible: group.visible !== false,
      opacity: group.opacity,
      blendMode: group.blendMode,
      locked: !!group.locked,
      collapsed: !!group.collapsed,
      activeMaskId: group.activeMaskId || null,
      effects: (group.effects || []).map(effect => _cloneDocumentValue(_normalizeEffect(effect), null)),
      masks: (group.masks || []).map(mask => {
        let imageData = null;
        try { imageData = mask.ctx.getImageData(0, 0, mask.canvas.width, mask.canvas.height); } catch {}
        return {
          id: mask.id,
          name: mask.name,
          visible: mask.visible !== false,
          mode: 'group',
          space: 'document',
          canvasW: mask.canvas.width,
          canvasH: mask.canvas.height,
          imageData,
        };
      }),
    })),
    activeGroupId: state.activeGroupId || null,
    nextLayerId: state.nextLayerId,
    wand,
    savedSelections: (state.savedSelections || []).map(selection => {
      let imageData = null;
      try { imageData = selection.canvas.getContext('2d').getImageData(0, 0, selection.canvas.width, selection.canvas.height); } catch {}
      return { id: selection.id, name: selection.name, w: selection.canvas.width, h: selection.canvas.height, imageData };
    }),
    lastSelection: (() => {
      const canvas = state.lastSelection?.canvas;
      if (!canvas) return null;
      let imageData = null;
      try { imageData = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height); } catch {}
      return { w: canvas.width, h: canvas.height, imageData };
    })(),
    nextSavedSelectionId: state.nextSavedSelectionId,
    lassoPoints: (state.lassoPoints || []).map(point => ({ ...point })),
    lassoActive: !!state.lassoActive,
    guides: {
      vertical: [...(state.guides?.vertical || [])],
      horizontal: [...(state.guides?.horizontal || [])],
    },
    layers: state.layers.map(l => {
      // getImageData throws on a 0-sized canvas — guard so a single
      // broken layer/mask can't take down the whole snapshot (which
      // would silently break undo/redo for brush strokes etc.).
      const prevLayer = prevLayers.get(l.id);
      let imageData = null;
      if (prevLayer && prevLayer.canvasW === l.canvas.width && prevLayer.canvasH === l.canvas.height && prevLayer.imageData) {
        imageData = prevLayer.imageData;
      } else {
        try {
          if (l.canvas.width > 0 && l.canvas.height > 0) {
            imageData = l.ctx.getImageData(0, 0, l.canvas.width, l.canvas.height);
          }
        } catch (_) { /* keep imageData=null, restore will skip */ }
      }
      let placed = null;
      if (l.kind === 'placed' && l.placed?.sourceCanvas) {
        let sourceImageData = null;
        const prevPlaced = prevLayer?.placed;
        if (prevPlaced && prevPlaced.sourceW === l.placed.sourceCanvas.width
            && prevPlaced.sourceH === l.placed.sourceCanvas.height && prevPlaced.sourceImageData) {
          sourceImageData = prevPlaced.sourceImageData;
        } else {
          try {
            sourceImageData = l.placed.sourceCanvas.getContext('2d').getImageData(
              0, 0, l.placed.sourceCanvas.width, l.placed.sourceCanvas.height,
            );
          } catch {}
        }
        placed = {
          sourceW: l.placed.sourceCanvas.width,
          sourceH: l.placed.sourceCanvas.height,
          sourceImageData,
          sourceName: l.placed.sourceName || 'Placed image',
          matrix: Array.isArray(l.placed.matrix) ? [...l.placed.matrix] : [1, 0, 0, 1, 0, 0],
        };
      }
      return {
        id: l.id, name: l.name, visible: l.visible, opacity: l.opacity, locked: l.locked,
        locks: _normalizeLayerLocks(l.locks),
        clipped: !!l.clipped,
        blendMode: l.blendMode || 'source-over',
        kind: l.kind || 'raster',
        text: _cloneDocumentValue(l.text, null),
        shape: _cloneDocumentValue(l.shape, null),
        adjustment: _cloneDocumentValue(l.adjustment, null),
        effects: (l.effects || []).map(effect => {
          const normalized = _normalizeEffect(effect);
          const mask = effect?.mask;
          if (!mask?.canvas) return normalized;
          let imageData = null;
          try { imageData = mask.ctx.getImageData(0, 0, mask.canvas.width, mask.canvas.height); } catch {}
          return {
            ...normalized,
            mask: {
              id: mask.id,
              name: mask.name || 'Effect Mask',
              visible: mask.visible !== false,
              canvasW: mask.canvas.width,
              canvasH: mask.canvas.height,
              imageData,
            },
          };
        }),
        placed,
        canvasW: l.canvas.width,
        canvasH: l.canvas.height,
        imageData,
        offset: { ...(state.layerOffsets.get(l.id) || { x: 0, y: 0 }) },
        adjustments: (() => {
          try { return JSON.parse(JSON.stringify(l.adjustments || {})); }
          catch (e) { console.error('[gallery] adjustments not serializable, dropping from snapshot:', e); return {}; }
        })(),
        // Deep-clone defensively — a non-serializable / circular value here
        // would throw out of the whole snapshot (and historically aborted
        // every mutating op). Fall back to [] rather than blow up.
        adjLayers: (() => {
          try { return l.adjLayers ? JSON.parse(JSON.stringify(l.adjLayers)) : []; }
          catch (e) { console.error('[gallery] adjLayers not serializable, dropping from snapshot:', e); return []; }
        })(),
        masks: (l.masks || []).map(m => {
          let mImageData = null;
          const prevMask = prevLayer?.masks?.find(mask => mask.id === m.id);
          if (prevMask && prevMask.canvasW === m.canvas.width && prevMask.canvasH === m.canvas.height && prevMask.imageData) {
            mImageData = prevMask.imageData;
          } else {
            try {
              if (m.canvas.width > 0 && m.canvas.height > 0) {
                mImageData = m.ctx.getImageData(0, 0, m.canvas.width, m.canvas.height);
              }
            } catch (_) {}
          }
          return {
            id: m.id,
            name: m.name,
            visible: m.visible !== false,
            mode: m.mode || 'selection',
            space: m.space || (m.mode === 'layer' ? 'layer' : 'document'),
            linked: m.mode === 'layer' ? m.linked !== false : true,
            offset: { x: Number(m.offset?.x) || 0, y: Number(m.offset?.y) || 0 },
            canvasW: m.canvas.width,
            canvasH: m.canvas.height,
            imageData: mImageData,
          };
        }),
        activeMaskId: l.activeMaskId || null,
        isBase: !!l.isBase,
      };
    }),
  };
  snapshot._bytes = _snapshotByteSize(snapshot);
  return snapshot;
}

function _saveState(label, options = {}) {
  // saveState() runs FIRST in every mutating op (import, paste, copy,
  // merge, mask, delete, brush, …). If anything here throws, the whole
  // operation aborts before its real work runs — which silently breaks
  // import ("no layer created") and every layer button. So each step is
  // isolated: a history-snapshot failure must degrade (lose one undo
  // step) rather than kill the user's action.
  try {
    const snap = _shareSnapshotPixels(_snapshotState(options), state.undoStack.at(-1));
    snap._label = label || 'Edit';
    snap._ts = Date.now();
    state.undoStack.push(snap);
    _trimHistoryStack(state.undoStack);
    state.redoStack = [];
  } catch (e) {
    console.error('[gallery] saveState snapshot failed (continuing without this undo step):', e);
  }
  try { _invalidateWandCache(); } catch (e) { console.error('[gallery] invalidateWandCache:', e); }
  try {
    state.documentRevision = (state.documentRevision || 0) + 1;
    state.persistDirty = true;
    _setDraftStatus('Unsaved', 'dirty');
    if (!_draftSavingDisabled()) {
      _schedulePersist();
    }
  } catch (e) { console.error('[gallery] schedulePersist:', e); }
  try { _refreshHistoryPanelIfOpen(); } catch (e) { console.error('[gallery] refreshHistoryPanel:', e); }
}

// ────────── Persistent edit drafts (server-backed) ──────────
// Autosave, the draft status chip, the /api/editor-drafts reads and the
// refresh-recovery anchor live in editor/draft-persistence.js. The aliases
// keep the names this file and its dependency bags already call.
const _draftPersistence = createDraftPersistence({ flatten, uiModule });
const _schedulePersist = _draftPersistence.schedulePersist;
const _persistDraft = _draftPersistence.persistDraft;
const _setDraftStatus = _draftPersistence.setDraftStatus;
const _draftSavingDisabled = _draftPersistence.draftSavingDisabled;
const _loadDraftById = _draftPersistence.loadDraftById;
const _findDraftForImage = _draftPersistence.findDraftForImage;
const _clearDraftServer = _draftPersistence.clearDraftServer;
const _writeActiveEditorSession = _draftPersistence.writeActiveEditorSession;
const _clearActiveEditorSession = _draftPersistence.clearActiveEditorSession;
try { window.__geSetDraftStatus = _setDraftStatus; } catch (_) {}

// Draft and project restore (the read side of the project format) lives in
// editor/draft-restore.js. The aliases keep the names this file and its
// dependency bags already call. _precisionGuides and
// _renderSavedSelectionsMenu are assigned later by _buildEditor, so they go
// in as callbacks that read the current value.
const _draftRestore = createDraftRestore({
  createLayer,
  _getActiveMaskLayer,
  _syncPrecisionGuides: () => _precisionGuides?.syncVisibility(),
  _renderSavedSelectionsMenu: () => _renderSavedSelectionsMenu?.(),
  uiModule,
});
const _restoreDraft = _draftRestore.restoreDraft;
const _showDocumentRestoreReport = _draftRestore.showDocumentRestoreReport;

function _restoreState(snap) {
  // Restore canvas dimensions first so layer imageData fits cleanly. This
  // is what makes Ctrl+Z work for crops (which change the main canvas
  // size) in addition to paint strokes.
  const dimsChanged = snap.imgWidth && snap.imgHeight &&
    (snap.imgWidth !== state.imgWidth || snap.imgHeight !== state.imgHeight);
  if (snap.imgWidth && snap.imgHeight) {
    state.imgWidth = snap.imgWidth;
    state.imgHeight = snap.imgHeight;
    if (state.mainCanvas) {
      state.mainCanvas.width = snap.imgWidth;
      state.mainCanvas.height = snap.imgHeight;
    }
    if (state.maskCanvas) {
      state.maskCanvas.width = snap.imgWidth;
      state.maskCanvas.height = snap.imgHeight;
    }
  }
  const layerStates = snap.layers || snap;
  // Rebuild the state.layers array from the snapshot order. This lets Ctrl+Z
  // restore deleted layers (previously the loop only updated existing
  // ones and silently dropped any layer the snapshot still knew about).
  // Layers absent from the snapshot are dropped — that's the desired
  // behavior for undoing an "+Add" or a paste.
  const _existingById = new Map(state.layers.map(l => [l.id, l]));
  const _rebuilt = [];
  for (const s of layerStates) {
    let layer = _existingById.get(s.id);
    if (!layer) {
      // Layer was deleted (or merged away). Recreate it from the
      // snapshot's ImageData so Ctrl+Z brings it back.
      const c = document.createElement('canvas');
      c.width = s.canvasW || state.imgWidth;
      c.height = s.canvasH || state.imgHeight;
      layer = { id: s.id, name: s.name, canvas: c, ctx: c.getContext('2d'),
                visible: true, opacity: 1, locked: false,
                locks: { pixels: false, transparency: false, position: false } };
    } else {
      _existingById.delete(s.id);
    }
    layer.name = s.name;
    layer.visible = s.visible;
    layer.opacity = s.opacity;
    layer.locked = s.locked;
    layer.locks = _normalizeLayerLocks(s.locks);
    layer.clipped = !!s.clipped;
    layer.blendMode = s.blendMode || 'source-over';
    layer.kind = s.kind || 'raster';
    layer.text = layer.kind === 'text' ? _normalizeTextData(s.text) : null;
    layer.shape = layer.kind === 'shape' ? _normalizeShapeData(s.shape) : null;
    layer.adjustment = layer.kind === 'adjustment' ? _normalizeAdjustmentData(s.adjustment) : null;
    layer.placed = null;
    layer.adjustments = s.adjustments
      ? JSON.parse(JSON.stringify(s.adjustments))
      : layer.adjustments;
    // Restore the retained FX list (and drop any live preview) so undoing an
    // "add effect" step actually removes it. The rebuild path used to leave
    // layer.effects untouched, so a freshly added gradient survived Ctrl+Z.
    layer.effects = Array.isArray(s.effects)
      ? s.effects.map(effect => _normalizeEffect(effect))
      : [];
    layer._effectPreview = null;
    if (s.canvasW && s.canvasH) {
      layer.canvas.width = s.canvasW;
      layer.canvas.height = s.canvasH;
    }
    try { if (s.imageData) layer.ctx.putImageData(s.imageData, 0, 0); } catch (_) {}
    state.layerOffsets.set(layer.id, { ...s.offset });
    if (layer.kind === 'placed' && s.placed?.sourceImageData) {
      const sourceCanvas = document.createElement('canvas');
      sourceCanvas.width = s.placed.sourceW;
      sourceCanvas.height = s.placed.sourceH;
      sourceCanvas.getContext('2d').putImageData(s.placed.sourceImageData, 0, 0);
      layer.placed = _createPlacedData(sourceCanvas, s.placed.matrix, s.placed.sourceName);
      const rendered = _renderPlacedLayer(layer);
      if (rendered) state.layerOffsets.set(layer.id, rendered.offset);
    } else if (layer.kind === 'placed') {
      // Old history entries have only a preview. Keep their visible pixels
      // rather than leaving a broken placed-layer shell.
      layer.kind = 'raster';
    }
    // Restore adjustment sub-layers + invalidate the composite cache
    // so the live render reflects the rolled-back FX state.
    layer.adjLayers = s.adjLayers ? JSON.parse(JSON.stringify(s.adjLayers)) : [];
    if (s.isBase !== undefined) layer.isBase = s.isBase;
    // Restore mask sub-layers — rebuild each mask's canvas from the
    // snapshot's imageData. We don't reuse old mask canvases (snapshot
    // dims might differ after a transform) so a fresh canvas is safer.
    layer.masks = (s.masks || []).map(ms => {
      const mc = document.createElement('canvas');
      mc.width = ms.canvasW || state.imgWidth;
      mc.height = ms.canvasH || state.imgHeight;
      const mctx = mc.getContext('2d');
      try { if (ms.imageData) mctx.putImageData(ms.imageData, 0, 0); } catch {}
      return {
        id: ms.id, name: ms.name, canvas: mc, ctx: mctx,
        visible: ms.visible !== false,
        mode: ms.mode || 'selection',
        space: ms.space || (ms.mode === 'layer' ? 'layer' : 'document'),
        linked: ms.mode === 'layer' ? ms.linked !== false : true,
        offset: { x: Number(ms.offset?.x) || 0, y: Number(ms.offset?.y) || 0 },
      };
    });
    layer.activeMaskId = s.activeMaskId || (layer.masks[0]?.id ?? null);
    layer._adjFinal = null;
    layer._adjFinalKey = null;
    layer._stagedAdj = null;
    layer._editingAdjId = null;
    _rebuilt.push(layer);
  }
  // Drop any layer that's no longer in the snapshot.
  for (const lost of _existingById.values()) state.layerOffsets.delete(lost.id);
  state.layers = _rebuilt;
  state.nextLayerId = Number.isFinite(snap.nextLayerId) ? snap.nextLayerId : state.nextLayerId;
  state.activeLayerId = snap.activeLayerId || state.activeLayerId;
  state.selectedLayerIds = (snap.selectedLayerIds || [state.activeLayerId]).filter(id =>
    state.layers.some(layer => layer.id === id)
  );
  state.selectionAnchorId = snap.selectionAnchorId || state.activeLayerId;
  state.layerGroups = (snap.layerGroups || []).map(group => ({
    ...group,
    effects: Array.isArray(group.effects) ? group.effects.map(effect => _normalizeEffect(effect)) : [],
    masks: (group.masks || []).map(mask => {
      const canvas = document.createElement('canvas');
      canvas.width = mask.canvasW || state.imgWidth;
      canvas.height = mask.canvasH || state.imgHeight;
      const ctx = canvas.getContext('2d');
      try { if (mask.imageData) ctx.putImageData(mask.imageData, 0, 0); } catch {}
      return { ...mask, mode: 'group', space: 'document', canvas, ctx };
    }),
  }));
  state.activeGroupId = snap.activeGroupId || null;
  _normalizeLayerGroups(state);
  _normalizeLayerClipping(state);
  state.lassoPoints = (snap.lassoPoints || []).map(point => ({ ...point }));
  state.lassoActive = !!snap.lassoActive;
  state.guides = {
    vertical: [...(snap.guides?.vertical || [])],
    horizontal: [...(snap.guides?.horizontal || [])],
  };
  if (!state.layers.find(l => l.id === state.activeLayerId) && state.layers.length) {
    state.activeLayerId = state.layers[state.layers.length - 1].id;
  }
  // Repoint the global mask plumbing at the active parent's active
  // mask sub-layer (if any) — undo can swap the actual canvas object.
  {
    const m = _getActiveMaskLayer();
    if (m) { state.maskCanvas = m.canvas; state.maskCtx = m.ctx; }
    else { state.maskCanvas = null; state.maskCtx = null; }
  }
  // Restore wand selection (or clear it if the snapshot had none).
  if (snap.wand && snap.wand.imageData) {
    const mc = document.createElement('canvas');
    mc.width = snap.wand.w;
    mc.height = snap.wand.h;
    mc.getContext('2d').putImageData(snap.wand.imageData, 0, 0);
    state.wandMask = mc;
    state.wandLayerId = snap.wand.layerId;
    state.wandMaskSpace = snap.wand.space || 'layer';
    state.selectionSource = snap.wand.source || null;
    state.wandLastSeed = snap.wand.seed ? { ...snap.wand.seed } : null;
  } else {
    state.wandMask = null;
    state.wandLayerId = null;
    state.wandMaskSpace = 'layer';
    state.selectionSource = null;
    state.wandLastSeed = null;
  }
  state.savedSelections = (snap.savedSelections || []).map(saved => {
    const canvas = document.createElement('canvas');
    canvas.width = saved.w || state.imgWidth;
    canvas.height = saved.h || state.imgHeight;
    try { if (saved.imageData) canvas.getContext('2d').putImageData(saved.imageData, 0, 0); } catch {}
    return { id: saved.id, name: saved.name, canvas };
  });
  if (snap.lastSelection?.imageData) {
    const canvas = document.createElement('canvas');
    canvas.width = snap.lastSelection.w || state.imgWidth;
    canvas.height = snap.lastSelection.h || state.imgHeight;
    canvas.getContext('2d').putImageData(snap.lastSelection.imageData, 0, 0);
    state.lastSelection = { canvas };
  } else state.lastSelection = null;
  state.nextSavedSelectionId = Number.isFinite(snap.nextSavedSelectionId) ? snap.nextSavedSelectionId : 1;
  _renderSavedSelectionsMenu?.();
  composite();
  _precisionGuides?.redrawRulers();
  _renderLayerPanel();
  _syncToolClearIndicators();
  // Refit the viewport when canvas size changed (crop undo/redo) so the
  // user sees the full restored image, not the zoomed-in upper-left
  // corner left over from the previous fit.
  if (dimsChanged) _fitZoom();
  // Update the topbar canvas-size badge directly (the helper is scoped
  // inside _buildEditor, so we touch the DOM here).
  const sizeLabel = document.getElementById('ge-canvas-size');
  if (sizeLabel) sizeLabel.textContent = `${state.imgWidth}×${state.imgHeight} px`;
  state.rembgLiveLayer = null;
  state.rembgLiveSnap = null;
}

function undo() {
  // End sampling before restoring pixels; pointer-up must not replay the
  // unfinished stroke into the restored layer without a new history entry.
  if (state.drawing) _strokeTool.tryEnd();
  if (state.undoStack.length === 0) return;
  const target = state.undoStack.pop();
  const cur = _snapshotState();
  _shareSnapshotPixels(cur, target);
  cur._label = target._label || 'Edit';
  cur._ts = Date.now();
  state.redoStack.push(cur);
  _trimHistoryStack(state.redoStack);
  _restoreState(target);
  _schedulePersist();
  _refreshHistoryPanelIfOpen();
}

function redo() {
  if (state.redoStack.length === 0) return;
  const target = state.redoStack.pop();
  const cur = _snapshotState();
  _shareSnapshotPixels(cur, target);
  cur._label = target._label || 'Edit';
  cur._ts = Date.now();
  state.undoStack.push(cur);
  _trimHistoryStack(state.undoStack);
  _restoreState(target);
  _schedulePersist();
  _refreshHistoryPanelIfOpen();
}

// Jump to any state in the labeled history. Negative offsets go back
// (into state.undoStack), positive go forward (into state.redoStack). 0 = current.
// Used by the history panel.
// History panel — full implementation in editor/history-panel.js.
// Wrappers preserve the legacy names that the topbar History button
// + undo/redo paths already reference.
let _historySnapshotSeq = 0;

// Take a named snapshot: an independent labelled copy of the document that
// survives later edits (and undo-stack trimming) and can be restored later,
// mirroring Photoshop's History-panel snapshots.
function _takeHistorySnapshot(label) {
  const snap = _shareSnapshotPixels(_snapshotState(), state.undoStack.at(-1) || null);
  snap._label = label || ('Snapshot ' + (state.historySnapshots.length + 1));
  snap._ts = Date.now();
  snap._snapshotId = 'snap-' + (++_historySnapshotSeq);
  if (!Array.isArray(state.historySnapshots)) state.historySnapshots = [];
  state.historySnapshots.push(snap);
  while (state.historySnapshots.length > 20) state.historySnapshots.shift();
  _refreshHistoryPanelIfOpen();
  return { id: snap._snapshotId, label: snap._label, ts: snap._ts };
}

// Restore a named snapshot. The pre-restore state is pushed onto the undo
// stack first, so a restore is itself undoable.
function _restoreHistorySnapshot(id) {
  const snap = (state.historySnapshots || []).find(s => s._snapshotId === id);
  if (!snap) throw new Error('snapshot not found');
  try {
    const cur = _shareSnapshotPixels(_snapshotState(), state.undoStack.at(-1) || null);
    cur._label = 'Before snapshot: ' + (snap._label || 'Snapshot');
    cur._ts = Date.now();
    state.undoStack.push(cur);
    _trimHistoryStack(state.undoStack);
    state.redoStack = [];
  } catch (e) { console.error('[gallery] snapshot restore push:', e); }
  _restoreState(snap);
  _schedulePersist();
  _refreshHistoryPanelIfOpen();
  return true;
}

function _deleteHistorySnapshot(id) {
  state.historySnapshots = (state.historySnapshots || []).filter(s => s._snapshotId !== id);
  _refreshHistoryPanelIfOpen();
  return true;
}

function _listHistorySnapshots() {
  return (state.historySnapshots || []).map(s => ({ id: s._snapshotId, label: s._label, ts: s._ts }));
}

const _historyPanel = createHistoryPanel({
  undo,
  redo,
  takeSnapshot: (label) => _takeHistorySnapshot(label),
  restoreSnapshot: (id) => _restoreHistorySnapshot(id),
  deleteSnapshot: (id) => _deleteHistorySnapshot(id),
  listSnapshots: () => _listHistorySnapshots(),
});
const _jumpToHistory             = _historyPanel.jumpToHistory;
const _toggleHistoryPanel        = _historyPanel.toggleHistoryPanel;
const _refreshHistoryPanelIfOpen = _historyPanel.refreshHistoryPanelIfOpen;

// _relTime lives in editor/layer-helpers.js.

// ── Canvas event helpers ──

// _canvasCoords lives in editor/canvas-coords.js — see import at top.

// ── Drawing ──

// Rasterize prompts live in editor/rasterize-prompts.js.
const _rasterizePrompts = createRasterizePrompts({
  activeLayer,
  _activeParentLayer,
  _getActiveMaskLayer,
  _saveState,
  composite,
  _renderLayerPanel,
  _schedulePersist,
  uiModule,
});
const _pixelPaintTools = _rasterizePrompts.pixelPaintTools;
const _offerRasterizeForTool = _rasterizePrompts.offerRasterizeForTool;
const _rasterizeLayerNow = _rasterizePrompts.rasterizeLayerNow;
const _confirmRasterizeLayer = _rasterizePrompts.confirmRasterizeLayer;
const _isRasterizePromptPending = _rasterizePrompts.isRasterizePromptPending;

// Floating popup that appears after an inpaint stroke so the user can
// type a prompt and Generate without diverting to the side panel. The
// popup re-uses the existing #ge-inpaint-prompt and #ge-inpaint-run
// elements by reparenting them into a positioned wrapper, so all the
// existing handlers (Enter to submit, generate-button click) still fire.
// Inpaint-stroke prompt popup feature was removed — the user types in
// the side panel and hits Generate there. Helpers _showInpaintPrompt /
// _dismissInpaintPrompt and their dismiss-handlers were dead code and
// have been deleted.

// Clone Stamp painter — stamps circular samples from the source
// snapshot at every interpolated point between the last brush position
// and the current one, so a drag produces a continuous clone. The
// sample offset is fixed at stroke-start (Photoshop "aligned" mode):
// `sample = source + (cursor − strokeStart)`.
// Stroke pipeline — paints one segment last→current onto the active
// layer (or active mask sub-layer). Full implementation in
// editor/stroke-pipeline.js.
const _strokePipeline = createStrokePipeline({
  // Use the fallback-capable parent resolver so the stroke pipeline
  // and _getActiveMaskLayer() agree on which layer is active. Plain
  // activeLayer() returns null when activeLayerId is stale, which made
  // strokeTo bail even though a mask had been created on the fallback
  // parent — the "inpaint draws nothing" bug.
  activeLayer: () => activeLayer() || _activeParentLayer(),
  getActiveMaskLayer: () => _getStrokeTargetMask(),
  composite,
});
const _beginStroke = _strokePipeline.beginStroke;
const _strokeTo = _strokePipeline.strokeTo;
const _endStroke = _strokePipeline.endStroke;

// ── Move tool ──

// Move tool — full implementation lives in editor/tools/move.js. Wrap
// `_beginMove` / `_continueMove` / `_endMove` to the factory output so
// the existing dispatcher (_beginDraw / _continueDraw / _endDraw) keeps
// working without changes.
const _layerGeometry = createLayerGeometryController({ activeLayer, saveState: _saveState, composite });
const _moveTool = createMoveTool({
  activeLayer,
  saveState: _saveState,
  composite,
  onPositionChange: (layer, before, next) => {
    _layerGeometry.trackExternalMove(layer, before, next);
    if (state.transformActive) _drawTransformHandles();
  },
});
const _beginMove    = _moveTool.begin;
const _continueMove = _moveTool.drag;
const _endMove      = _moveTool.end;

// ── Crop tool ──

// Crop tool — full implementation in editor/tools/crop.js. Wire
// `_beginCrop` / `_continueCrop` / `_endCrop` to the factory output so
// the existing dispatcher keeps working without changes.
const _cropTool = createCropTool({
  composite,
  showCropApply: () => _showCropApply(),
  snapFrame: (frame, center) => _computeTransformSnap(frame, center),
  syncCropFrame: () => _syncCropFrame(),
});
const _beginCrop    = _cropTool.begin;
const _continueCrop = _cropTool.drag;
const _endCrop      = _cropTool.end;

// Apply panel, cancel and the crop itself live in editor/crop-commands.js.
const _cropCommands = createCropCommands({
  _cropTool,
  composite,
  _saveState,
  _renderLayerPanel,
  _schedulePersist,
  _fitZoom,
});
const _cancelCrop = _cropCommands.cancelCrop;
const _showCropApply = _cropCommands.showCropApply;
const _applyCrop = _cropCommands.applyCrop;

// Text layers live in editor/text-controls.js.
const _textControls = createTextControls({
  _getTextEditor: () => _textEditor,
  composite,
  _renderLayerPanel,
  _saveState,
  uiModule,
});
const _rerenderTextLayer = _textControls.rerenderTextLayer;
const _wireTextControls = _textControls.wireTextControls;
const _placeText = _textControls.placeText;

let _textEditor = null;

// Shape layers live in editor/shape-controls.js.
const _shapeControls = createShapeControls({
  composite,
  _renderLayerPanel,
  _saveState,
  _schedulePersist,
  uiModule,
});
const _wireShapeControls = _shapeControls.wireShapeControls;
const _beginShape = _shapeControls.beginShape;
const _continueShape = _shapeControls.continueShape;
const _endShape = _shapeControls.endShape;
const _cancelShapeDraft = _shapeControls.cancelShapeDraft;
const _hasShapeDraft = _shapeControls.hasShapeDraft;

// ── Free Transform (Ctrl+Alt+T) ──

// Transform session — full implementation in
// editor/tools/transform-session.js. Wrappers preserve the legacy
// names that the dispatcher / toolbar / shortcuts already reference.
const _transformSession = createTransformSession({
  activeLayer,
  saveState: _saveState,
  composite,
  fitZoom: () => _fitZoom(),
  drawTransformHandles: () => _drawTransformHandles(),
  showCanvasLoading: (label) => _showCanvasLoading(label),
  hideCanvasLoading: () => _hideCanvasLoading(),
  undo,
  uiModule,
  syncGeometryControls: () => _layerGeometry.sync(),
  getDocumentSelection: () => _selectionMaskAsDocument({ materializeLasso: true }),
  syncSelectionUi: () => _syncToolClearIndicators(),
  schedulePersist: () => _schedulePersist(),
});
const _startTransform      = _transformSession.startTransform;
const _startSelectionTransform = _transformSession.startSelectionTransform;
const _openTransformPopup  = _transformSession.openTransformPopup;
const _closeTransformPopup = _transformSession.closeTransformPopup;
const _reapplyTransform    = _transformSession.reapplyTransform;
const _nudgeTransform      = _transformSession.nudgeTransform;
const _confirmTransform    = _transformSession.confirmTransform;
const _cancelTransform     = _transformSession.cancelTransform;
window.__galleryEditorHandleEscape = () => {
  const aiSettings = document.querySelector('.ge-ai-settings:not([hidden])');
  if (aiSettings) {
    aiSettings.querySelector('[data-ai-settings-close]')?.click();
    return true;
  }
  const sizePrompt = document.getElementById('ge-canvas-size-overlay');
  if (sizePrompt && getComputedStyle(sizePrompt).display !== 'none') {
    sizePrompt._cancelCanvasSize?.();
    return true;
  }
  // A tool's "More" popover sits above the strip; Escape closes it first.
  const openMore = document.querySelector('.ge-opt-more:not([hidden])');
  if (openMore) {
    openMore.hidden = true;
    document.querySelectorAll('.ge-more-toggle').forEach((btn) => {
      btn.setAttribute('aria-expanded', 'false');
      btn.classList.remove('active');
    });
    return true;
  }
  if (state.transformActive) {
    _cancelTransform();
    return true;
  }
  if (state.cropRect || state.cropping || state.cropMoving) {
    _cancelCrop('escape');
    return true;
  }
  if (state.marqueeActive || state.selectionMoving) {
    _marqueeTool.cancel('escape');
    return true;
  }
  if (state.lassoActive || state.lassoPoints.length) {
    _cancelLasso();
    return true;
  }
  if (state.gradientActive) {
    _gradientTool.cancel();
    return true;
  }
  if (_hasShapeDraft()) {
    _cancelShapeDraft();
    return true;
  }
  return false;
};

// ── Lasso tool ──

// Lasso tool — full implementation in editor/tools/lasso.js.
const _lassoTool = createLassoTool({
  activeLayer,
  saveState: _saveState,
  commitSelectionMask: (mask, layer, mode, source, offset) => _commitSelectionMask(mask, layer, mode, source, offset),
  composite,
  drawLassoOverlay: () => _drawLassoOverlay(),
  syncToolClearIndicators: () => _syncToolClearIndicators(),
});
const _beginLasso    = _lassoTool.begin;
const _continueLasso = _lassoTool.drag;
const _endLasso      = _lassoTool.end;
const _cancelLasso   = _lassoTool.cancel;
const _penTool = createPenSelectionTool({
  activeLayer, saveState: _saveState, composite,
  commitSelectionMask: _commitSelectionMask,
  syncSelectionUi: () => _syncToolClearIndicators(),
  // Repaint just the pen overlay while a path is being drawn instead of
  // re-compositing the whole document on every click/drag.
  redraw: () => _penTool.draw(),
  // Closing a path only changes the selection mask; refreshing the ants is
  // enough and avoids a full document composite on big canvases.
  refreshSelection: () => _refreshSelectionOverlay(),
});

// Liquify warp brush — warps the active layer's pixels in place. One undo
// snapshot per stroke; the whole doc is composited live while dragging.
const _liquifyTool = createLiquifyTool({
  activeLayer,
  saveState: _saveState,
  composite,
});

// Layered PSD export lives in editor/psd-export.js.
const _psdExport = createPsdExport({ uiModule });
const _exportLayeredPsd = _psdExport.exportLayeredPsd;

// The path layer lives in editor/path-draft.js.
const _pathDraft = createPathDraft({
  _renderLayerPanel,
  _schedulePersist,
  // Created right below; resolved at call time.
  _pathTool: { finish: () => _pathTool.finish(), cancel: () => _pathTool.cancel() },
  uiModule,
});
const _ensurePathLayer = _pathDraft.ensurePathLayer;
const _drawPathDraft = _pathDraft.drawPathDraft;
const _commitPathDraft = _pathDraft.commitPathDraft;
const _cancelPathDraft = _pathDraft.cancelPathDraft;
const _wirePathControls = _pathDraft.wirePathControls;

const _pathTool = createPenPathTool({
  saveState: _saveState,
  canvasCoords: (e) => _canvasCoords(e, state.mainCanvas),
  mainCanvas: () => state.mainCanvas,
  ensurePathLayer: () => _ensurePathLayer(),
  drawPath: (layer, points) => _drawPathDraft(layer, points),
  commitPath: (layer) => _commitPathDraft(layer),
  cancelPath: (layer) => _cancelPathDraft(layer),
  composite,
  syncToolClearIndicators: () => _syncToolClearIndicators(),
});

const _marqueeTool = createMarqueeTool({
  activeLayer,
  saveState: _saveState,
  composite,
  drawOverlay: _drawMarqueeOverlay,
  syncSelectionUi: () => _syncToolClearIndicators(),
  ensureDocumentSelection: () => _selectionMaskAsDocument({ materializeLasso: true }),
  snapFrame: (frame, center) => _computeTransformSnap(frame, center),
});

// Magic wand — selection-only click handler in editor/tools/wand.js.
const _wandTool = createWandTool({
  activeLayer,
  saveState: _saveState,
  composite,
  wandHits: (x, y) => _wandHits(x, y),
  runMagicWand: (x, y, mode) => _runMagicWand(x, y, mode),
  deselectSelection: () => _deselectSelection(),
});

// Quick Selection brush — grows the selection at each sampled point.
const _quickSelectTool = createQuickSelectTool({
  activeLayer,
  saveState: _saveState,
  composite,
  runMagicWand: (x, y, mode, opts) => _runMagicWand(x, y, mode, opts),
  canvasCoords: (e) => _canvasCoords(e, state.mainCanvas),
  brushSize: () => state.quickSelectBrushSize || 24,
  syncToolClearIndicators: () => _syncToolClearIndicators(),
});

// Object Selection brush — SAM-driven stroke → object mask.
const _objectSelectTool = createObjectSelectTool({
  activeLayer,
  saveState: _saveState,
  requestSam: (layer, payload, mode) => _requestAndApplySamMask(layer, payload, mode, null, {}),
  canvasCoords: (e) => _canvasCoords(e, state.mainCanvas),
  layerOffset: (layer) => state.layerOffsets.get(layer.id) || { x: 0, y: 0 },
  showToast: (msg) => uiModule?.showToast?.(msg),
  syncToolClearIndicators: () => _syncToolClearIndicators(),
});

// Patch tool — drag from inside a selection to a clean source region on
// release the selected content is replaced by that region (feathered seam).
// Pixel work lives in editor/patch-ops.js. Content-Aware Move (below) is the
// Edit-menu cousin that moves the selection and diffusion-fills the hole.
const _patchTool = createPatchTool({
  activeLayer,
  canvasCoords: (e) => _canvasCoords(e, state.mainCanvas),
  saveState: _saveState,
  showToast: (msg) => uiModule?.showToast?.(msg),
  onApply: (dx, dy) => _applyPatchOffset(dx, dy, { history: false }),
});

const _perspectiveCropTool = createPerspectiveCropTool({
  getCanvas: () => state.mainCanvas,
  showToast: (msg) => uiModule?.showToast?.(msg),
  onApply: (corners) => _applyPerspectiveCrop(corners),
});

// The crop itself lives in editor/perspective-crop-commands.js.
const _perspectiveCropCommands = createPerspectiveCropCommands({
  _perspectiveCropTool,
  _saveState,
  _restoreDraft,
  _fitZoom,
  composite,
  _renderLayerPanel,
});
const _applyPerspectiveCrop = _perspectiveCropCommands.applyPerspectiveCrop;
const _openPerspectiveCrop = _perspectiveCropCommands.openPerspectiveCrop;

// Patch and Content-Aware Move live in editor/patch-commands.js.
const _patchCommands = createPatchCommands({
  _saveState,
  composite,
});
const _applyPatchOffset = _patchCommands.applyPatchOffset;
const _applyContentAwareMove = _patchCommands.applyContentAwareMove;

// Clone-stamp tool — source-pick + stroke-start handler in
// editor/tools/clone.js. Per-sample stamping still runs through the
// shared stroke pipeline (`_strokeTo`) since clone-mode is detected
// there from state.cloneSourceSnapshot.
const _cloneTool = createCloneTool({
  activeLayer,
  saveState: _saveState,
  beginStroke: (sample, tool) => _beginStroke(sample, tool),
  showToast: (msg) => { if (uiModule) uiModule.showToast(msg); },
  onSourceChanged: _syncCloneSourceUi,
  getSampleCanvas: ({ layer, mode }) => mode === 'composite'
    ? state.documentCompositeCanvas
    : layer?.canvas,
});

const _eyedropperTool = createEyedropperTool({
  activeLayer,
  composite,
  syncColor: (color) => {
    state.container?.querySelectorAll('.ge-color-picker').forEach(input => {
      input.value = color;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  },
  syncPreview: (color, sample, e) => {
    const value = state.container?.querySelector('#ge-eyedropper-live-value');
    const rgbValue = state.container?.querySelector('#ge-eyedropper-live-rgb');
    const hslValue = state.container?.querySelector('#ge-eyedropper-live-hsl');
    const swatch = state.container?.querySelector('#ge-eyedropper-live-swatch');
    const loupe = state.container?.querySelector('#ge-eyedropper-loupe');
    if (value) value.textContent = color || 'No visible pixel';
    const rgb = sample?.rgb;
    if (rgbValue) rgbValue.textContent = rgb ? `RGB ${rgb.join(' ')}` : 'RGB --';
    if (hslValue) {
      if (!rgb) hslValue.textContent = 'HSL --';
      else {
        const [r, g, b] = rgb.map(channel => channel / 255);
        const max = Math.max(r, g, b);
        const min = Math.min(r, g, b);
        const delta = max - min;
        const lightness = (max + min) / 2;
        let hue = 0;
        let saturation = 0;
        if (delta) {
          saturation = delta / (1 - Math.abs(2 * lightness - 1));
          if (max === r) hue = ((g - b) / delta) % 6;
          else if (max === g) hue = (b - r) / delta + 2;
          else hue = (r - g) / delta + 4;
          hue = Math.round(hue * 60);
          if (hue < 0) hue += 360;
        }
        hslValue.textContent = `HSL ${hue} ${Math.round(saturation * 100)}% ${Math.round(lightness * 100)}%`;
      }
    }
    if (swatch) {
      swatch.style.background = color || 'transparent';
      swatch.classList.toggle('empty', !color);
    }
    if (loupe) _drawEyedropperLoupe(loupe, sample);
    if (_isCursorLoupeVisible()) {
      if (sample) {
        _drawEyedropperLoupe(_ensureCursorLoupe(), sample);
        _positionCursorLoupe(e);
      } else {
        _setCursorLoupe(false);
      }
    }
  },
  showToast: (msg) => uiModule?.showToast(msg),
});

const _bucketTool = createBucketTool({
  activeLayer: () => activeLayer() || _activeParentLayer(),
  saveState: _saveState,
  composite,
  renderLayerPanel: () => _renderLayerPanel(),
  showToast: (msg) => uiModule?.showToast(msg),
});

const _gradientTool = createGradientTool({
  activeLayer,
  saveState: _saveState,
  composite,
  schedulePersist: _schedulePersist,
  renderLayerPanel: () => _renderLayerPanel(),
  getSettings: () => ({
    start: document.getElementById('ge-gradient-start')?.value || state.gradientStart,
    mid: document.getElementById('ge-gradient-mid')?.value || state.gradientMid,
    midPosition: document.getElementById('ge-gradient-mid-position')?.value ?? state.gradientMidPosition,
    midEnabled: document.getElementById('ge-gradient-mid-enabled')?.checked ?? state.gradientMidEnabled,
    extraStops: [...(document.querySelectorAll('#ge-gradient-extra-stops [data-gradient-extra-stop]') || [])].map(row => ({
      color: row.querySelector('[data-gradient-stop-color]')?.value,
      position: row.querySelector('[data-gradient-stop-position]')?.value,
    })),
    end: document.getElementById('ge-gradient-end')?.value || state.gradientEnd,
    endAlpha: document.getElementById('ge-gradient-end-alpha')?.value ?? state.gradientEndAlpha,
    opacity: document.getElementById('ge-gradient-opacity')?.value ?? state.gradientOpacity,
    type: document.getElementById('ge-gradient-type')?.value || state.gradientType,
  }),
});

// One-click gradient fill lives in editor/gradient-fill.js.
const _gradientFill = createGradientFill({ _gradientTool });
const _applyFullGradient = _gradientFill.applyFullGradient;

// Transform-tool drag interactions (handle picking, rotation, resize)
// in editor/tools/transform-drag.js. The dispatcher calls
// `tryBegin/tryContinue/tryEnd` and short-circuits when they return true.
const _transformDragTool = createTransformDragTool({
  composite,
  drawTransformHandles: () => _drawTransformHandles(),
  reapplyTransform: () => _reapplyTransform(),
  getTransformHandle: (x, y, options) => _getTransformHandle(x, y, options),
  cursorForHandle: _cursorForHandle,
  pointInTransformFrame: (x, y) => _containsTransformFramePoint(x, y),
  snapTransformFrame: (frame, center) => _computeTransformSnap(frame, center),
});

// Shared stroke pipeline (brush / eraser / inpaint) in
// editor/tools/stroke.js. Clone reuses tryContinue / tryEnd via the
// shared drawing flag; clone's own begin is in editor/tools/clone.js.
const _strokeTool = createStrokeTool({
  saveState: _saveState,
  undo,
  beginStroke: (sample, tool) => _beginStroke(sample, tool),
  strokeTo: (sample) => _strokeTo(sample),
  endStroke: (sample) => _endStroke(sample),
  composite,
  getActiveMaskLayer: () => _getStrokeTargetMask(),
  activeParentLayer: () => _activeParentLayer(),
  ensureActiveMaskLayer: () => _ensureActiveMaskLayer(),
  createLayer,
  renderLayerPanel: () => _renderLayerPanel(),
  syncToolClearIndicators: () => _syncToolClearIndicators(),
  showToast: (message) => uiModule?.showToast(message),
});

// Convert the document working mode. Only RGB <-> Grayscale are
// destructive; CMYK/Lab are metadata-only (menu entries are disabled).
function _setColorMode(mode) {
  if (mode === 'rgb' || mode === 'grayscale') {
    if (state.colorMode === mode) {
      uiModule?.showToast?.(`Already in ${mode === 'rgb' ? 'RGB' : 'Grayscale'} mode`);
      return;
    }
    const converted = _applyColorMode(state.layers, mode);
    state.colorMode = mode;
    _saveState(`Convert to ${mode === 'rgb' ? 'RGB' : 'Grayscale'}`);
    composite();
    _renderLayerPanel();
    uiModule?.showToast?.(`Converted ${converted} layer${converted === 1 ? '' : 's'} to ${mode === 'rgb' ? 'RGB' : 'Grayscale'}`);
  }
}

// The magic wand lives in editor/wand-selection.js.
const _wandSelection = createWandSelection({
  _saveState,
  composite,
  _syncToolClearIndicators,
});
const _runMagicWand = _wandSelection.runMagicWand;

// SAM selection lives in editor/sam-selection.js.
const _samSelection = createSamSelection({
  _saveState,
  composite,
  _syncToolClearIndicators,
  uiModule,
});
const _cancelSamQuery = _samSelection.cancelSamQuery;
const _isSamQueryRunning = _samSelection.isSamQueryRunning;
const _runSamSelection = _samSelection.runSamSelection;
const _runSamTextSelection = _samSelection.runSamTextSelection;
const _requestAndApplySamMask = _samSelection.requestAndApplySamMask;
const _samWithRetry = _samSelection.samWithRetry;

// Selection to mask lives in editor/selection-to-mask.js.
const _selectionToMask = createSelectionToMask({
  composite,
  _renderLayerPanel,
  uiModule,
});
const _wandToMask = _selectionToMask.wandToMask;

// The inpaint colour match lives in editor/inpaint-auto-match.js.
const _inpaintAutoMatch = createInpaintAutoMatch({
  _saveState,
  composite,
  _renderLayerPanel,
  uiModule,
});
const _autoMatchLastInpaintLayer = _inpaintAutoMatch.autoMatchLastInpaintLayer;

// Pixel clipboard and selection-to-layer commands live in
// editor/pixel-clipboard.js.
const _pixelClipboard = createPixelClipboard({
  _rasterizeLayerNow,
  _confirmRasterizeLayer,
  activeLayer,
  _getActiveMaskLayer,
  _selectionMaskAsDocument,
  _saveState,
  composite,
  _renderLayerPanel,
  _deselectSelection,
  createLayer,
  _revealLayerPanel,
  _ensureActiveMaskLayer,
  _buildLassoMask,
  uiModule,
});
const _canMutateLayerPixels = _pixelClipboard.canMutateLayerPixels;
const _readPixelTarget = _pixelClipboard.readPixelTarget;
const _preparePixelTarget = _pixelClipboard.preparePixelTarget;
const _copyPixelsToClipboard = _pixelClipboard.copyPixelsToClipboard;
const _wandDeleteSelection = _pixelClipboard.wandDeleteSelection;
const _wandCopyToNewLayer = _pixelClipboard.wandCopyToNewLayer;
const _lassoDeleteSelection = _pixelClipboard.lassoDeleteSelection;
const _lassoCopyToLayer = _pixelClipboard.lassoCopyToLayer;
const _lassoToMask = _pixelClipboard.lassoToMask;

// Selection commands live in editor/selection-commands.js. Created after the
// pixel clipboard, which makes the new layer for Select and Mask.
const _selectionCommands = createSelectionCommands({
  _filterSliderPrompt,
  _saveState,
  composite,
  _syncToolClearIndicators,
  _selectionMaskAsDocument,
  _wandToMask,
  _wandCopyToNewLayer,
  _deselectSelection,
  _renderLayerOutput,
  _activateSelectionCanvas,
  uiModule,
});
const _colorRangeSelection = _selectionCommands.colorRangeSelection;
const _applyOfflineSubjectSelection = _selectionCommands.applyOfflineSubjectSelection;
const _selectAndMask = _selectionCommands.selectAndMask;
const _wandClear = _selectionCommands.wandClear;
const _loadLayerAlphaAsSelection = _selectionCommands.loadLayerAlphaAsSelection;
const _loadMaskAsSelection = _selectionCommands.loadMaskAsSelection;
const _invertSelection = _selectionCommands.invertSelection;

// Draw dispatch lives in editor/draw-dispatch.js. Created after every tool it
// dispatches to.
const _drawDispatch = createDrawDispatch({
  _renderLayerOutput,
  _renderLayerPanel,
  _syncToolClearIndicators,
  _pixelPaintTools,
  _confirmRasterizeLayer,
  _transformDragTool,
  _zoomToolClick,
  _wandTool,
  _runSamSelection,
  _placeText,
  _beginShape,
  _continueShape,
  _endShape,
  _hasShapeDraft,
  _eyedropperTool,
  _gradientTool,
  _marqueeTool,
  _penTool,
  _pathTool,
  _beginMove,
  _continueMove,
  _endMove,
  _beginCrop,
  _continueCrop,
  _endCrop,
  _bucketTool,
  _beginLasso,
  _continueLasso,
  _endLasso,
  _quickSelectTool,
  _objectSelectTool,
  _patchTool,
  _cloneTool,
  _liquifyTool,
  _strokeTool,
});
const _beginDraw = _drawDispatch.beginDraw;
const _continueDraw = _drawDispatch.continueDraw;
const _endDraw = _drawDispatch.endDraw;

// ── Edge feather ──

// Retained effects and layer styles live in editor/retained-effects.js.
const _retainedEffects = createRetainedEffects({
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
});
const _addRetainedGaussianBlur = _retainedEffects.addRetainedGaussianBlur;
const _addRetainedEffect = _retainedEffects.addRetainedEffect;
const _applyLayerStyleNonInteractive = _retainedEffects.applyLayerStyleNonInteractive;
const _editRetainedEffect = _retainedEffects.editRetainedEffect;
const _addEffectMask = _retainedEffects.addEffectMask;
const _rasterizeEffects = _retainedEffects.rasterizeEffects;

const {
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
} = createFilterCommands({ _applyLiveBlur, _saveState, _canMutateLayerPixels });

// Quick Mask and the selection nudge live in editor/quick-mask.js.
const _quickMask = createQuickMask({
  _clickToolButton,
  _selectionMaskAsDocument,
  composite,
  _saveState,
  uiModule,
});
const _buildQuickMaskBar = _quickMask.buildQuickMaskBar;
const _toggleQuickMask = _quickMask.toggleQuickMask;
const _nudgeSelectionBoundary = _quickMask.nudgeSelectionBoundary;
const _resetSelectionNudge = _quickMask.resetSelectionNudge;

// ── Build DOM ──

function _buildEditor(container) {
  const signal = _editorSessionSignal();
  document.querySelectorAll('body > #ge-save-menu').forEach(el => el.remove());
  container.innerHTML = '';
  container.className = 'gallery-editor';
  // Mark the page while the editor is open so shared overlays (e.g. toasts)
  // can avoid the editor's own top rows on small screens.
  try { document.body.classList.add('ge-editor-open'); } catch (_) {}

  // Toolbar (left) — DOM construction lives in editor/build/toolbar.js;
  // the big tool-switch handler stays here so it can touch module state.
  let canvasNavigation = null;
  const { toolbar, toolKeyMap: _toolKeyMap, syncActive: _syncToolActive } = _buildToolbar({
    signal,
    currentTool: state.tool,
    onClearSelection: (which) => {
      if (which === 'marquee' || which === 'wand' || which === 'lasso'
        || which === 'quickselect' || which === 'objectselect') {
        // _wandClear()/_deselectSelection() materializes and clears the lasso
        // too, so it fully clears the selection for every one of these tools.
        _wandClear();
      } else if (which === 'sam') {
        _openSamPrompt();
        return;
      }
      _syncToolClearIndicators();
    },
    onSelectTool: (toolId, _btn, toolbarEl) => {
      if (state.tool !== toolId) {
        _penTool.cancel();
        // Finish a paint gesture before its tool identity changes.
        if (state.drawing) _strokeTool.tryEnd();
        if (state.tool === 'crop') _cropTool.reset();
        else _cropTool.cancel('tool-switch');
        _marqueeTool.cancel('tool-switch');
        _quickSelectTool.cancel();
        _objectSelectTool.cancel();
        if (state.gradientActive) _gradientTool.cancel();
        _transformDragTool.tryEnd();
      }
      // Leaving transform mode without confirm? Treat tool change as confirm.
      if (state.transformActive && toolId !== 'transform') _confirmTransform();
      if (toolId !== 'text' && _textEditor?.isOpen()) _textEditor.close(true);
      // Re-clicking the active tool toggles the mobile control sheet —
      // lets the user swipe-down to dismiss, then tap the tool again to
      // bring it back. On desktop this is a no-op visually since the
      // controls live in the right panel.
      const reactivated = state.tool === toolId;
      state.tool = toolId;
      // Pixel is its own tool: it always stamps hard 1px squares, while a
      // regular Brush/Eraser drops the pixel flag so they paint normally.
      if (toolId === 'pixel') state.brushPixel = true;
      else if (toolId === 'brush' || toolId === 'eraser') state.brushPixel = false;
      // Paint tools rasterize silently on the canvas press (undoable), so a
      // single click always paints — never a dialog at tool select.
      if (!_pixelPaintTools.has(toolId)) void _offerRasterizeForTool(toolId);
      state.hoveredHandle = null;
      const controls = document.getElementById('ge-controls') || document.querySelector('.ge-controls');
      if (controls) {
        if (reactivated && window.innerWidth <= 820) controls.classList.toggle('dismissed');
        else controls.classList.remove('dismissed');
      }
      // On mobile, picking a tool that's about to SHOW its controls
      // panel auto-minimises the layers sheet so the controls aren't
      // covered. Swiping the layers handle back up restores it.
      const isMobile = window.innerWidth <= 820;
      const hasToolControls = ['move', 'transform', 'brush', 'pixel', 'gradient', 'bucket', 'crop', 'eraser', 'clone', 'heal', 'smudge', 'dodge', 'burn', 'liquify', 'eyedropper', 'text', 'shape', 'path', 'marquee', 'lasso', 'pen', 'quickselect', 'objectselect', 'wand', 'inpaint', 'sam'].includes(toolId);
      const controlsVisible = controls && !controls.classList.contains('dismissed');
      if (isMobile && hasToolControls && controlsVisible) {
        const rp = document.querySelector('.ge-right-panel');
        if (rp) {
          rp.classList.remove('expanded');
          rp.classList.add('minimized');
        }
      }
      toolbarEl.querySelectorAll('.ge-tool-btn').forEach(b => b.classList.toggle('active', b.dataset.tool === state.tool));
      _syncToolActive(state.tool);
      const statusTool = document.getElementById('ge-status-tool');
      if (statusTool) statusTool.textContent = _TOOLS[toolId]?.label || toolId || '';
      _renderOptionsBar(optionsBar, state.tool);
      // Desktop dock: Move/Transform drive the Position X/Y/W/H fields that
      // now live in the Properties panel, so reveal them. (Tool Options is
      // no longer a dock panel — it renders in the options bar.)
      if (dock && (toolId === 'move' || toolId === 'transform')) dock.show('properties');
      // Activate drag-resize handles when picking the Resize tool
      if (toolId === 'transform' && !state.transformActive) {
        _startTransform();
        _maybeShowTransformHint();
      }
      // Show/hide brush controls. Brush, Eraser AND Clone use the
      // shared size+color row; Inpaint has its OWN size slider.
      const brushControls = document.getElementById('ge-brush-controls');
      const needsBrush = ['brush', 'pixel', 'eraser', 'clone', 'heal', 'smudge', 'dodge', 'burn'].includes(toolId);
      if (brushControls) brushControls.style.display = needsBrush ? '' : 'none';
      // Surface the brush-preset picker inline in the options bar for
      // painting tools instead of burying it behind the "..." overflow.
      if (brushControls) brushControls.classList.toggle('ge-has-brush-presets', needsBrush);
      const textSection = document.getElementById('ge-text-section');
      const penSection = document.getElementById('ge-pen-section');
      if (penSection) penSection.style.display = toolId === 'pen' ? '' : 'none';
      const liquifySection = document.getElementById('ge-liquify-section');
      if (liquifySection) liquifySection.style.display = toolId === 'liquify' ? '' : 'none';
      if (textSection) textSection.style.display = toolId === 'text' ? '' : 'none';
      // The Text option set is wider than the thin strip: let the bar grow
      // to a second row instead of clipping the trailing fields.
      document.querySelector('.ge-options-bar')?.classList.toggle('ge-options-tall', toolId === 'text');
      if (toolId === 'text') _syncTextControls();
      const shapeSection = document.getElementById('ge-shape-section');
      if (shapeSection) shapeSection.style.display = toolId === 'shape' ? '' : 'none';
      if (toolId === 'shape') _syncShapeControls();
      const pathSection = document.getElementById('ge-path-section');
      if (pathSection) pathSection.style.display = toolId === 'path' ? '' : 'none';
      if (toolId === 'path') _wirePathControls();
      const gradientSection = document.getElementById('ge-gradient-section');
      if (gradientSection) gradientSection.style.display = toolId === 'gradient' ? '' : 'none';
      const geometrySection = document.getElementById('ge-layer-geometry-section');
      if (geometrySection) geometrySection.style.display = '';
      if (['move', 'transform'].includes(toolId)) _layerGeometry.sync();
      // Eraser and Clone don't care about color — hide the color row.
      const colorRow = document.getElementById('ge-color-row');
      if (colorRow) colorRow.style.display = ['eraser', 'clone', 'heal', 'smudge', 'dodge', 'burn', 'liquify'].includes(toolId) ? 'none' : '';
      const colorLabel = colorRow?.querySelector('label');
      if (colorLabel) colorLabel.textContent = 'Color';
      // Secondary modifiers stay in More; brush softness remains in the main
      // strip. Only the active tool's secondary group is shown.
      const strokeTool = (toolId === 'brush' || toolId === 'pixel' || toolId === 'dodge' || toolId === 'burn') ? 'brush'
        : toolId === 'eraser' ? 'eraser'
          : (toolId === 'clone' || toolId === 'heal') ? 'clone'
            : toolId === 'smudge' ? 'smudge'
              : '';
      document.querySelectorAll('#ge-brush-more-menu [data-stroke-tool]').forEach((row) => {
        row.style.display = row.dataset.strokeTool === strokeTool ? '' : 'none';
      });
      const dodgeBurnRow = document.getElementById('ge-dodgeburn-intensity-row');
      const brushSoftnessRow = document.getElementById('ge-brush-softness-row');
      if (brushSoftnessRow) brushSoftnessRow.style.display = ['brush', 'dodge', 'burn'].includes(toolId) ? '' : 'none';
      // Intensity sits in the strip next to Size, so it must show for Dodge and
      // Burn only (and never for the other brush-family tools).
      if (dodgeBurnRow) dodgeBurnRow.style.display = (toolId === 'dodge' || toolId === 'burn') ? '' : 'none';
      const dodgeBurnSlider = document.getElementById('ge-dodgeburn-intensity');
      if (dodgeBurnSlider) {
        const intensity = Number.isFinite(state.dodgeBurnIntensity) ? state.dodgeBurnIntensity : 25;
        dodgeBurnSlider.value = String(intensity);
        const label = document.getElementById('ge-dodgeburn-intensity-label');
        if (label) label.textContent = `${Math.round(intensity)}%`;
      }
      // Every stroke group reads the same: a titled card of rows. The shared
      // brush card is shown for Brush / Pixel / Dodge / Burn, so relabel its
      // heading to the active tool (and the clone card to Healing for heal).
      const brushStrokeTitle = document.getElementById('ge-stroke-title-brush');
      if (brushStrokeTitle) brushStrokeTitle.textContent = _TOOLS[toolId]?.label || 'Brush';
      const cloneStrokeTitle = document.getElementById('ge-stroke-title-clone');
      if (cloneStrokeTitle) cloneStrokeTitle.textContent = toolId === 'heal' ? 'Healing' : 'Clone';
      const cloneSection = document.getElementById('ge-clone-section');
      if (cloneSection) cloneSection.style.display = ['clone', 'heal'].includes(toolId) ? '' : 'none';
      const cloneTitle = cloneSection?.querySelector('.ge-section-title > span');
      if (cloneTitle) cloneTitle.textContent = toolId === 'heal' ? 'Healing' : 'Clone';
      const cloneHelp = cloneSection?.querySelector('.ge-section-help');
      if (cloneHelp) {
        cloneHelp.setAttribute('aria-label', toolId === 'heal' ? 'How healing works' : 'How clone works');
        cloneHelp.title = toolId === 'heal'
          ? 'Paint over a small blemish to blend it with nearby pixels, or Alt-click (desktop) / double-tap (mobile) to sample a source first. Size / Opacity / Flow / Softness come from the Brush panel.'
          : 'Alt-click (desktop) or double-tap (mobile) somewhere on the canvas to set the sample source. Then drag elsewhere to clone those pixels onto the active layer. The source point moves with your brush so the offset stays constant. Size / Opacity / Flow / Softness come from the Brush panel.';
      }
      const cloneHintDesktop = cloneSection?.querySelector('.ge-clone-hint-desktop');
      const cloneHintMobile = cloneSection?.querySelector('.ge-clone-hint-mobile');
      if (toolId === 'heal') {
        if (cloneHintDesktop) cloneHintDesktop.textContent = 'Paint over, or Alt-click to sample';
        if (cloneHintMobile) cloneHintMobile.textContent = 'Paint over, or double-tap to sample';
      } else {
        if (cloneHintDesktop) cloneHintDesktop.textContent = 'Alt-click';
        if (cloneHintMobile) cloneHintMobile.textContent = 'Double-tap';
      }
      const eyedropperSection = document.getElementById('ge-eyedropper-section');
      if (eyedropperSection) eyedropperSection.style.display = toolId === 'eyedropper' ? '' : 'none';
      const bucketSection = document.getElementById('ge-bucket-section');
      if (bucketSection) bucketSection.style.display = toolId === 'bucket' ? '' : 'none';
      const cropSection = document.getElementById('ge-crop-section');
      if (cropSection) cropSection.style.display = toolId === 'crop' ? '' : 'none';
      const lassoSection = document.getElementById('ge-lasso-section');
      if (lassoSection) lassoSection.style.display = state.tool === 'lasso' ? '' : 'none';
      const marqueeSection = document.getElementById('ge-marquee-section');
      if (marqueeSection) marqueeSection.style.display = state.tool === 'marquee' ? '' : 'none';
      const wandSection = document.getElementById('ge-wand-section');
      if (wandSection) wandSection.style.display = state.tool === 'wand' ? '' : 'none';
      const samSection = document.getElementById('ge-sam-section');
      if (samSection) samSection.style.display = state.tool === 'sam' ? '' : 'none';
      const quickSelectSection = document.getElementById('ge-quickselect-section');
      if (quickSelectSection) quickSelectSection.style.display = state.tool === 'quickselect' ? '' : 'none';
      const objectSelectSection = document.getElementById('ge-objectselect-section');
      if (objectSelectSection) objectSelectSection.style.display = state.tool === 'objectselect' ? '' : 'none';
      const inpaintSection = document.getElementById('ge-inpaint-section');
      if (inpaintSection) {
        if (state.tool === 'inpaint') {
          if (reactivated) inpaintSection.classList.toggle('dismissed');
          else inpaintSection.classList.remove('dismissed');
          inpaintSection.style.display = inpaintSection.classList.contains('dismissed') ? 'none' : '';
          const inpaintOpen = !inpaintSection.classList.contains('dismissed');
          controls?.classList.toggle('ge-inpaint-popover-host', inpaintOpen && window.innerWidth > 820);
          if (inpaintOpen) _positionInpaintPanel(_btn);
        } else {
          controls?.classList.remove('ge-inpaint-popover-host');
          inpaintSection.classList.remove('dismissed');
          inpaintSection.style.display = 'none';
        }
      }
      // Entering inpaint mode: make sure the active parent layer has a
      // mask sub-layer, and point the global mask plumbing at it. Also
      // force the global mask-visibility flag back on — a previous
      // Generate cleared it, but on re-entry the user expects to see
      // their mask again.
      if (state.tool === 'inpaint') {
        // If the user just made a SAM/Wand selection and then moves to
        // Inpaint, do the obvious thing: bake that selection into the
        // inpaint mask. Otherwise Generate says "draw the area first"
        // even though a red selection is visible on screen.
        if (state.wandMask && state.wandLayerId) {
          _wandToMask();
        }
        // First inpaint entry per session: bump the brush size to the
        // mask-friendly default (other tools keep their own size).
        if (!state.inpaintBrushInitialised) {
          state.brushSize = _INPAINT_DEFAULT_BRUSH;
          state.inpaintBrushInitialised = true;
          const inp = document.getElementById('ge-inpaint-brush-slider');
          if (inp) {
            const pos = Math.round(Math.log(Math.max(1, state.brushSize)) / Math.log(800) * 1000);
            inp.value = String(pos);
            const lbl = document.getElementById('ge-inpaint-brush-label');
            if (lbl) lbl.textContent = `${state.brushSize}px`;
          }
        }
        // If the active parent already carries one or more masks, reuse
        // the most-recent one instead of creating a new "Mask 2" /
        // "Mask 3" every time the user re-enters inpaint.
        const parent = _activeParentLayer();
        const selectionMasks = (parent?.masks || []).filter(m => m.mode !== 'layer');
        if (selectionMasks.length) {
          const current = _getActiveMaskLayer();
          if (!current || current.mode === 'layer') {
            parent.activeMaskId = selectionMasks[selectionMasks.length - 1].id;
          }
          const m = _getActiveMaskLayer();
          if (m) { state.maskCanvas = m.canvas; state.maskCtx = m.ctx; }
        } else {
          const mask = _ensureActiveMaskLayer();
          if (mask) {
            state.maskCanvas = mask.canvas;
            state.maskCtx = mask.ctx;
            // Reflect the freshly-created mask sub-row in the panel.
            _renderLayerPanel();
          }
        }
        if (!state.maskVisible) {
          state.maskVisible = true;
          const maskBtn = document.getElementById('ge-mask-vis');
          if (maskBtn) {
            maskBtn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
            maskBtn.title = 'Hide mask';
            maskBtn.classList.add('visible');
          }
        }
      }
      const eraserSection = document.getElementById('ge-eraser-section');
      if (eraserSection) eraserSection.style.display = state.tool === 'eraser' ? '' : 'none';
      const sharpenSection = document.getElementById('ge-sharpen-section');
      if (sharpenSection) sharpenSection.style.display = state.tool === 'sharpen' ? '' : 'none';
      const rembgSection = document.getElementById('ge-rembg-section');
      if (rembgSection) {
        const show = state.tool === 'rembg';
        rembgSection.style.display = show ? '' : 'none';
        if (show) _checkRembgInstalled();
      }
      const importSection = document.getElementById('ge-import-section');
      if (importSection) importSection.style.display = state.tool === 'import' ? '' : 'none';
      const harmonizeSection = document.getElementById('ge-harmonize-section');
      if (harmonizeSection) harmonizeSection.style.display = state.tool === 'harmonize' ? '' : 'none';
      const upscaleSection = document.getElementById('ge-upscale-section');
      if (upscaleSection) upscaleSection.style.display = state.tool === 'upscale' ? '' : 'none';
      const styleSection = document.getElementById('ge-style-section');
      if (styleSection) styleSection.style.display = state.tool === 'style' ? '' : 'none';
      // Toggle cursor — hide native cursor for tools that draw via our
      // own circle overlay (brush/eraser/inpaint/lasso); for other tools
      // pick a cursor that matches the tool's affordance.
      const useCircle = ['brush', 'pixel', 'eraser', 'inpaint', 'lasso', 'clone', 'heal', 'smudge', 'dodge', 'burn', 'liquify'].includes(state.tool);
      if (state.mainCanvas) {
        // Custom SVG cursor for the Move tool — white fill with black
        // stroke so it reads on both light and dark canvases.
        const moveCursorSvg = `data:image/svg+xml;utf8,${encodeURIComponent(
          '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="white" stroke="black" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2 L9 5 H11 V11 H5 V9 L2 12 L5 15 V13 H11 V19 H9 L12 22 L15 19 H13 V13 H19 V15 L22 12 L19 9 V11 H13 V5 H15 Z"/></svg>'
        )}`;
        // Custom pipette cursor for the Eyedropper tool — a white pipette with
        // a dark outline, its tip at the hotspot, so the sampling tool reads as
        // a live dropper rather than a plain crosshair.
        const eyedropperCursorSvg = `data:image/svg+xml;utf8,${encodeURIComponent(
          '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none"><g stroke="black" stroke-width="4" opacity=".85" stroke-linecap="round" stroke-linejoin="round"><path d="m2 22 1-1h3l9-9"/><path d="M3 21v-3l9-9"/><path d="m15 6 3.4-3.4a2.1 2.1 0 1 1 3 3L18 9l.9.9a1 1 0 0 1 0 1.4l-1.6 1.6a1 1 0 0 1-1.4 0L12 8.4a1 1 0 0 1 0-1.4l1.6-1.6a1 1 0 0 1 1.4 0l.9.9Z"/></g><g stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m2 22 1-1h3l9-9"/><path d="M3 21v-3l9-9"/><path d="m15 6 3.4-3.4a2.1 2.1 0 1 1 3 3L18 9l.9.9a1 1 0 0 1 0 1.4l-1.6 1.6a1 1 0 0 1-1.4 0L12 8.4a1 1 0 0 1 0-1.4l1.6-1.6a1 1 0 0 1 1.4 0l.9.9Z"/></g></svg>'
        )}`;
        let cursor = 'crosshair';
        if (state.tool === 'move') cursor = `url("${moveCursorSvg}") 12 12, move`;
        else if (state.tool === 'eyedropper') cursor = `url("${eyedropperCursorSvg}") 2 22, crosshair`;
        else if (state.tool === 'hand') cursor = 'grab';
        else if (state.tool === 'transform') cursor = 'default';
        else if (state.tool === 'zoom') cursor = 'zoom-in';
        else if (useCircle) cursor = 'none';
        state.mainCanvas.style.cursor = cursor;
      }
      if (state.cursorEl) state.cursorEl.style.display = useCircle ? '' : 'none';
      canvasNavigation?.updateCursor();
      composite();
    },
  });
  // The topbar, the options bar and the body row live in editor/editor-chrome.js.
  const { optionsBar, editorBody } = buildEditorChrome({
    container,
    signal,
    toolbar,
    _onEditorSessionEnd,
    _schedulePersist,
  });

  // Canvas area (center)
  const canvasArea = document.createElement('div');
  canvasArea.className = 'ge-canvas-area';
  state.mainCanvas = document.createElement('canvas');
  state.mainCanvas.className = 'ge-main-canvas';
  state.mainCtx = state.mainCanvas.getContext('2d');
  // Initial cursor matches the default tool (move) so the user sees the
  // four-arrow icon as soon as the editor opens. Uses a filled white
  // arrow with black stroke for readability on light AND dark canvases.
  if (state.tool === 'move') {
    const svg = `data:image/svg+xml;utf8,${encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="white" stroke="black" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2 L9 5 H11 V11 H5 V9 L2 12 L5 15 V13 H11 V19 H9 L12 22 L15 19 H13 V13 H19 V15 L22 12 L19 9 V11 H13 V5 H15 Z"/></svg>'
    )}`;
    state.mainCanvas.style.cursor = `url("${svg}") 12 12, move`;
  } else {
    state.mainCanvas.style.cursor = 'crosshair';
  }
  canvasArea.appendChild(state.mainCanvas);
  _textEditor = createTextEditOverlay({
    state,
    onInput: (layer, value, input, frameWidth) => {
      if (!layer?.text) return;
      _rerenderTextLayer(layer, {
        ...layer.text,
        content: value,
        frameWidth: frameWidth || layer.text.frameWidth,
        autoWidth: false,
      }, false);
      _syncTextControls();
    },
    onCommit: layer => {
      if (!layer) return;
      _renderLayerPanel();
      _syncTextControls();
      _schedulePersist();
    },
    onCancel: () => undo(),
  });

  state.selectionOverlay = document.createElement('canvas');
  state.selectionOverlay.className = 'ge-selection-overlay';
  state.selectionOverlayCtx = state.selectionOverlay.getContext('2d');
  canvasArea.appendChild(state.selectionOverlay);

  // Dedicated overlay for the in-progress pen path. Drawing it on its own
  // canvas means adding/moving a point no longer re-composites the whole
  // document (which made the image visibly refresh on every click).
  state.penOverlay = document.createElement('canvas');
  state.penOverlay.className = 'ge-pen-overlay';
  state.penOverlayCtx = state.penOverlay.getContext('2d');
  canvasArea.appendChild(state.penOverlay);

  // Transform overlay — separate canvas positioned over the main canvas
  // with extra margin so the resize/rotation handles can render OUTSIDE
  // the image bounds. Sized + zoomed in sync with the main canvas via
  // _syncTransformOverlay(). The overlay is pointer-events:none so it
  // doesn't intercept clicks; hit-testing still happens in image coords.
  state.transformOverlay = document.createElement('canvas');
  state.transformOverlay.className = 'ge-transform-overlay';
  state.transformOverlayCtx = state.transformOverlay.getContext('2d');
  canvasArea.appendChild(state.transformOverlay);
  canvasArea.appendChild(_buildQuickMaskBar());
  canvasArea.appendChild(_buildAiCommandBox());
  _aiSettings = createAiSettings({ container });
  try { window.geEditorAiSettings = _aiSettings; } catch (_) {}
  // On phones the rulers eat scarce canvas width; default them off.
  // The View > Rulers toggle still re-enables them.
  try {
    if (window.matchMedia && window.matchMedia('(max-width: 700px)').matches) {
      state.rulersVisible = false;
    }
  } catch (_) {}
  _precisionGuides = createPrecisionGuides({
    canvasArea,
    composite,
    saveState: _saveState,
    schedulePersist: _schedulePersist,
  });
  // Keep the transform handles glued to the photo while the canvas-area
  // scrolls (the overlay is anchored to the canvas's live rect, so a
  // re-draw on scroll re-reads its position).
  canvasArea.addEventListener('scroll', () => {
    _syncSelectionOverlay();
    if (state.transformActive) _drawTransformHandles();
  }, { passive: true });

  // Canvas events (mouse + touch + pinch-zoom + pan) — full
  // implementation in editor/canvas-events.js.
  canvasNavigation = wireCanvasEvents({
    signal,
    canvasArea,
    beginDraw: _beginDraw,
    continueDraw: _continueDraw,
    endDraw: _endDraw,
    cancelDraw: () => {
      if (_isCursorLoupeVisible()) _setCursorLoupe(false);
      if (state.tool === 'pen') { _penTool.cancel(); return; }
      if (state.tool === 'path') { _pathTool.cancel(); return; }
      if (state.transformActive) _cancelTransform();
      else if (state.drawing) _strokeTool.cancel();
      else if (state.gradientActive) _gradientTool.cancel();
      else if (state.marqueeActive || state.selectionMoving) _marqueeTool.cancel('pointercancel');
      else if (state.lassoActive || state.lassoPoints.length) _cancelLasso();
      else if (state.cropRect || state.cropping || state.cropMoving) _cancelCrop('pointercancel');
      else if (_hasShapeDraft()) _cancelShapeDraft();
    },
    updateBrushCursor: (e) => _updateBrushCursor(e),
    updateEyedropperPreview: (e, leaving = false) => {
      if (leaving) return _eyedropperTool.clearPreview();
      if (e) _eyedropperTool.preview(e);
    },
    syncZoomControls: () => _syncZoomControls(),
    onViewportChange: () => {
      _precisionGuides?.redrawRulers();
      if (state.transformActive) _drawTransformHandles();
    },
    onTwoFingerTap: () => undo(),
    onThreeFingerTap: () => redo(),
  });

  editorBody.appendChild(canvasArea);

  // Right panel (controls + layers + resize handle) — full
  // implementation in editor/build/right-panel.js.
  const colorPanels = createColorPanels({
    state,
    canvasArea: state.container?.querySelector('.ge-canvas-area'),
    setColor: (hex) => {
      state.color = hex;
      const pick = document.querySelector('#ge-color-row .ge-color-picker');
      if (pick) { pick.value = hex; pick.dispatchEvent(new Event('input', { bubbles: true })); }
    },
    requestRender: () => composite(),
    zoomIn: () => document.getElementById('ge-zoom-in')?.click(),
    zoomOut: () => document.getElementById('ge-zoom-out')?.click(),
    zoomFit: () => document.getElementById('ge-zoom-100')?.click(),
    applyGradient: () => _applyFullGradient(),
  });
  // Let the module-level _renderLayerPanel keep these panels fresh (histogram et al).
  _setSidePanelRefresh(() => colorPanels.refresh());
  const studioPanels = createStudioPanels({
    state,
    onSelectLayer: (id) => {
      state.activeLayerId = id;
      state.selectedLayerIds = [id];
      _renderLayerPanel();
      composite();
    },
    onAddAdjustment: (type, anchor) => {
      _addAdjustmentLayer(type, anchor || document.getElementById('ge-add-fx'));
    },
    onPattern: (url, kind) => {
      state.pattern = url;
      if (uiModule?.showToast) uiModule.showToast(`Pattern "${kind}" selected`);
    },
    getTextLayer: () => _activeTextLayer(),
    updateText: (patch) => {
      const layer = _activeTextLayer();
      if (!layer) return;
      _saveState('Edit text');
      _rerenderTextLayer(layer, { ...layer.text, ...patch });
      _renderLayerPanel();
    },
    setLayerOpacity: (value) => {
      const layer = activeLayer();
      if (!layer) return;
      _saveState('Layer opacity');
      layer.opacity = value;
      composite();
      _renderLayerPanel();
    },
    requestRender: () => composite(),
  });
  const actionsPanel = createActionsPanel({
    signal,
    showToast: (message) => uiModule?.showToast?.(message),
    getLayers: () => state.layers.slice(),
    selectLayer: (id) => {
      state.activeLayerId = id;
      state.selectedLayerIds = [id];
      _renderLayerPanel();
      composite();
    },
  });
  const { rightPanel, controls, mobilePanels, layerPanel, dock } = buildRightPanel({
    signal,
    controlsHTML: _controlsHTML,
    layerPanelHTML: _layerPanelHTML,
    extraPanels: [
      { id: 'swatches', label: 'Swatches', group: 'Color', groupSize: 268, element: colorPanels.swatches },
      { id: 'gradients', label: 'Gradients', group: 'Color', element: colorPanels.gradients },
      { id: 'patterns', label: 'Patterns', group: 'Color', element: studioPanels.patterns },
      { id: 'properties', label: 'Properties', group: 'Adjustments', groupSize: 232, element: studioPanels.properties },
      { id: 'adjustments', label: 'Adjustments', group: 'Adjustments', element: studioPanels.adjustments },
      { id: 'histogram', label: 'Histogram', group: 'Adjustments', element: colorPanels.histogram },
      { id: 'info', label: 'Info', group: 'Adjustments', element: colorPanels.info },
      { id: 'channels', label: 'Channels', group: 'Panels', groupCollapsed: true, element: colorPanels.channels },
      { id: 'paths', label: 'Paths', group: 'Panels', element: studioPanels.paths },
      { id: 'character', label: 'Character', group: 'Panels', element: studioPanels.character },
      { id: 'navigator', label: 'Navigator', group: 'Panels', element: colorPanels.navigator },
      { id: 'history', label: 'History', group: 'History', groupSize: 240, element: studioPanels.history },
      { id: 'actions', label: 'Actions', group: 'History', element: actionsPanel.element },
    ],
    // "Close <section>" from a dock section's ... menu hides every panel in
    // that group (it re-collapses out of the rail); each one comes back via
    // Window > <panel>, which re-reveals the group.
    onCloseGroup: (groupName) => {
      for (const p of panelVisibility.PANELS) {
        if (p.group === groupName) panelVisibility.setVisible(p.id, false);
      }
    },
  });
  editorBody.appendChild(rightPanel);
  panelVisibility.apply();
  panelVisibility.subscribe(_invalidateCoordsCaches);
  window.gePanelVisibility = panelVisibility;
  // Remember the workspace/window layout the user last chose and restore it on
  // open, so the editor comes back the way they left it. A fresh session has no
  // stored key, so the default arrangement is left untouched. Deferred a frame
  // so the dock panels exist and the visibility tags stick. The right-panel
  // width only applies on desktop (the phone layout is a full-width sheet).
  try {
    const savedWorkspace = localStorage.getItem('ge-active-workspace');
    if (savedWorkspace) {
      const restoreWorkspace = () => _applyWorkspace(savedWorkspace, {
        dock,
        rightPanel: window.innerWidth > 700 ? rightPanel : null,
        setPanelVisible: (id, visible) => panelVisibility.setVisible(id, visible),
      });
      requestAnimationFrame(() => { try { restoreWorkspace(); panelVisibility.apply(); } catch (_) {} });
    }
  } catch (_) {}
  container.appendChild(editorBody);
  container.appendChild(_buildZoomFooter());
  // Mobile: the footer's undo/redo/history pill is lifted above the bottom
  // sheets so it stays reachable, but that made it float over the Layers
  // sheet's Blend row. Move it into the layer-sheet header (which has room on
  // the right) so it never covers a control.
  if (window.innerWidth <= 700) {
    try {
      const fh = container.querySelector('.ge-footer-history');
      const hdr = container.querySelector('.ge-layers-header');
      if (fh && hdr) hdr.appendChild(fh);
    } catch (_) {}
  }
  // Populate the docked History timeline now that the panel exists (it then
  // refreshes on every undo/redo/edit via refreshHistoryPanelIfOpen).
  try { _refreshHistoryPanelIfOpen(); } catch (_) {}
  // Fade the overflowing edge of the menu row + tool rail so the off-screen
  // File…Help menus and tools are discoverable on phones (audit #5).
  try {
    attachScrollAffordance(container.querySelector('.ge-topbar-left'), { signal });
    attachScrollAffordance(container.querySelector('.ge-toolbar-scroll'), { signal });
  } catch (_) {}
  {
    const initialStatusTool = document.getElementById('ge-status-tool');
    if (initialStatusTool) initialStatusTool.textContent = _TOOLS[state.tool]?.label || state.tool || '';
  }
  // Keep model configuration in the AI settings dialog.
  try {
    const footer = container.querySelector('.ge-editor-footer');
    if (footer) {
      const aiBtn = document.createElement('button');
      aiBtn.type = 'button';
      aiBtn.id = 'ge-ai-settings-btn';
      aiBtn.className = 'ge-setup-btn';
      aiBtn.title = 'AI settings — image edit and agent models';
      aiBtn.textContent = 'AI settings';
      aiBtn.addEventListener('click', () => _aiSettings?.open());
      footer.appendChild(aiBtn);
    }
  } catch (_) {}
  try { _initControlKit(container); } catch (_) {}
  let _lastLayoutDesktop = null;
  const _syncResponsiveLayout = (force = false) => {
    _invalidateCoordsCaches();
    const isDesktop = window.innerWidth > 700;
    if (!force && isDesktop === _lastLayoutDesktop) return;
    _lastLayoutDesktop = isDesktop;

    const footer = container.querySelector('.ge-editor-footer');
    const hdr = container.querySelector('.ge-layers-header');
    const fh = container.querySelector('.ge-footer-history');
    const fz = container.querySelector('.ge-footer-zoom');
    const setupBtn = document.getElementById('ge-setup-btn');
    const aiBtn = document.getElementById('ge-ai-settings-btn');
    const optionsBar = container.querySelector('.ge-options-bar');

    if (isDesktop) {
      // Reparent controls into optionsBar
      if (controls && optionsBar && controls.parentElement !== optionsBar) {
        optionsBar.appendChild(controls);
      }
      controls?.classList.add('ge-controls--in-options');
      controls?.classList.remove('dismissed');
      optionsBar?.classList.add('ge-options-bar--has-controls');

      // Right panel dock mode
      rightPanel?.classList.add('ge-right-panel--dock');
      if (dock?.dock) dock.dock.style.display = '';
      if (mobilePanels) mobilePanels.style.display = 'none';
      const panelsBtn = layerPanel?.querySelector('.ge-layers-panels-btn');
      if (panelsBtn) panelsBtn.style.display = 'none';

      // Clear mobile footer docking on desktop
      if (fh && footer && fh.parentElement !== footer) {
        footer.insertBefore(fh, footer.firstChild);
      }
      _placeMobileFooter();
    } else {
      // Reparent controls into editor container (mobile sheet)
      if (controls && controls.parentElement !== container) {
        container.appendChild(controls);
      }
      controls?.classList.remove('ge-controls--in-options');
      optionsBar?.classList.remove('ge-options-bar--has-controls');

      // Right panel mobile sheet mode
      rightPanel?.classList.remove('ge-right-panel--dock');
      if (dock?.dock) dock.dock.style.display = 'none';
      if (mobilePanels) mobilePanels.style.display = '';
      const panelsBtn = layerPanel?.querySelector('.ge-layers-panels-btn');
      if (panelsBtn) panelsBtn.style.display = '';

      if (fh && hdr && fh.parentElement !== hdr) {
        hdr.appendChild(fh);
      }
      // Dock footer flush to sheet on mobile
      _placeMobileFooter();
    }
  };

  _syncResponsiveLayout(true);
  try {
    const _mobileMql = window.matchMedia('(max-width: 700px)');
    _mobileMql.addEventListener('change', () => _syncResponsiveLayout(true), { signal });
  } catch (_) {}
  window.addEventListener('resize', () => _syncResponsiveLayout(false), { passive: true, signal });

  // Crop options: aspect-ratio presets (Free / Original / 1:1 / 4:5 / 16:9).
  // Choosing one locks new crop drags to the ratio and refits an existing
  // crop rect (centred, clamped to the canvas). Wired after the controls
  // panel has been relocated into the options bar so the row is mounted.
  try {
    const presetRow = document.getElementById('ge-crop-presets');
    if (presetRow) {
      const ratioFor = (preset) => {
        if (preset === 'original') {
          return state.imgWidth && state.imgHeight ? state.imgWidth / state.imgHeight : null;
        }
        const m = /^(\d+):(\d+)$/.exec(preset || '');
        return m ? Number(m[1]) / Number(m[2]) : null;
      };
      const applyCropPreset = (preset) => {
        state.cropAspectPreset = preset;
        presetRow.querySelectorAll('.ge-crop-preset').forEach((b) => {
          b.classList.toggle('active', b.dataset.cropPreset === preset);
        });
        const ratio = ratioFor(preset);
        if (ratio && state.mainCanvas) {
          const cw = state.mainCanvas.width;
          const ch = state.mainCanvas.height;
          // No crop rect yet (the user picked a ratio before dragging): start
          // from a centred rect that already matches the requested ratio.
          let rect = state.cropRect;
          if (!(rect && rect.w > 5 && rect.h > 5)) {
            let w = cw;
            let h = w / ratio;
            if (h > ch) { h = ch; w = h * ratio; }
            rect = { x: (cw - w) / 2, y: (ch - h) / 2, w, h };
          }
          const cx = rect.x + rect.w / 2;
          const cy = rect.y + rect.h / 2;
          let w = rect.w;
          let h = w / ratio;
          if (h > ch) { h = ch; w = h * ratio; }
          if (w > cw) { w = cw; h = w / ratio; }
          state.cropRect = {
            x: Math.max(0, Math.min(cx - w / 2, cw - w)),
            y: Math.max(0, Math.min(cy - h / 2, ch - h)),
            w,
            h,
          };
          state.cropStart = { x: state.cropRect.x, y: state.cropRect.y };
          state.cropEnd = { x: state.cropRect.x + w, y: state.cropRect.y + h };
          composite();
          _showCropApply();
        }
      };
      presetRow.addEventListener('click', (e) => {
        const btn = e.target.closest('.ge-crop-preset');
        if (btn) {
          const customRatioInput = document.getElementById('ge-crop-custom-ratio');
          if (customRatioInput) customRatioInput.value = '';
          applyCropPreset(btn.dataset.cropPreset);
        }
      });
      // Free-form ratio: type e.g. "3:2", "21:9" or "5x4" and press Enter.
      const customRatioInput = document.getElementById('ge-crop-custom-ratio');
      if (customRatioInput) {
        const applyCustomRatio = () => {
          const m = /^(\d+)\s*[:xX/]\s*(\d+)$/.exec((customRatioInput.value || '').trim());
          if (!m) return;
          const w = Number(m[1]);
          const h = Number(m[2]);
          if (!(w > 0) || !(h > 0)) return;
          applyCropPreset(`${w}:${h}`);
        };
        customRatioInput.addEventListener('change', applyCustomRatio);
        customRatioInput.addEventListener('keydown', (e) => {
          if (e.key === 'Enter') { e.preventDefault(); applyCustomRatio(); }
        });
      }
    }
  } catch (_) {}
  // Photoshop keeps the layer transform (X/Y/W/H) in the Properties panel,
  // not the tool options bar. Move the geometry block there so the options
  // bar stays a single thin row.
  {
    const geometrySection = controls.querySelector('#ge-layer-geometry-section');
    const propsPanel = studioPanels?.properties;
    if (geometrySection && propsPanel?.appendChild) {
      propsPanel.insertBefore(geometrySection, propsPanel.firstChild);
      geometrySection.style.display = '';
    }
  }
  _renderOptionsBar(optionsBar, state.tool);
  _wireInpaintPopoverWindow();

  // Slider UX (expand-while-using, floating bubble, click-to-type) —
  // full implementation in editor/slider-ux.js.
  wireSliderUx({ registerDocClickAway: _registerDocClickAway, signal });

  // Shortcuts cheatsheet popover — full implementation in
  // editor/shortcuts-popover.js. (Dead `_makeShortcutsDraggable`
  // helper for the old centered-modal version was dropped.)
  const _shortcutsPopover = createShortcutsPopover();
  const _toggleShortcuts = _shortcutsPopover.toggleShortcuts;
  document.getElementById('ge-shortcuts-btn')?.addEventListener('click', () => _toggleShortcuts());

  // Dismiss-listeners for the inpaint popup are attached lazily by
  // _showInpaintPrompt() and removed by _dismissInpaintPrompt(), so the
  // active-edit path doesn't pay for them on every event. (Listening on
  // mousedown/wheel/touchstart/input/change at capture phase, even with
  // a fast `closest()` check, added up to noticeable lag during heavy
  // brush use.)

  // Wire up controls
  {
    const fgSwatch = document.getElementById('ge-fg-color');
    const bgSwatch = document.getElementById('ge-bg-color');
    const mainPicker = controls.querySelector('.ge-color-picker');
    const _syncMainPicker = (hex) => { if (mainPicker) mainPicker.value = hex; };
    const _syncFgSwatch = (hex) => { if (fgSwatch) fgSwatch.value = hex; };
    // The strip's Color swatch and the sidebar foreground swatch are the
    // same "current colour" — keep them mirrored in both directions.
    mainPicker?.addEventListener('input', (e) => {
      state.color = e.target.value;
      _syncFgSwatch(e.target.value);
    });
    // Left-rail foreground/background color swatches (Photoshop-style).
    // The foreground swatch mirrors `state.color`; the swap button flips
    // the two swatches and keeps the main color picker in sync.
    if (fgSwatch) {
      fgSwatch.value = state.color || '#000000';
      _syncMainPicker(fgSwatch.value);
      fgSwatch.addEventListener('input', (e) => {
        state.color = e.target.value;
        _syncMainPicker(e.target.value);
      });
      try { attachColorPicker(fgSwatch); } catch (_) {}
    }
    if (bgSwatch) { try { attachColorPicker(bgSwatch); } catch (_) {} }
    const _swapColors = () => {
      if (!fgSwatch || !bgSwatch) return;
      const tmp = fgSwatch.value;
      fgSwatch.value = bgSwatch.value;
      bgSwatch.value = tmp;
      state.color = fgSwatch.value;
      _syncMainPicker(fgSwatch.value);
    };
    document.getElementById('ge-swap-colors')?.addEventListener('click', _swapColors);
    window.geSwapColors = _swapColors;
    // Photoshop 'D': reset to the default black foreground / white background.
    window.geResetColors = () => {
      if (fgSwatch) fgSwatch.value = '#000000';
      if (bgSwatch) bgSwatch.value = '#ffffff';
      state.color = '#000000';
      _syncMainPicker('#000000');
    };
  }
  // Swap the editor's native color inputs for the in-house HSV picker
  // we built in the theme system — eyedropper, suggestions, recents,
  // no native OS dialog. Each picker keeps its existing `input` event
  // wiring so callers just keep reading `e.target.value`.
  controls.querySelectorAll('.ge-color-picker').forEach(attachColorPicker);
  const gradientStart = controls.querySelector('#ge-gradient-start');
  const gradientEnd = controls.querySelector('#ge-gradient-end');
  const gradientMid = controls.querySelector('#ge-gradient-mid');
  const gradientMidEnabled = controls.querySelector('#ge-gradient-mid-enabled');
  const gradientMidPosition = controls.querySelector('#ge-gradient-mid-position');
  const gradientExtraStops = controls.querySelector('#ge-gradient-extra-stops');
  const gradientEndAlpha = controls.querySelector('#ge-gradient-end-alpha');
  const gradientOpacity = controls.querySelector('#ge-gradient-opacity');
  const gradientType = controls.querySelector('#ge-gradient-type');
  gradientType?.addEventListener('change', e => { state.gradientType = e.target.value; });
  if (gradientType) gradientType.value = state.gradientType || 'linear-gradient';
  gradientStart?.addEventListener('input', e => { state.gradientStart = e.target.value; });
  gradientEnd?.addEventListener('input', e => { state.gradientEnd = e.target.value; });
  gradientMid?.addEventListener('input', e => { state.gradientMid = e.target.value; });
  gradientMidEnabled?.addEventListener('change', e => {
    state.gradientMidEnabled = e.target.checked;
    if (gradientMid) gradientMid.disabled = !state.gradientMidEnabled;
    if (gradientMidPosition) gradientMidPosition.disabled = !state.gradientMidEnabled;
  });
  gradientMidPosition?.addEventListener('input', e => {
    state.gradientMidPosition = Number(e.target.value);
    const label = controls.querySelector('#ge-gradient-mid-position-label');
    if (label) label.textContent = `${state.gradientMidPosition}%`;
  });
  if (gradientMid) gradientMid.value = state.gradientMid;
  if (gradientMidEnabled) gradientMidEnabled.checked = state.gradientMidEnabled;
  if (gradientMidPosition) gradientMidPosition.value = String(state.gradientMidPosition);
  if (gradientMid) gradientMid.disabled = !state.gradientMidEnabled;
  if (gradientMidPosition) gradientMidPosition.disabled = !state.gradientMidEnabled;
  const gradientMidPositionLabel = controls.querySelector('#ge-gradient-mid-position-label');
  if (gradientMidPositionLabel) gradientMidPositionLabel.textContent = `${state.gradientMidPosition}%`;
  const readGradientExtraStops = () => [...(gradientExtraStops?.querySelectorAll('[data-gradient-extra-stop]') || [])].map(row => ({
    color: row.querySelector('[data-gradient-stop-color]')?.value || '#808080',
    position: Number(row.querySelector('[data-gradient-stop-position]')?.value) || 50,
  }));
  const renderGradientExtraStops = () => {
    if (!gradientExtraStops) return;
    const stops = state.gradientStops?.length ? state.gradientStops : readGradientExtraStops();
    gradientExtraStops.innerHTML = stops.map((stop, index) => `
      <div class="ge-gradient-extra-stop" data-gradient-extra-stop>
        <label class="ge-text-field"><span>Stop ${index + 1}</span><input type="color" class="ge-color-picker" data-gradient-stop-color value="${String(stop.color).replace(/"/g, '&quot;')}" /></label>
        <label class="ge-text-field"><span>Position</span><input type="number" min="1" max="99" step="1" data-gradient-stop-position value="${Math.max(1, Math.min(99, stop.position))}" /></label>
        <button type="button" class="ge-btn ge-btn-sm ge-gradient-stop-remove" data-gradient-stop-remove title="Remove gradient stop" aria-label="Remove gradient stop">×</button>
      </div>`).join('');
    gradientExtraStops.querySelectorAll('.ge-color-picker').forEach(attachColorPicker);
  };
  if (gradientExtraStops && state.gradientStops?.length) renderGradientExtraStops();
  controls.querySelector('#ge-gradient-add-stop')?.addEventListener('click', () => {
    const stops = [
      { position: 0 },
      ...(gradientMidEnabled?.checked ? [{ position: Number(gradientMidPosition?.value) || 50 }] : []),
      ...readGradientExtraStops(),
      { position: 100 },
    ].sort((a, b) => a.position - b.position);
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
    state.gradientStops = [...readGradientExtraStops(), { position, color: '#808080' }];
    renderGradientExtraStops();
  });
  gradientExtraStops?.addEventListener('click', event => {
    const remove = event.target.closest('[data-gradient-stop-remove]');
    if (!remove) return;
    const row = remove.closest('[data-gradient-extra-stop]');
    const rows = [...gradientExtraStops.querySelectorAll('[data-gradient-extra-stop]')];
    const index = rows.indexOf(row);
    if (index < 0) return;
    const next = readGradientExtraStops();
    _saveState('Remove gradient stop');
    next.splice(index, 1);
    state.gradientStops = next;
    renderGradientExtraStops();
  });
  gradientExtraStops?.addEventListener('focusin', event => {
    if (event.target.matches('[data-gradient-stop-color], [data-gradient-stop-position]')) event.target.dataset.geHistorySaved = 'false';
  });
  gradientExtraStops?.addEventListener('input', event => {
    if (!event.target.matches('[data-gradient-stop-color], [data-gradient-stop-position]')) return;
    if (event.target.dataset.geHistorySaved !== 'true') {
      _saveState('Edit gradient stop');
      event.target.dataset.geHistorySaved = 'true';
    }
    state.gradientStops = readGradientExtraStops();
  });
  gradientEndAlpha?.addEventListener('input', e => {
    state.gradientEndAlpha = Number(e.target.value);
    const label = controls.querySelector('#ge-gradient-end-alpha-label');
    if (label) label.textContent = `${state.gradientEndAlpha}%`;
  });
  gradientOpacity?.addEventListener('input', e => {
    state.gradientOpacity = Number(e.target.value);
    const label = controls.querySelector('#ge-gradient-opacity-label');
    if (label) label.textContent = `${state.gradientOpacity}%`;
  });
  controls.querySelector('#ge-clone-source-clear')?.addEventListener('click', event => {
    event.preventDefault();
    event.stopPropagation();
    state.cloneSourceX = null;
    state.cloneSourceY = null;
    state.cloneSourceLayerId = null;
    state.cloneSourceSnapshot = null;
    state.cloneSourceOffsetX = 0;
    state.cloneSourceOffsetY = 0;
    _syncCloneSourceUi();
    uiModule?.showToast?.('Sampled source cleared');
  });
  const cloneSampleMode = controls.querySelector('#ge-clone-sample-mode');
  if (cloneSampleMode) {
    cloneSampleMode.value = state.cloneSampleMode || 'active-layer';
    cloneSampleMode.addEventListener('change', event => {
      state.cloneSampleMode = event.target.value === 'composite' ? 'composite' : 'active-layer';
      state.cloneSourceX = null;
      state.cloneSourceY = null;
      state.cloneSourceLayerId = null;
      state.cloneSourceSnapshot = null;
      state.cloneSourceOffsetX = 0;
      state.cloneSourceOffsetY = 0;
      _syncCloneSourceUi();
      uiModule?.showToast?.('Sample source cleared');
    });
  }
  _syncCloneSourceUi();
  _wireTextControls(controls);
  _wireShapeControls(controls);
  _layerGeometry.wire(document);
  controls.querySelectorAll('.ge-color-picker').forEach(el => {
    // Set the initial swatch background so it reflects the starting value.
    el.value = el.value;
  });
  // Hide brush controls initially (default tool is Move)
  const initBrushCtrl = document.getElementById('ge-brush-controls');
  if (initBrushCtrl) initBrushCtrl.style.display = 'none';
  const initGradientCtrl = document.getElementById('ge-gradient-section');
  if (initGradientCtrl) initGradientCtrl.style.display = 'none';
  // Brush-size slider is exponential — slider position 0..1000 maps to
  // brush size 1..800 via Math.pow(800, pos/1000). This gives fine
  // control at small sizes (where precision matters most) and bigger
  // jumps at the high end (where +/-50 px is barely visible anyway).
  // We expose two sliders (global brush-controls + inpaint section) and
  // keep them in sync via _brushSizeSync.
  function _brushSizeSync(source) {
    const globalLabel = controls.querySelector('.ge-size-label');
    const globalInput = controls.querySelector('.ge-size-slider');
    const inpaintLabel = document.getElementById('ge-inpaint-brush-label');
    const inpaintInput = document.getElementById('ge-inpaint-brush-slider');
    const pos = Math.round(Math.log(Math.max(1, state.brushSize)) / Math.log(800) * 1000);
    if (globalLabel) globalLabel.textContent = state.brushSize + 'px';
    if (inpaintLabel) inpaintLabel.textContent = state.brushSize + 'px';
    if (globalInput && source !== globalInput) globalInput.value = String(pos);
    if (inpaintInput && source !== inpaintInput) inpaintInput.value = String(pos);
    const cursorX = Number(state.cursorEl?.dataset.clientX);
    const cursorY = Number(state.cursorEl?.dataset.clientY);
    if (state.cursorEl && state.cursorEl.style.display !== 'none'
      && Number.isFinite(cursorX) && Number.isFinite(cursorY)) {
      _updateBrushCursor({ clientX: cursorX, clientY: cursorY });
    }
  }
  function _wireBrushSlider(el) {
    if (!el) return;
    el.addEventListener('input', (e) => {
      const pos = parseInt(e.target.value, 10);
      state.brushSize = Math.max(1, Math.round(Math.pow(800, pos / 1000)));
      _brushSizeSync(e.target);
      composite();
    });
  }
  _wireBrushSlider(controls.querySelector('.ge-size-slider'));
  _wireBrushSlider(document.getElementById('ge-inpaint-brush-slider'));
  // Topbar wiring (undo/redo/history, Save dropdown, zoom buttons,
  // Export/Download/Project, Edge popup, cross-dropdown coordination) —
  // full implementation in editor/wire-topbar.js.
  wireTopbar({
    signal,
    undo, redo,
    toggleHistoryPanel: _toggleHistoryPanel,
    toggleCompare: _toggleCompare,
    fitZoom: () => _fitZoom(),
    applyZoom: () => _applyZoom(),
    exportToGallery, downloadPNG, exportPNGFile,
    saveProject: () => _saveProject(),
    loadProjectPrompt: () => _loadProjectPrompt(),
    activeLayer,
    saveState: _saveState,
    applyEdgeFeather: _applyEdgeFeather,
    composite,
    registerDocClickAway: _registerDocClickAway,
    uiModule,
  });
  wireViewMenu({
    closeOtherTopbarMenus: _closeOtherTopbarMenus,
    registerDocClickAway: _registerDocClickAway,
    precisionGuides: _precisionGuides,
    composite,
    schedulePersist: _schedulePersist,
  });
  // Fill — visible only when a selection or active mask exists. Pours
  // the current colour into whichever target is live:
  //   - active mask sub-layer → fills the layer's pixels clipped by
  //     the mask (uses mask alpha as a stencil).
  //   - lasso closed → fills the polygon area on the active layer.
  //   - wand selection → fills the wand mask area on the active layer.
  // Fill — invoked from the Image menu's "Fill selection / mask" item.
  // Pours the current colour into whichever target is live:
  //   - active mask sub-layer → fills the layer's pixels clipped by
  //     the mask (uses mask alpha as a stencil).
  //   - lasso closed → fills the polygon area on the active layer.
  //   - wand selection → fills the wand mask area on the active layer.
  async function _doFillSelection() {
    const selection = _selectionMaskAsDocument({ materializeLasso: true });
    const layer = await _preparePixelTarget('filling pixels');
    if (!layer) return;
    const off = layer.offset;
    const w = layer.canvas.width;
    const h = layer.canvas.height;
    const stencil = document.createElement('canvas');
    stencil.width = w; stencil.height = h;
    const sctx = stencil.getContext('2d');
    if (selection) {
      sctx.drawImage(_selectionMaskForLayer(
        selection,
        'document',
        off,
        w,
        h,
      ), 0, 0);
    } else {
      sctx.fillStyle = '#fff';
      sctx.fillRect(0, 0, w, h);
    }
    _saveState(selection ? 'Fill selection' : 'Fill layer');
    sctx.globalCompositeOperation = 'source-in';
    sctx.fillStyle = state.color;
    sctx.fillRect(0, 0, w, h);
    sctx.globalCompositeOperation = 'source-over';
    layer.ctx.save();
    if (!layer.mask && _isLayerTransparencyLocked(state, layer.parent)) layer.ctx.globalCompositeOperation = 'source-atop';
    layer.ctx.drawImage(stencil, 0, 0);
    layer.ctx.restore();
    composite();
    _renderLayerPanel();
    if (uiModule) uiModule.showToast('Filled');
    _schedulePersist();
  }
  document.getElementById('ge-layer-fill')?.addEventListener('click', () => _doFillSelection());
  document.getElementById('ge-pen-commit')?.addEventListener('click', () => _penTool.commit());
  document.getElementById('ge-pen-cancel')?.addEventListener('click', () => _penTool.cancel());

  // Text/Shape "More" menus: the strip only shows the primary fields, so the
  // rare rows live in a popover that never changes the bar height.
  [
    ['ge-text-more-toggle', 'ge-text-more'],
    ['ge-shape-more-toggle', 'ge-shape-more'],
  ].forEach(([btnId, menuId]) => {
    const btn = document.getElementById(btnId);
    const menu = document.getElementById(menuId);
    if (!btn || !menu) return;
    const close = () => {
      menu.hidden = true;
      btn.setAttribute('aria-expanded', 'false');
      btn.classList.remove('active');
    };
    btn.addEventListener('click', (event) => {
      event.stopPropagation();
      const open = menu.hidden;
      menu.hidden = !open;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      btn.classList.toggle('active', open);
    });
    document.addEventListener('pointerdown', (event) => {
      if (menu.hidden || !menu.isConnected) return;
      if (menu.contains(event.target) || btn.contains(event.target)) return;
      close();
    }, { signal });
    // Escape is owned by the Gallery's earliest capture listener, which
    // delegates to window.__galleryEditorHandleEscape; that handler closes an
    // open options "More" panel (see below) before anything else.
  });

  // Liquify: mode + dab size/strength live in state; the sliders in the tool
  // section mirror it (the options bar copies the same elements).
  const _liquifyMode = document.getElementById('ge-liquify-mode');
  const _liquifySize = document.getElementById('ge-liquify-size');
  const _liquifyStrength = document.getElementById('ge-liquify-strength');
  if (_liquifyMode) {
    _liquifyMode.value = state.liquifyMode || 'push';
    _liquifyMode.addEventListener('change', () => { state.liquifyMode = _liquifyMode.value; });
  }
  if (_liquifySize) {
    const sync = () => {
      state.liquifySize = Math.max(4, Number(_liquifySize.value) || 120);
      const out = document.getElementById('ge-liquify-size-label');
      if (out) out.textContent = Math.round(state.liquifySize) + 'px';
    };
    _liquifySize.value = String(state.liquifySize || 120);
    _liquifySize.addEventListener('input', sync);
    sync();
  }
  if (_liquifyStrength) {
    const sync = () => {
      state.liquifyStrength = Math.max(1, Math.min(100, Number(_liquifyStrength.value) || 50));
      const out = document.getElementById('ge-liquify-strength-label');
      if (out) out.textContent = Math.round(state.liquifyStrength) + '%';
    };
    _liquifyStrength.value = String(state.liquifyStrength || 50);
    _liquifyStrength.addEventListener('input', sync);
    sync();
  }

  // AI model selectors (Gen, Inpaint, per-tool) — full
  // implementation in editor/ai-models.js.
  wireAIModelSelectors({
    container,
    apiBase: API_BASE,
    openCookbookForImg2img: () => _openCookbookForImg2img(),
  });

  document.getElementById('ge-save').addEventListener('click', async () => {
    if (!state.imageId) {
      await exportToGallery();
      return;
    }
    const endBusy = _saveButtonBusy('Saving…');
    let blob = null;
    let savedOk = false;
    const t0 = performance.now();
    try {
      // Encode directly from the flattened canvas via toBlob() to avoid
      // the dataURL round-trip (which doubles peak memory). Pick JPEG for
      // photo sources so 24MP uploads don't balloon to 200MB+ PNG —
      // critical when the editor is accessed over Tailscale Funnel etc.
      const flat = flatten();
      const ext = (state.originalExt || 'png').toLowerCase();
      const isJpeg = ext === 'jpg' || ext === 'jpeg';
      const mime = isJpeg ? 'image/jpeg' : 'image/png';
      const quality = isJpeg ? 0.92 : undefined;
      blob = await new Promise((resolve, reject) => {
        flat.toBlob(b => b ? resolve(b) : reject(new Error('Canvas encode failed')), mime, quality);
      });
      const fd = new FormData();
      fd.append('image', blob, `edited.${isJpeg ? 'jpg' : 'png'}`);
      const resp = await fetch(`${API_BASE}/api/gallery/${state.imageId}/replace`, {
        method: 'POST',
        credentials: 'same-origin',
        body: fd,
      });
      if (!resp.ok) {
        let detail = '';
        try { const j = await resp.json(); detail = j.detail || j.error || ''; } catch {}
        throw new Error(`HTTP ${resp.status}${detail ? `: ${detail}` : ''}`);
      }
      const totalMs = Math.round(performance.now() - t0);
      if (uiModule) uiModule.showToast(`Saved over original (${(blob.size / 1024 / 1024).toFixed(1)}MB · ${(totalMs / 1000).toFixed(1)}s)`, 4000);
      window.dispatchEvent(new CustomEvent('gallery-refresh'));
      savedOk = true;
    } catch (e) {
      console.error('[save] error:', e);
      const sizeMB = blob ? ` (${(blob.size / 1024 / 1024).toFixed(1)}MB)` : '';
      let msg = e?.message || 'unknown';
      if (e?.name === 'TypeError' || /fetch|network|load failed/i.test(msg)) {
        msg = `network dropped${sizeMB} — try "Save as copy" or check connection`;
      } else {
        msg += sizeMB;
      }
      if (uiModule) uiModule.showToast('Failed to save: ' + msg, 6000);
    } finally {
      endBusy();
      if (savedOk) {
        _setDraftStatus('Saved', 'saved');
        _flashSaveButtonOk();
      } else {
        _setDraftStatus('Save failed', 'error');
      }
    }
  });

  // Topbar overflow + canvas-size badge — full implementation in
  // editor/wire-topbar-overflow.js.
  wireTopbarOverflow({ container, registerDocClickAway: _registerDocClickAway, signal });

  // Topbar dropdown menus (Image, Filter, Resize) + the resize-canvas
  // helpers — full implementation in editor/wire-topbar-menus.js. The
  // returned `_resizeCustomPrompt` is consumed by the keyboard
  // shortcuts module (Ctrl+Shift+T).
  const { resizeCustomPrompt: _resizeCustomPrompt, renderSelectionMenu } = wireTopbarMenus({
    closeOtherTopbarMenus: _closeOtherTopbarMenus,
    registerDocClickAway: _registerDocClickAway,
    saveState: _saveState,
    composite,
    fitZoom: () => _fitZoom(),
    renderLayerPanel: () => _renderLayerPanel(),
    promptCanvasSize: (opts) => _promptCanvasSize(opts),
    doFillSelection: () => _doFillSelection(),
    rotateAllLayers: (deg) => _rotateAllLayers(deg),
    rotateAllLayersArbitrary: (deg) => _rotateAllLayersArbitrary(deg),
    openPerspectiveCrop: () => _openPerspectiveCrop(),
    flipAllLayers: (axis) => _flipAllLayers(axis),
    rotateActiveLayer: (deg) => _rotateActiveLayer(deg),
    flipActiveLayer: (axis) => _flipActiveLayer(axis),
    applyGaussianBlur: () => _applyGaussianBlur(),
    applyDehaze: () => _applyDehaze(),
    applyZoomBlur: () => _applyZoomBlur(),
    applyMotionBlur: () => _applyMotionBlur(),
    applyNoise: () => _applyNoise(),
    applyDespeckle: () => _applyDespeckle(),
    applyPixelate: () => _applyPixelate(),
    applyCrystallize: () => _applyCrystallize(),
    applyEmboss: () => _applyEmboss(),
    applyFindEdges: () => _applyFindEdges(),
    applyGlowingEdges: () => _applyGlowingEdges(),
    applyOffset: () => _applyOffset(),
    applyBoxBlur: () => _applyBoxBlur(),
    applySurfaceBlur: () => _applySurfaceBlur(),
    applyCustom: () => _applyCustom(),
    applyMaximum: () => _applyMaximum(),
    applyMinimum: () => _applyMinimum(),
    applyMedian: () => _applyMedian(),
    applyPolarCoordinates: () => _applyPolarCoordinates(),
    applyDifferenceClouds: () => _applyDifferenceClouds(),
    applyLensFlare: () => _applyLensFlare(),
    applyFibers: () => _applyFibers(),
    applyOilPaint: () => _applyOilPaint(),
    applyLensCorrection: () => _applyLensCorrection(),
    applyReplaceColor: () => _applyReplaceColor(),
    applyDiffuse: () => _applyDiffuse(),
    applyOceanRipple: () => _applyOceanRipple(),
    applyGlass: () => _applyGlass(),
    applyMosaicTiles: () => _applyMosaicTiles(),
    applyWind: () => _applyWind(),
    applyTraceContour: () => _applyTraceContour(),
    applyHalftonePattern: () => _applyHalftonePattern(),
    applyReticulation: () => _applyReticulation(),
    applyShear: () => _applyShear(),
    applyNotePaper: () => _applyNotePaper(),
    applyCharcoal: () => _applyCharcoal(),
    applyChalkCharcoal: () => _applyChalkCharcoal(),
    applyGraphicPen: () => _applyGraphicPen(),
    applyPhotocopy: () => _applyPhotocopy(),
    applyWaterPaper: () => _applyWaterPaper(),
    applySharpenMore: () => _applySharpenMore(),
    applyPosterEdges: () => _applyPosterEdges(),
    applyCutout: () => _applyCutout(),
    applyInkOutlines: () => _applyInkOutlines(),
    applyStainedGlass: () => _applyStainedGlass(),
    applyGrain: () => _applyGrain(),
    applyTexturizer: () => _applyTexturizer(),
    applyPatchwork: () => _applyPatchwork(),
    applyCraquelure: () => _applyCraquelure(),
    applyCrosshatch: () => _applyCrosshatch(),
    applySolarize: () => _applySolarize(),
    applyTwirl: () => _applyTwirl(),
    applyPinch: () => _applyPinch(),
    applySpherize: () => _applySpherize(),
    applyRipple: () => _applyRipple(),
    applyClouds: () => _applyClouds(),
    applySharpen: () => _applySharpen(),
    applySharpenEdges: () => _applySharpenEdges(),
    applyUnsharpMask: () => _applyUnsharpMask(),
    addRetainedGaussianBlur: (presetName) => _addRetainedGaussianBlur(presetName),
    addRetainedEffect: (type, presetName) => _addRetainedEffect(type, presetName),
    selectAll: _selectAllSelection,
    deselectSelection: () => _deselectSelection(),
    reselectSelection: _reselectSelection,
    invertSelection: _invertSelection,
    transformSelection: _startSelectionTransform,
    refineSelection: _refineSelection,
    colorRange: _colorRangeSelection,
    selectAndMask: _selectAndMask,
    setColorMode: (mode) => _setColorMode(mode),
    saveNamedSelection: _saveNamedSelection,
    loadNamedSelection: _loadNamedSelection,
    deleteNamedSelection: _deleteNamedSelection,
    uiModule,
  });
  _renderSavedSelectionsMenu = renderSelectionMenu;

  // Combine the selected shape layers with a boolean op (unite /
  // subtract / intersect / exclude), rasterizing the result into the
  // bottom-most selected layer.
  function _combineSelectedShapes(op) {
    const ids = Array.isArray(state.selectedLayerIds) ? state.selectedLayerIds : [];
    const layers = ids.map((id) => state.layers.find((layer) => layer.id === id)).filter(Boolean);
    if (layers.length < 2) {
      uiModule?.showToast?.('Select two or more layers to combine.');
      return;
    }
    const order = new Map(state.layers.map((layer, index) => [layer.id, index]));
    layers.sort((a, b) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0));
    const offsets = layers.map((layer) => state.layerOffsets.get(layer.id) || { x: 0, y: 0 });
    const result = _combineLayers(layers, op, { width: state.imgWidth, height: state.imgHeight, offsets });
    if (!result) return;
    const base = layers[0];
    base.kind = 'raster';
    base.text = null;
    base.shape = null;
    base.canvas.width = state.imgWidth;
    base.canvas.height = state.imgHeight;
    base.ctx = base.canvas.getContext('2d');
    base.ctx.clearRect(0, 0, base.canvas.width, base.canvas.height);
    base.ctx.drawImage(result, 0, 0);
    state.layerOffsets.set(base.id, { x: 0, y: 0 });
    const remove = new Set(layers.slice(1).map((layer) => layer.id));
    state.layers = state.layers.filter((layer) => !remove.has(layer.id));
    if (state.layers[0]?.id !== base.id) {
      state.layers = [base, ...state.layers.filter((layer) => layer.id !== base.id)];
    }
    state.selectedLayerIds = [base.id];
    state.activeLayerId = base.id;
    _saveState('Combine shapes');
    composite();
    _renderLayerPanel();
    uiModule?.showToast?.(`Shapes combined (${op}).`);
  }

  // Reflect "shown" state as a checkmark on the Window dropdown rows, using the
  // same `.active` + `ge-view-check` glyph the View menu uses. Kept here (not in
  // wire-extra-menus) so that file stays a state-free delegator.
  function _syncWindowMenuChecks(menu) {
    if (!menu) return;
    let activeWorkspace = 'essentials';
    try { activeWorkspace = localStorage.getItem('ge-active-workspace') || 'essentials'; } catch {}
    menu.querySelectorAll('[data-window-action]').forEach((item) => {
      const action = item.dataset.windowAction;
      let on = false;
      if (action.startsWith('workspace-')) on = action.slice('workspace-'.length) === activeWorkspace;
      else if (action === 'history') on = !!state.historyPanelEl;
      else if (action === 'shortcuts') on = !!_shortcutsPopover?.isOpen?.();
      else if (action === 'quick-edit') {
        const wrap = document.getElementById('ge-ai-command');
        on = !!wrap && !wrap.classList.contains('ge-ai-command-collapsed');
      }
      else if (panelVisibility.PANEL_IDS.includes(action)) on = panelVisibility.isVisible(action);
      item.classList.toggle('active', on);
      item.setAttribute('aria-checked', on ? 'true' : 'false');
    });
  }

  // "Save Current" workspace: snapshot the current panel visibility, active
  // dock tab and right-panel width into a custom slot the Workspace flyout can
  // re-apply (the restore-on-open path reads it too).
  const _saveCurrentWorkspace = () => {
    const panels = panelVisibility.PANEL_IDS.filter((id) => panelVisibility.isVisible(id));
    const activeTab = state.container?.querySelector?.('.ge-dock-tab.active')?.dataset?.panel || 'layers';
    let width = 300;
    const w = rightPanel ? parseFloat(rightPanel.style.width) : NaN;
    if (Number.isFinite(w)) width = Math.round(w);
    try {
      localStorage.setItem('ge-workspace-custom', JSON.stringify({ label: 'Custom', tab: activeTab, width, panels }));
      localStorage.setItem('ge-active-workspace', 'custom');
    } catch { /* storage unavailable */ }
    uiModule?.showToast?.('Workspace saved as Custom');
  };

  wireExtraMenus({
    closeOtherTopbarMenus: _closeOtherTopbarMenus,
    registerDocClickAway: _registerDocClickAway,
    dock,
    combineShapes: (op) => _combineSelectedShapes(op),
    exportLayeredPsd: () => _exportLayeredPsd(),
    uiModule,
    workspace: (name) => _applyWorkspace(name, { dock, rightPanel, setPanelVisible: (id, visible) => panelVisibility.setVisible(id, visible) }),
    saveWorkspace: _saveCurrentWorkspace,
    syncWindowChecks: _syncWindowMenuChecks,
    togglePanel: (id) => panelVisibility.toggle(id),
    // Window > Quick Edit mirrors the bar's own collapse control: unchecking
    // hides the prompt, checking it brings the input back.
    toggleQuickEdit: () => {
      const wrap = document.getElementById('ge-ai-command');
      if (!wrap) return;
      const collapsed = wrap.classList.contains('ge-ai-command-collapsed');
      wrap.dispatchEvent(new CustomEvent(collapsed ? 'ge-ai-command-open' : 'ge-ai-command-close'));
    },
    // File > New: flush the current draft, then build a blank document.
    newDocument: (w, h) => {
      if (!(w > 0) || !(h > 0)) return;
      if (state.layers.length) { try { _persistDraft(); } catch (_) {} }
      openEditor(null, null, { w: Math.round(w), h: Math.round(h) }, 'Untitled');
    },
    promptNewDocument: () => _promptCanvasSize({
      title: 'New document',
      okLabel: 'Create',
      initialW: 1920,
      initialH: 1080,
      showUnits: true,
      showPresets: true,
    }),
    newFromClipboard: async () => {
      try {
        const items = await navigator.clipboard.read();
        for (const item of items) {
          const type = item.types.find((t) => t.startsWith('image/'));
          if (!type) continue;
          const blob = await item.getType(type);
          const dataUrl = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result);
            reader.onerror = reject;
            reader.readAsDataURL(blob);
          });
          const img = new Image();
          await new Promise((resolve, reject) => { img.onload = resolve; img.onerror = reject; img.src = dataUrl; });
          if (state.layers.length) { try { _persistDraft(); } catch (_) {} }
          openEditor(dataUrl, null, { w: img.naturalWidth, h: img.naturalHeight }, 'Clipboard');
          return;
        }
        uiModule?.showError?.('No image found on the clipboard');
      } catch (_) {
        uiModule?.showError?.('Could not read the clipboard');
      }
    },
  });

  // Command palette (Ctrl/Cmd+K) — full implementation in
  // editor/build/command-palette.js.
  const commandPalette = createCommandPalette({
    commands: [
      ...Array.from(state.container.querySelectorAll('.ge-tool-btn[data-tool]')).map((btn) => ({
        label: `Tool: ${btn.dataset.tool}`,
        run: () => btn.click(),
      })),
      ...(dock ? [
        { label: 'Panel: Tool Options', run: () => dock.show('options') },
        { label: 'Panel: Layers', run: () => dock.show('layers') },
        { label: 'Panel: Swatches', run: () => dock.show('swatches') },
        { label: 'Panel: Gradients', run: () => dock.show('gradients') },
        { label: 'Panel: Channels', run: () => dock.show('channels') },
        { label: 'Panel: Histogram', run: () => dock.show('histogram') },
        { label: 'Panel: Info', run: () => dock.show('info') },
        { label: 'Panel: Navigator', run: () => dock.show('navigator') },
      ] : []),
      { label: 'Save over original', run: () => document.getElementById('ge-save')?.click() },
      { label: 'Export image', run: () => document.getElementById('ge-download')?.click() },
      { label: 'Undo', run: () => document.getElementById('ge-undo')?.click() },
      { label: 'Redo', run: () => document.getElementById('ge-redo')?.click() },
      { label: 'History', run: () => document.getElementById('ge-history-btn')?.click() },
      { label: 'Keyboard shortcuts', run: () => document.getElementById('ge-shortcuts-btn')?.click() },
      { label: 'Zoom to fit / 100%', run: () => document.getElementById('ge-zoom-100')?.click() },
    ],
  });
  const onCommandPaletteKey = (event) => {
    if ((event.ctrlKey || event.metaKey) && (event.key === 'k' || event.key === 'K')) {
      if (!state.editorOpen) return;
      event.preventDefault();
      commandPalette.toggle();
    }
  };
  document.addEventListener('keydown', onCommandPaletteKey, { signal });
  _onEditorSessionEnd(() => commandPalette.element.remove());

  // Inpaint side-panel controls (Feather/Strength previews, post-gen
  // edge tuner, mask vis/invert/clear, paint-erase toggle, mask tint
  // pickers) — full implementation in editor/wire-inpaint-controls.js.
  wireInpaintControls({
    composite,
    applyInpaintFeather: _applyInpaintFeather,
    autoMatchInpaint: _autoMatchLastInpaintLayer,
    syncToolClearIndicators: () => _syncToolClearIndicators(),
    attachColorPicker,
    uiModule,
  });

  // AI inpaint (Generate / Remove / Outpaint) — full implementation
  // in editor/ai-inpaint.js.
  wireInpaintButtons({
    renderLayer: (layer) => _renderLayerOutput(layer),
    buildMergedMaskCanvas: () => _buildMergedMaskCanvas(),
    dilateMask: _dilateMask,
    applyInpaintFeather: _applyInpaintFeather,
    getSelectedAIEndpoint: (type) => _getSelectedAIEndpoint(type),
    ensureActiveMaskLayer: () => _ensureActiveMaskLayer(),
    saveState: _saveState,
    createLayer,
    composite,
    flatten,
    renderLayerPanel: () => _renderLayerPanel(),
    spinnerModule,
    uiModule,
  });

  // Per-tool Opacity / Flow / Softness sliders (Eraser / Brush /
  // Clone) — full implementation in editor/stroke-tool-sliders.js.
  wireStrokeToolSliders({
    signal,
    onPresetApplied: () => {
      _brushSizeSync(null);
      const values = {
        'ge-brush-opacity': state.brushOpacity,
        'ge-brush-flow': state.brushFlow,
        'ge-brush-softness': state.brushSoftness,
      };
      Object.entries(values).forEach(([id, value]) => {
        const input = document.getElementById(id);
        if (!input) return;
        input.value = String(value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      composite();
    },
  });

  // Sharpen + Bg Remove + edge cleanup — full implementation in
  // editor/ai-rembg.js. Returns the selection-hint-mask builder so
  // the wand-rembg button (in the wand controls section) can reuse it.
  const { buildSelectionHintMask: _buildSelectionHintMask } = wireRembgAndSharpen({
    applyImageTool: _applyImageTool,
    openCookbookForDependency: (pkg) => _openCookbookForDependency(pkg),
    composite,
    renderLayerPanel: () => _renderLayerPanel(),
    uiModule,
  });

  // Image import (topbar / panel File / Clipboard / Gallery picker) —
  // full implementation in editor/wire-import.js. Returns the shared
  // handleImportedImage sink so drag-drop wires through the same path.
  const { handleImportedImage: _handleImportedImage } = wireImport({
    container,
    saveState: _saveState,
    createLayer,
    composite,
    renderLayerPanel: () => _renderLayerPanel(),
    uiModule,
  });

  // Harmonize / Canvas Upscale / AI Upscale / Style Transfer +
  // Add-Empty-Layer — full implementation in editor/ai-tools-misc.js.
  const { addEmptyLayer: _addEmptyLayer } = wireAIToolsMisc({
    apiBase: API_BASE,
    buildLayerBodyMask: _buildLayerBodyMask,
    buildSeamMask: _buildSeamMask,
    applyImageTool: _applyImageTool,
    flatten,
    saveState: _saveState,
    fitZoom: () => _fitZoom(),
    composite,
    createLayer,
    renderLayerPanel: () => _renderLayerPanel(),
    spinnerModule,
    uiModule,
    openAdjustmentLayer: (type, anchor) => _addAdjustmentLayer(type, anchor),
  });
  // (Merge dropdown removed — Merge Down / Merge All / Flatten Copy
  // are now three inline icon buttons in the layers header next to
  // + Add. Their individual click handlers below already bind by id.)

  // Lasso + Magic Wand panel controls — full implementation in
  // editor/wire-selection-controls.js.
  wireSelectionControls({
    signal,
    composite,
    invertSelection: _invertSelection,
    lassoDeleteSelection: _lassoDeleteSelection,
    lassoCopyToLayer: _lassoCopyToLayer,
    lassoToMask: _lassoToMask,
    runMagicWand: (x, y, mode, opts) => _runMagicWand(x, y, mode, opts),
    wandClear: _wandClear,
    wandDeleteSelection: _wandDeleteSelection,
    wandCopyToNewLayer: _wandCopyToNewLayer,
    wandToMask: _wandToMask,
    buildSelectionHintMask: _buildSelectionHintMask,
    applyImageTool: _applyImageTool,
    uiModule,
    toggleQuickMask: _toggleQuickMask,
  });
  document.getElementById('ge-sam-find')?.addEventListener('click', () => _runSamTextSelection());
  document.getElementById('ge-sam-query')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      _runSamTextSelection();
    }
  });
  // The SAM action row (visibility / clear / mask) now shares the wand's
  // unified action-row wiring inside wireSelectionControls — nothing extra to
  // bind here.
  _wireAiCommandBox();

  // Merge / Flatten buttons (layer-panel footer) — full
  // implementation in editor/wire-merge-buttons.js.
  wireMergeButtons({
    saveState: _saveState,
    createLayer,
    renderLayerPanel: () => _renderLayerPanel(),
    composite,
    renderLayer: (layer) => _renderLayerOutput(layer),
    flatten,
    uiModule,
  });

  // Capture-phase Escape interceptor — runs BEFORE any bubble-phase
  // handler (gallery, keyboard-shortcuts module, etc.) so cancelling a
  // crop / lasso / transform inside the editor can't ever bubble up and
  // accidentally close the gallery modal.
  document.addEventListener('keydown', (e) => {
    if (!state.editorOpen) return;
    if (e.target?.closest?.('#styled-confirm-overlay')) return;
    // Inline layer renaming owns Escape so it can restore the original name
    // without the editor-wide guard swallowing the event first.
    const renameInput = e.key === 'Escape' && e.target?.closest?.('.ge-layer-name-input');
    if (renameInput) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      renameInput.dataset.cancelRename = 'true';
      renameInput.blur();
      return;
    }
    const sizePrompt = e.key === 'Escape' && e.target?.closest?.('#ge-canvas-size-overlay');
    if (sizePrompt) {
      sizePrompt._cancelCanvasSize?.();
      return;
    }
    // Esc on the shortcuts overlay closes it; takes priority over the
    // other modal cancels so the cheatsheet feels responsive AND so the
    // gallery's own Esc handler doesn't fire and close gallery instead.
    if (e.key === 'Escape' && _shortcutsPopover.isOpen()) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _toggleShortcuts(false);
      return;
    }
    // Enter accepts an active crop (same as the Apply button). Skip when
    // typing in a field — the crop W/H inputs handle their own Enter, and
    // we don't want to hijack Enter elsewhere.
    if (e.key === 'Enter' && state.cropRect && !state.cropping && !state.cropMoving) {
      const t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
      e.preventDefault();
      e.stopPropagation();
      _applyCrop();
      return;
    }
    if (e.key === 'Escape' && state.transformActive) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _cancelTransform();
      return;
    }
    if (e.key === 'Escape' && (state.cropRect || state.cropping || state.cropMoving)) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      _cancelCrop('escape');
      return;
    }
    if (e.key !== 'Escape') return;
    // Escape is disabled inside Gallery Edit. It must not close the
    // editor, close Gallery, or cancel active editor state.
    e.preventDefault();
    e.stopPropagation();
    e.stopImmediatePropagation();
  }, { capture: true, signal });

  // Free Transform entered from a shortcut must swap the options strip the
  // same way picking the Transform tool does — otherwise the previous tool's
  // settings (e.g. Text) stay on screen and overlap the transform controls.
  const _enterTransform = () => {
    if (state.transformActive) return;
    const btn = toolbar.querySelector('.ge-tool-flyout-item[data-tool-option="transform"]')
      || toolbar.querySelector('[data-tool="transform"]');
    if (btn) btn.click();
    else _startTransform();
  };
  // One-time-per-session hint so the shortcut is discoverable (Ctrl+T is
  // reserved by the browser, so Ctrl+Alt+T is the chord that works).
  const _maybeShowTransformHint = () => {
    try {
      if (sessionStorage.getItem('ge-transform-hint')) return;
      sessionStorage.setItem('ge-transform-hint', '1');
    } catch (_) { /* storage unavailable */ }
    // `toast-transform-hint` pins this one message to a single spot under the
    // canvas; without it the generic panel rules moved it between the
    // top-right corner and the bottom banner.
    uiModule?.showToast?.('Free Transform — Enter applies, Esc cancels. Shortcut: Ctrl+Alt+T', { toastClass: 'toast-transform-hint' });
  };

  // Holding Alt with a paint tool borrows the eyedropper, so switch to the
  // sampling cursor (and hide the brush ring) while Alt is held.
  const _syncAltEyedropper = (on) => {
    document.body.classList.toggle('ge-alt-eyedropper', !!on && _altEyedropperTools.has(state.tool));
  };
  if (!state._altEyedropperWired) {
    state._altEyedropperWired = true;
    document.addEventListener('keydown', (ev) => { if (state.editorOpen) _syncAltEyedropper(ev.altKey); });
    document.addEventListener('keyup', (ev) => { if (state.editorOpen) _syncAltEyedropper(ev.altKey); });
    window.addEventListener('blur', () => _syncAltEyedropper(false));
  }

  // Keyboard shortcuts — full implementation in
  // editor/keyboard-shortcuts.js.
  wireKeyboardShortcuts({
    signal,
    openLayerAdjustment: (type) => {
      const layer = activeLayer();
      if (!layer || !layer.canvas || layer.kind === 'adjustment') {
        uiModule?.showToast('Select an image layer first');
        return;
      }
      _openAdjPopup(layer, type, document.getElementById('ge-image-menu-btn'));
    },
    fillSelection: _doFillSelection,
    copyPixelsToClipboard: _copyPixelsToClipboard,
    toolbar, toolKeyMap: _toolKeyMap,
    composite, saveState: _saveState, undo, redo,
    toggleShortcuts: _toggleShortcuts,
    confirmTransform: _confirmTransform,
    cancelTransform: _cancelTransform,
    startTransform: _enterTransform,
    nudgeTransform: _nudgeTransform,
    resizeCustomPrompt: _resizeCustomPrompt,
    addEmptyLayer: _addEmptyLayer,
    brushSizeSync: _brushSizeSync,
    invertSelection: _invertSelection,
    wandDeleteSelection: _wandDeleteSelection,
    wandCopyToNewLayer: _wandCopyToNewLayer,
    lassoDeleteSelection: _lassoDeleteSelection,
    lassoCopyToLayer: _lassoCopyToLayer,
    lassoToMask: _lassoToMask,
    buildLassoMask: _buildLassoMask,
    drawLassoOverlay: _drawLassoOverlay,
    activeLayer,
    deleteSelectedLayers: () => _layerPanelRenderer.deleteSelectedLayers?.(),
    duplicateActiveLayer: () => _layerPanelRenderer.duplicateActiveLayer?.(),
    uiModule,
    setTemporaryPan: (active) => canvasNavigation?.setTemporaryPan(active),
    nudgeActiveLayer: (dx, dy) => _layerGeometry.nudge(dx, dy),
    endLayerNudge: () => _layerGeometry.endNudge(),
    toggleQuickMask: _toggleQuickMask,
    nudgeSelection: _nudgeSelectionBoundary,
    deselectSelection: () => _deselectSelection(),
  });

  // The control commands live in editor/control-commands.js. This installs
  // window.geEditorControl and window.geEditorAI.
  const _controlCommands = installControlCommands({
    ops: {
      flatten,
      _getSelectedQuickEditModel,
      _startAiProgress,
      _setAiEditAbort,
      _generationErrorMessage,
      _getAiEditAbort,
      _stopAiProgress,
      _saveState,
      composite,
      _renderLayerPanel,
      _getQuickEditActiveJob,
      _setAiCommandStatus,
      _renderLayerOutput,
      _syncToolClearIndicators,
      _openDocuments,
      _addAdjustmentLayer,
      _layerPanelRenderer,
      _flipActiveLayer,
      _rotateActiveLayer,
      _rotateAllLayers,
      _rotateAllLayersArbitrary,
      _flipAllLayers,
      _applyPerspectiveCrop,
      _bucketTool,
      _wandDeleteSelection,
      _copyPixelsToClipboard,
      uiModule,
      _rerenderTextLayer,
      _schedulePersist,
      _fitZoom,
      _exportLayeredPsd,
      _applyLayerStyleNonInteractive,
      _samWithRetry,
      _selectAllSelection,
      _deselectSelection,
      _invertSelection,
      _selectionMaskAsDocument,
      _applyOfflineSubjectSelection,
      _startTransform,
      _confirmTransform,
      _cancelTransform,
      _ensurePathLayer,
      _drawPathDraft,
      _commitPathDraft,
      undo,
      redo,
      _refreshHistoryPanelIfOpen,
      _takeHistorySnapshot,
      _listHistorySnapshots,
      _restoreHistorySnapshot,
      _deleteHistorySnapshot,
      _applyPatchOffset,
      _applyContentAwareMove,
      _restoreDraft,
      openEditor,
      exportPNG,
      exportToGallery,
    },
    _handleImportedImage,
    _addEmptyLayer,
  });
  // Document tabs live in editor/document-tabs.js.
  wireDocumentTabs({
    _openDocuments,
    _promptCanvasSize,
    _syncActiveDocument: _controlCommands.syncActiveDocument,
    _setSuppressDocSync: _controlCommands.setSuppressDocSync,
  });
  // The agent and its command bridge live in editor/agent-session.js.
  startAgentSession({
    _getSelectedQuickEditModel,
    _getSelectedQuickEditAgentModel,
  });
  container.setAttribute('tabindex', '0');

  // Paste + drag-and-drop image import — full implementation in
  // editor/clipboard-and-drop.js.
  wireClipboardAndDrop({
    signal,
    container,
    saveState: _saveState,
    createLayer,
    renderLayerPanel: () => _renderLayerPanel(),
    composite,
    handleImportedImage: (img, sourceName) => _handleImportedImage(img, sourceName),
    uiModule,
  });
}

const {
  exportPNG,
  exportToGallery,
  downloadPNG,
  exportPNGFile,
  flashSaveButtonOk: _flashSaveButtonOk,
  saveButtonBusy: _saveButtonBusy,
  saveProject: _saveProject,
  loadProjectPrompt: _loadProjectPrompt,
} = createExportCommands({
  flatten,
  _snapshotState,
  _restoreDraft,
  composite,
  _renderLayerPanel,
  _fitZoom,
  _showDocumentRestoreReport,
  _restoreState,
  _clearDraftServer,
  API_BASE,
  uiModule,
});
export { exportPNG, exportToGallery, downloadPNG, exportPNGFile };

const _promptCanvasSize = createCanvasSizePrompt({ uiModule }).promptCanvasSize;

// ── Public API ──

// imageUrl=null + presetSize={w,h} → skips the size prompt and creates a
// blank canvas at the given dimensions (used by template tiles in the
// gallery's Edit-tab landing). `displayName` is optional — when provided,
// the Edit tab in the gallery is renamed to "Edit: <name>".
export function openEditor(imageUrl, imageId, presetSize, displayName, draftId) {
  _getActiveFilterPrompt()?.cancel();
  _setEditTabLabel(displayName || (presetSize ? 'New canvas' : 'Untitled'));
  state.imageId = imageId || null;
  // Track original file extension so save-over-original can re-encode in the
  // same format. JPEG re-encoding cuts upload size 5-10x for camera photos,
  // which matters over remote tunnels (Tailscale Funnel etc.).
  try {
    const m = (imageUrl || '').match(/\.([a-z0-9]{2,5})(?:\?|$)/i);
    state.originalExt = m ? m[1].toLowerCase() : 'png';
  } catch { state.originalExt = 'png'; }
  state.draftId = draftId || null;
  state.imageUrl = imageUrl || null;
  state.draftName = displayName || (presetSize ? `New ${presetSize.w}×${presetSize.h}` : 'Untitled');
  state.editorSessionToken += 1;
  state.editorOpen = true;
  state.documentRevision = 0;
  state.persistingRevision = 0;
  state.savedRevision = 0;
  state.persistRetryCount = 0;
  if (state.persistRetryTimer) { clearTimeout(state.persistRetryTimer); state.persistRetryTimer = null; }
  _writeActiveEditorSession();
  state.layers = [];
  state.selectedLayerIds = [];
  state.selectionAnchorId = null;
  state.layerGroups = [];
  state.activeGroupId = null;
  state.undoStack = [];
  state.redoStack = [];
  state.layerOffsets.clear();
  state.nextLayerId = 1;
  state.tool = 'move';
  state.gradientActive = false;
  state.gradientStops = [];
  state.compareBaselineCanvas = null;
  state.compareActive = false;
  state.transformActive = false;
  state.transformTarget = null;
  state.transformLayer = null;
  state.transformSelectionCanvas = null;
  state.transformLayers = [];
  state.transformItems = [];
  state.transformSelectionBounds = null;
  state.transformBounds = null;
  state.transformCenter = null;
  state.panX = 0;
  state.panY = 0;
  state.spacePanActive = false;
  state.navigationPanning = false;
  state.guides = { vertical: [], horizontal: [] };
  state.cropRect = null;
  state.lassoPoints = [];
  state.lassoActive = false;
  state.marqueeActive = false;
  state.marqueeStart = null;
  state.marqueeRect = null;
  state.wandMask = null;
  state.wandLayerId = null;
  state.wandMaskSpace = 'layer';
  state.selectionSource = null;
  state.wandLastSeed = null;
  state.quickMaskActive = false;
  state.savedSelections = [];
  state.lastSelection = null;
  state.selectionMoving = false;
  state.selectionMoveStart = null;
  state.selectionMoveOrigin = null;
  _resetSelectionBoundaryCache();
  _stopSelectionAnimation();
  window.__galleryEditLive = true;
  if (state.persistTimer) { clearTimeout(state.persistTimer); state.persistTimer = null; }
  if (state.persistRetryTimer) { clearTimeout(state.persistRetryTimer); state.persistRetryTimer = null; }
  if (state.pendingStatusTimer) { clearTimeout(state.pendingStatusTimer); state.pendingStatusTimer = null; }
  state.persistDirty = false;
  state.persistErrorMessage = null;
  state.persistInFlight = null;

  state.container = document.getElementById('gallery-editor-container');
  if (!state.container) {
    console.error('[openEditor] #gallery-editor-container not found in DOM — editor cannot open');
    if (uiModule) uiModule.showError('Editor container missing');
    return;
  }
  state.container.style.display = 'flex';

  // A reopen without a close in between must not stack a second set of
  // global listeners on top of the first.
  _editorSession?.abort();
  _editorSession = new AbortController();
  try {
    _buildEditor(state.container);
  } catch (e) {
    console.error('[openEditor] _buildEditor threw:', e);
    if (uiModule) uiModule.showError('Editor failed to build: ' + (e?.message || 'unknown'));
    return;
  }

  function _initCanvas(w, h) {
    state.imgWidth = w;
    state.imgHeight = h;
    state.mainCanvas.width = w;
    state.mainCanvas.height = h;
    state.maskCanvas = document.createElement('canvas');
    state.maskCanvas.width = w;
    state.maskCanvas.height = h;
    state.maskCtx = state.maskCanvas.getContext('2d');
    // Keep the status-bar document size in sync the moment the canvas is
    // sized (the initial label pass runs before dimensions are known).
    const sizeLabel = document.getElementById('ge-canvas-size');
    if (sizeLabel) sizeLabel.textContent = `${w}×${h} px`;
  }

  if (!imageUrl && draftId) {
    // Re-open a saved draft by its server-side id — covers the
    // "Resume" buttons on the Edit-tab landing.
    _mountEditorLoading('Loading draft…', presetSize || null);
    // Bail if the user closes the editor while the async load is in
    // flight — without this guard, the .then() callbacks fire after
    // closeEditor and re-mount the spinner / draw into a dead canvas,
    // leaving "stuck" preview artefacts on the next open.
    return _loadDraftById(draftId)
      .then(d => {
        if (!state.editorOpen) return;
        if (!d) {
          _unmountEditorLoading();
          if (uiModule) uiModule.showToast('Draft not found');
          closeEditor();
          return;
        }
        state.draftId = d.id;
        state.draftName = d.name || 'Untitled';
        _writeActiveEditorSession();
        _setEditTabLabel(state.draftName);
        state.imageId = d.source_image_id || null;
        return _restoreDraft(d).then(report => {
          if (!state.editorOpen) return;
          composite();
          _renderLayerPanel();
          _fitZoom();
          _setDraftStatus('Saved', 'saved');
          const sizeLabel = document.getElementById('ge-canvas-size');
          if (sizeLabel) sizeLabel.textContent = `${state.imgWidth}×${state.imgHeight} px`;
          _unmountEditorLoading();
          if (uiModule) uiModule.showToast('Resumed draft');
          _showDocumentRestoreReport(report);
        });
      })
      .catch(err => {
        if (!state.editorOpen) return;
        _unmountEditorLoading();
        console.warn('[ge] draft load failed', err);
        if (uiModule) uiModule.showToast(`Failed to load draft: ${err?.message || 'invalid project data'}`, 7000);
        closeEditor();
      });
  }

  if (!imageUrl) {
    // Empty canvas — use preset size if supplied, otherwise show the
    // styled prompt. Asynchronous: we promise-chain so callers can await
    // openEditor() and still rely on isEditorOpen() afterwards.
    const _finishBlank = (w, h) => {
      _initCanvas(w, h);
      // White-filled Background so the canvas is visible, then a separate
      // transparent Edit layer on top — keeps user's work isolated from
      // the underlying canvas, the standard editor pattern.
      const bgLayer = createLayer('Background', w, h);
      bgLayer.ctx.fillStyle = '#ffffff';
      bgLayer.ctx.fillRect(0, 0, w, h);
      const editLayer = createLayer('Edit', w, h);
      state.layers.push(bgLayer);
      state.layers.push(editLayer);
      state.activeLayerId = editLayer.id;
      // Refresh recovery needs the chosen canvas dimensions even before the
      // first debounced server draft has been created.
      _writeActiveEditorSession();
      composite();
      _renderLayerPanel();
      _fitZoom();
      // First persist creates the server-side row (blank-canvas drafts).
      _schedulePersist();
    };
    if (presetSize && presetSize.w > 0 && presetSize.h > 0) {
      _finishBlank(presetSize.w, presetSize.h);
      return;
    }
    return _promptCanvasSize().then(size => {
      if (!size) {
        // The editor shell is mounted before the prompt opens, so the normal
        // user-facing close guard would mistake this cancellation for an
        // attempt to close an active edit. Treat the cancelled setup as an
        // internal teardown instead.
        closeEditor({ force: true });
        window.dispatchEvent(new CustomEvent('gallery-editor-setup-cancelled'));
        return;
      }
      _finishBlank(size.w, size.h);
    }).catch(error => {
      console.error('[openEditor] New project failed:', error);
      closeEditor({ force: true });
      window.dispatchEvent(new CustomEvent('gallery-editor-setup-cancelled'));
      uiModule.showError(`Could not create project: ${error?.message || 'Canvas initialization failed'}`);
      throw error;
    });
  }

  // Try to restore a previously-persisted draft for this image — that
  // way closing the gallery / editor mid-edit doesn't lose progress.
  // (Server-backed: look up by source_image_id.)
  _mountEditorLoading('Looking up draft…');
  _findDraftForImage(imageId).then(_draft => {
    if (!state.editorOpen) return;
    if (!_draft) return null;
    state.draftId = _draft.id;
    state.draftName = _draft.name || displayName || 'Untitled';
    _writeActiveEditorSession();
    const innerLabel = state.editorLoadingEl?.querySelector('.ge-loading-text');
    if (innerLabel) innerLabel.textContent = 'Resuming draft…';
    return _restoreDraft(_draft).then(report => {
      if (!state.editorOpen) return null;
      // If the draft was broken/empty (0 layers reconstructed), fall
      // through to loading the source image as a normal edit. Without
      // this guard the editor would sit empty and the user would be
      // stuck with no way to recover.
      if (state.layers.length === 0) {
        console.warn('[openEditor] draft restored but produced 0 layers — falling back to source image');
        return null;
      }
      composite();
      _renderLayerPanel();
      _fitZoom();
      _setDraftStatus('Saved', 'saved');
      const sizeLabel = document.getElementById('ge-canvas-size');
      if (sizeLabel) sizeLabel.textContent = `${state.imgWidth}×${state.imgHeight} px`;
      _unmountEditorLoading();
      if (uiModule) uiModule.showToast('Resumed previous edit');
      _showDocumentRestoreReport(report);
      return 'restored';
    });
  }).then(restored => {
    if (!state.editorOpen) return;
    if (restored) return;
    _loadSourceImage();
  }).catch(err => {
    if (!state.editorOpen) return;
    _unmountEditorLoading();
    console.warn('[openEditor] draft lookup failed', err);
    _loadSourceImage();
  });
  function _loadSourceImage() {

  // Loading overlay — whirlpool + "Loading" label while the source image
  // downloads / decodes. Especially important for multi-MB photos where
  // the canvas would otherwise sit blank for several seconds with no
  // feedback. If a draft-lookup overlay is already mounted, reuse it.
  if (!state.editorLoadingEl) _mountEditorLoading('Loading…');
  else {
    const inner = state.editorLoadingEl.querySelector('.ge-loading-text');
    if (inner) inner.textContent = 'Loading…';
  }
  const _removeLoading = () => _unmountEditorLoading();

  // Load image — single layer named "Photo" (no extra Edit layer; the
  // user can add one manually if they want isolated edits).
  const img = new Image();
  img.crossOrigin = 'anonymous';
  img.onload = () => {
    if (!state.editorOpen) return;
    _initCanvas(img.naturalWidth, img.naturalHeight);
    const photoLayer = createLayer('Photo', state.imgWidth, state.imgHeight);
    photoLayer.ctx.drawImage(img, 0, 0);
    photoLayer.isBase = true;
    state.layers.push(photoLayer);
    state.activeLayerId = photoLayer.id;
    composite();
    _renderLayerPanel();
    _fitZoom();
    _removeLoading();
    _schedulePersist();
  };
  img.onerror = (e) => {
    console.error('[_loadSourceImage] onerror — failed to load', imageUrl, e);
    _removeLoading();
    if (uiModule) uiModule.showToast('Failed to load image');
    closeEditor();
  };
  img.src = imageUrl;
  }
}

// Update the gallery's Edit tab label to reflect what's currently open.
// Pass null to reset to plain "Edit". Only mutates the inner label span
// so the SVG icon next to it survives the update.
function _setEditTabLabel(name) {
  // Keep the in-editor document tab in sync with the document name.
  const docLabel = document.querySelector('.ge-doc-tab-label');
  if (docLabel) docLabel.textContent = name || state.draftName || 'Untitled';
  const tab = document.getElementById('gallery-editor-tab');
  if (tab) {
    const labelEl = tab.querySelector('.gallery-tab-label') || tab;
    if (!name) {
      labelEl.textContent = 'Edit';
      tab.classList.remove('has-edit');
    } else {
      const trimmed = name.length > 24 ? name.slice(0, 22) + '…' : name;
      labelEl.textContent = `Edit: ${trimmed}`;
      tab.classList.add('has-edit');
    }
  }
  // Re-render the multi-document tab strip (extra tabs + the "+" spawner).
  try { window.geEditorDocTabs?.(); } catch (_) {}
}

export function closeEditor(options = {}) {
  // Decide first: a refused close must leave the open editor untouched
  // (body class, pen tool, agent bridge, session listeners).
  const force = options === true || options.force === true;
  const editorMounted = _galleryEditMounted();
  if ((state.editorOpen || editorMounted) && !force && !window.__galleryAllowCloseEditor) {
    try { uiModule.showToast('Close the edit tab first'); } catch {}
    return false;
  }
  try { document.body.classList.remove('ge-editor-open'); } catch (_) {}
  _penTool.cancel();
  try { window.__geEditorBridge && window.__geEditorBridge.stop(); } catch (_) {}
  window.__geEditorBridge = null;
  _getActiveFilterPrompt()?.cancel();
  if (_textEditor?.isOpen()) _textEditor.close(true);
  // Flush any pending debounced persist + fire one final save so closing
  // the editor mid-stroke doesn't lose work. The call is fire-and-forget;
  // the server commit lands shortly after the modal hides.
  if (state.persistTimer) { clearTimeout(state.persistTimer); state.persistTimer = null; }
  if (state.persistRetryTimer) { clearTimeout(state.persistRetryTimer); state.persistRetryTimer = null; }
  if (state.pendingStatusTimer) { clearTimeout(state.pendingStatusTimer); state.pendingStatusTimer = null; }
  if (state.layers.length) {
    try { _persistDraft(); } catch {}
  }
  // Invalidate asynchronous encoding/network callbacks before tearing down
  // the document, so a late save cannot mutate the next editor session.
  state.editorSessionToken += 1;
  _setEditTabLabel(null);
  _clearActiveEditorSession();
  _unmountEditorLoading();
  // The maximize control lives in the modal header while the editor is open;
  // drop it on close so the header keeps only the window's own buttons.
  document.querySelectorAll('.ge-header-max-btn').forEach((btn) => btn.remove());
  state.editorOpen = false;
  // Tear down the gallery multi-document tab strip.
  try {
    const _extraTabs = document.getElementById('gallery-editor-tabs-extra');
    if (_extraTabs) _extraTabs.innerHTML = '';
    _openDocuments.length = 0;
  } catch (_) {}
  _renderSavedSelectionsMenu = null;
  _stopSelectionAnimation();
  _resetSelectionNudge();
  _precisionGuides = null;
  try { _aiSettings?.destroy(); } catch {}
  _aiSettings = null;
  try { delete window.geEditorAiSettings; } catch (_) { window.geEditorAiSettings = null; }
  // Drop every document-level click-away handler registered by this
  // openEditor invocation. Without this, dropdown closers accumulated
  // across reopens (six handlers × N opens).
  while (state.editorDocClickHandlers.length) {
    const h = state.editorDocClickHandlers.pop();
    try { document.removeEventListener('click', h); } catch {}
  }
  // Drop every other window/document listener, observer and the command
  // palette overlay installed by this session.
  try { _editorSession?.abort(); } catch {}
  _editorSession = null;
  _resetBrushCursor();
  state._lastCursorDiameterX = null;
  state._lastCursorDiameterY = null;
  state._lastCursorBorderColor = null;
  if (state.cursorEl) {
    if (state.cursorEl._positionAnimation) {
      try { state.cursorEl._positionAnimation.cancel(); } catch {}
      state.cursorEl._positionAnimation = null;
    }
    state.cursorEl.remove();
    state.cursorEl = null;
  }
  try { document.getElementById('ge-cursor-layer')?.remove(); } catch {}
  // Tear down all floating popups + the dock so closing the editor
  // doesn't leave stale chips/panels behind on top of the gallery.
  try { _closeFxMenu(); } catch {}
  try { _closeAdjPopup(); } catch {}
  try { _closeHistoryPanel(); } catch {}
  try {
    const dock = document.getElementById('ge-fx-dock');
    if (dock) dock.remove();
  } catch {}
  try {
    document.querySelectorAll('.ge-inpaint-popup, .ge-fx-popup, .ge-adj-popup').forEach(el => {
      if (el._escHandler) {
        document.removeEventListener('keydown', el._escHandler, true);
      }
      // v2 review HIGH-2/3: unregister any modalManager entry left over
      // from FX-popup / History-panel minimise so _state and _LABELS
      // don't grow unboundedly across editor opens.
      if (el._modalId) {
        try { modalManager.unregister(el._modalId); } catch {}
      }
      el.remove();
    });
  } catch {}
  try {
    document.querySelectorAll('body > #ge-save-menu').forEach(el => el.remove());
  } catch {}
  // Belt-and-suspenders: scrub any minimized-dock chip + modalManager
  // entry whose id matches our ephemeral popups (in case the DOM node
  // was already removed when the user dragged the chip to trash).
  try {
    const dock = document.getElementById('minimized-dock');
    if (dock) {
      dock.querySelectorAll('[data-modal-id^="ge-fx-popup-"], [data-modal-id="ge-history-panel-min"]').forEach(c => {
        const mid = c.dataset.modalId;
        try { modalManager.unregister(mid); } catch {}
        c.remove();
      });
    }
  } catch {}
  if (state.container) {
    state.container.style.display = 'none';
    state.container.innerHTML = '';
  }
  state.layers = [];
  state.selectedLayerIds = [];
  state.selectionAnchorId = null;
  state.layerGroups = [];
  state.activeGroupId = null;
  state.undoStack = [];
  state.redoStack = [];
  state.layerOffsets.clear();
  state.mainCanvas = null;
  state.mainCtx = null;
  state.selectionOverlay = null;
  state.selectionOverlayCtx = null;
  state.penOverlay = null;
  state.penOverlayCtx = null;
  state.quickMaskActive = false;
  state.documentCompositeCanvas = null;
  state.documentRenderReady = false;
  _resetCompositeState();
  state.groupCompositeCanvas = null;
  state.groupCompositeCanvases = new Map();
  state.clippingCompositeCanvas = null;
  state.transformActive = false;
  state.transformTarget = null;
  state.transformLayer = null;
  state.transformSelectionCanvas = null;
  state.transformLayers = [];
  state.transformItems = [];
  state.transformSelectionBounds = null;
  state.transformBounds = null;
  state.transformCenter = null;
  state.maskCanvas = null;
  state.maskCtx = null;
  state.imageId = null;
  state.imageUrl = null;
  state.gradientActive = false;
  state.gradientStops = [];
  state.compareBaselineCanvas = null;
  state.compareActive = false;
  state.container = null;
  _setSidePanelRefresh(null);
  window.__galleryEditLive = false;
  return true;
}

export function isEditorOpen() {
  return state.editorOpen;
}

const galleryEditorModule = {
  openEditor,
  closeEditor,
  isEditorOpen,
  exportPNG,
  exportToGallery,
  downloadPNG,
};

export default galleryEditorModule;

// Module-level handle so the gallery/MCP layer can open and close the
// editor without importing the ES module. Once a document is open, the
// richer per-document command dispatcher is available at
// window.geEditorControl.
// Chat/MCP entrypoint: open the editor for a photo and immediately run a
// natural-language edit through the scoped photo_editor agent (bridge-driven,
// one undo group). Used by the chat "Open in editor & apply" button, which
// passes the attached image plus the agent's suggested prompt.
async function gePhotoEditorApply(opts = {}) {
  const {
    imageUrl = null, imageId = null, prompt = '', displayName = null,
    draftId = null, presetSize = null, onStep = null, timeout = 25000,
  } = opts || {};
  if (!prompt || !String(prompt).trim()) throw new Error('prompt required');
  const waitFor = (pred, ms, label) => new Promise((resolve, reject) => {
    const start = Date.now();
    (function tick() {
      let ok = false; try { ok = !!pred(); } catch (_) {}
      if (ok) return resolve(true);
      if (Date.now() - start > ms) return reject(new Error('timed out waiting for ' + label));
      setTimeout(tick, 60);
    })();
  });
  // Ensure the gallery modal (which hosts #gallery-editor-container) exists and
  // is open, then mount the editor into it.
  if (!document.getElementById('gallery-editor-container')) {
    try { document.getElementById('tool-gallery-btn')?.click(); } catch (_) {}
    try { await waitFor(() => document.getElementById('gallery-editor-container'), 6000, 'gallery modal'); } catch (_) {}
  }
  openEditor(imageUrl, imageId,
    presetSize || undefined, displayName || undefined, draftId || undefined);
  await waitFor(() => window.geEditorControl && window.geEditorAgent && window.__geEditorBridge, timeout, 'editor bridge');
  if (imageUrl || imageId) {
    await waitFor(() => Array.isArray(state.layers)
      && state.layers.some((l) => l && l.kind !== 'adjustment' && l.canvas && l.canvas.width > 0), timeout, 'image load');
  }
  await new Promise((resolve) => setTimeout(resolve, 200)); // let the SSE bridge connect
  const out = await window.geEditorAgent.run(prompt, { onStep });
  return out;
}

if (typeof window !== 'undefined') {
  window.gePhotoEditorApply = gePhotoEditorApply;
  _installControlKit();
  window.geGalleryEditor = {
    openEditor,
    closeEditor,
    isEditorOpen,
    exportPNG,
    exportToGallery,
    downloadPNG,
    openInEditorAndApply: gePhotoEditorApply,
  };
}
