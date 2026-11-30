/**
 * Composite and render dispatch for the image editor: draws the document
 * (groups, clipping, adjustment layers, effects, masks) into the document
 * canvas, synchronously or through the worker path with one queued rerender,
 * then paints the display canvas with the overlays on top (mask tint, mask
 * inspection, transform handles, marquee, pen, crop, snap guides, precision
 * guides, selection). Also the before/after compare toggle.
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions the render path still calls, the layer panel renderer
 * and the pen tool, a getter for the precision guides (created later by
 * _buildEditor), and the `ui.js` module instance used for toasts, passed in so
 * this module does not import ui.js under a second cache-busting URL. The
 * render generation, the two async flags, the back canvas and the preview
 * timer are private; `resetCompositeState` is what closeEditor calls.
 *
 * @param {{
 *   _getActiveMaskLayer:      () => object | null,
 *   _activeParentLayer:       () => object | null,
 *   _drawTransformHandles:    () => void,
 *   _drawMarqueeOverlay:      () => void,
 *   _refreshSelectionOverlay: () => void,
 *   _syncToolClearIndicators: () => void,
 *   _hasRetainedEffects:      () => boolean,
 *   _layerPanelRenderer:      { refreshPreviews: () => void },
 *   _penTool:                 { draw: () => void },
 *   _getPrecisionGuides:      () => { drawDocumentOverlay: (ctx: CanvasRenderingContext2D) => void } | null,
 *   uiModule: { showToast: (message: string, ms?: number) => void } | null,
 * }} deps
 */
import { state } from './state.js';
import { drawCheckerboard as _drawCheckerboard } from './checkerboard.js';
import { renderLayerWithAdjLayers as _renderLayerWithAdjLayers } from './fx/pixel-pass.js';
import {
  renderEffects as _renderEffects,
  effectsWithPreview as _effectsWithPreview,
  renderEffectsAsync as _renderEffectsAsync,
} from './effects.js';
import { createRenderGeneration as _createRenderGeneration } from './render-cancellation.js';
import { renderWithLayerMasks as _renderWithLayerMasks } from './composite-helpers.js';
import {
  drawAdjustmentLayer as _drawAdjustmentLayer,
  drawAdjustmentLayerAsync as _drawAdjustmentLayerAsync,
} from './adjustment-layer.js';
import {
  drawGroupedLayers as _drawGroupedLayers,
  drawGroupedLayersAsync as _drawGroupedLayersAsync,
} from './layer-groups.js';

export function createCompositor({
  _getActiveMaskLayer,
  _activeParentLayer,
  _drawTransformHandles,
  _drawMarqueeOverlay,
  _refreshSelectionOverlay,
  _syncToolClearIndicators,
  _hasRetainedEffects,
  _layerPanelRenderer,
  _penTool,
  _getPrecisionGuides,
  uiModule,
}) {
  function _renderLayerOutput(layer, shouldContinue = () => true) {
    return _renderWithLayerMasks(
      _renderEffects(_renderLayerWithAdjLayers(layer), _effectsWithPreview(layer), shouldContinue),
      layer,
      state.layerOffsets.get(layer.id) || { x: 0, y: 0 },
    );
  }

  const _renderGeneration = _createRenderGeneration();
  let _asyncCompositeInFlight = null;
  let _asyncCompositeQueued = false;
  // Async generations render into this scratch canvas and are copied into
  // state.documentCompositeCanvas only when they complete, so an invalidated
  // (aborted) render can never leave a half-drawn document on screen.
  let _documentBackCanvas = null;

  function _drawDocumentLayers(ctx, shouldContinue = () => true) {
    const renderLayer = layer => _renderLayerOutput(layer, shouldContinue);
    _drawGroupedLayers(
      ctx,
      state,
      renderLayer,
      (target, layer, base) => _drawAdjustmentLayer(target, state, layer, base, renderLayer),
      (base, group, renderGroupContinue) => _renderEffects(base, _effectsWithPreview(group), renderGroupContinue),
      shouldContinue,
    );
  }

  async function _renderLayerOutputAsync(layer, shouldContinue = () => true) {
    const rendered = await _renderEffectsAsync(_renderLayerWithAdjLayers(layer), _effectsWithPreview(layer), shouldContinue);
    return _renderWithLayerMasks(rendered, layer, state.layerOffsets.get(layer.id) || { x: 0, y: 0 });
  }

  function flatten() {
    const out = document.createElement('canvas');
    out.width = state.imgWidth;
    out.height = state.imgHeight;
    const ctx = out.getContext('2d');
    _drawDocumentLayers(ctx);
    return out;
  }

  async function _drawDocumentLayersAsync(ctx, shouldContinue = () => true) {
    const renderLayer = layer => _renderLayerOutputAsync(layer, shouldContinue);
    await _drawGroupedLayersAsync(
      ctx,
      state,
      renderLayer,
      (target, layer, base) => _drawAdjustmentLayerAsync(
        target,
        state,
        layer,
        base,
        item => _renderLayerOutputAsync(item, shouldContinue),
        shouldContinue,
      ),
      (base, group, renderGroupContinue) => _renderEffectsAsync(base, _effectsWithPreview(group), renderGroupContinue),
      shouldContinue,
    );
  }

  let _layerPreviewTimer;
  function _finishComposite(render, documentCanvas) {
    if (!render.isCurrent()) return;
    clearTimeout(_layerPreviewTimer);
    _layerPreviewTimer = setTimeout(() => {
      if (render.isCurrent() && !state.drawing) _layerPanelRenderer.refreshPreviews();
    }, 100);
    state.documentRenderReady = true;
    if (!state.compareBaselineCanvas && !state.compareActive && documentCanvas.width && documentCanvas.height) {
      state.compareBaselineCanvas = document.createElement('canvas');
      state.compareBaselineCanvas.width = documentCanvas.width;
      state.compareBaselineCanvas.height = documentCanvas.height;
      state.compareBaselineCanvas.getContext('2d').drawImage(documentCanvas, 0, 0);
    }
    const displayCanvas = state.compareActive && state.compareBaselineCanvas
      ? state.compareBaselineCanvas
      : documentCanvas;
    state.mainCtx.drawImage(displayCanvas, 0, 0);
    if (state.compareActive && state.compareBaselineCanvas) return;
    const inspectedMask = state.maskInspectMode ? _getActiveMaskLayer() : null;
    if (inspectedMask?.canvas) {
      // Render the selected mask in isolation without changing document data.
      // Layer masks use the same document-space placement as the compositor.
      const ctx = state.mainCtx;
      const parent = _activeParentLayer();
      const layerOffset = parent ? (state.layerOffsets.get(parent.id) || { x: 0, y: 0 }) : { x: 0, y: 0 };
      const maskOffset = inspectedMask.mode === 'layer' && inspectedMask.space !== 'document'
        ? {
            x: (Number(layerOffset.x) || 0) + (Number(inspectedMask.offset?.x) || 0),
            y: (Number(layerOffset.y) || 0) + (Number(inspectedMask.offset?.y) || 0),
          }
        : { x: 0, y: 0 };
      ctx.save();
      ctx.globalCompositeOperation = 'source-over';
      ctx.globalAlpha = 1;
      ctx.fillStyle = '#111';
      ctx.fillRect(0, 0, state.mainCanvas.width, state.mainCanvas.height);
      ctx.drawImage(inspectedMask.canvas, maskOffset.x, maskOffset.y);
      ctx.restore();
    }
    // Show mask overlay as red tint whenever a mask sub-layer is present
    // on the active parent (was previously gated on inpaint-tool only; now
    // masks are first-class layer entities, so users see them in any tool).
    // Mask canvas has white pixels — we tint them red for visibility.
    if (state.maskVisible && !inspectedMask) {
      // Build a SINGLE merged mask canvas from every visible mask
      // sub-layer (union of alpha — `lighter` keeps max alpha per pixel,
      // so overlapping strokes don't visually stack). Then tint it red
      // once and composite at the configured opacity. Result: the user
      // sees a flat, consistent translucent red over the masked area
      // regardless of how many strokes / masks contributed to it. Mask
      // visibility is INDEPENDENT of parent visibility — hiding the
      // parent layer doesn't hide its masks.
      let _haveAny = false;
      if (!state.compositeMaskUnion) state.compositeMaskUnion = document.createElement('canvas');
      const union = state.compositeMaskUnion;
      union.width = state.mainCanvas.width;
      union.height = state.mainCanvas.height;
      const uctx = union.getContext('2d');
      uctx.clearRect(0, 0, union.width, union.height);
      uctx.globalCompositeOperation = 'lighter';
      for (const ly of state.layers) {
        if (!ly.masks || !ly.masks.length) continue;
        for (const mk of ly.masks) {
          if (mk.mode === 'layer') continue;
          if (!mk.visible) continue;
          if (!mk.canvas || !mk.canvas.width || !mk.canvas.height) continue;
          uctx.drawImage(mk.canvas, 0, 0);
          _haveAny = true;
        }
      }
      uctx.globalCompositeOperation = 'source-over';
      if (_haveAny) {
        uctx.globalCompositeOperation = 'source-in';
        uctx.fillStyle = state.maskTintColor || 'rgba(255, 50, 50, 1)';
        uctx.fillRect(0, 0, union.width, union.height);
        uctx.globalCompositeOperation = 'source-over';
        state.mainCtx.globalAlpha = state.maskTintOpacity;
        state.mainCtx.drawImage(union, 0, 0);
        state.mainCtx.globalAlpha = 1;
      }
    }
    if (state.transformActive) _drawTransformHandles();
    else if (state.transformOverlay) state.transformOverlay.style.display = 'none';
    if (state.marqueeActive && state.marqueeRect) _drawMarqueeOverlay();
    if (state.tool === 'pen' || state.penPoints?.length) _penTool.draw();
    if (state.cropRect && !state.cropping) _drawCropOverlay();
    if (state.cropRect) _syncCropFrame();
    if (state.activeSnapGuides && state.activeSnapGuides.length) _drawSnapGuides();
    if (!state.drawing) _getPrecisionGuides()?.drawDocumentOverlay(state.mainCtx);
    _refreshSelectionOverlay();
    if (!state.drawing) _syncToolClearIndicators();
  }

  function composite() {
    if (!state.mainCtx) return;
    // Interactive direct updates (brush/liquify strokes, layer dragging) render
    // synchronously: every pointer move invalidates the previous worker frame, so
    // an async composite would only ever paint once the gesture ends.
    const asyncComposite = _hasRetainedEffects()
      && !state.drawing
      && !state.moving
      && typeof Worker !== 'undefined'
      && typeof OffscreenCanvas !== 'undefined';
    if (asyncComposite && _asyncCompositeInFlight) {
      // A slider or drag can invalidate many frames before the worker finishes.
      // Keep one latest-generation rerender queued instead of spawning another
      // full-canvas worker for every input event.
      _renderGeneration.invalidate();
      _asyncCompositeQueued = true;
      state.documentRenderReady = false;
      return;
    }
    const render = _renderGeneration.begin();
    state.documentRenderReady = false;
    state.mainCtx.clearRect(0, 0, state.mainCanvas.width, state.mainCanvas.height);
    // Checkerboard background
    _drawCheckerboard(state.mainCtx, state.mainCanvas.width, state.mainCanvas.height);
    if (!state.documentCompositeCanvas) state.documentCompositeCanvas = document.createElement('canvas');
    const documentCanvas = state.documentCompositeCanvas;
    if (documentCanvas.width !== state.imgWidth || documentCanvas.height !== state.imgHeight) {
      documentCanvas.width = state.imgWidth;
      documentCanvas.height = state.imgHeight;
    }
    // Keep the last completed document visible while an async generation is
    // rendering. The new generation replaces it atomically when ready.
    if (asyncComposite && documentCanvas.width && documentCanvas.height) {
      state.mainCtx.drawImage(documentCanvas, 0, 0);
    }
    if (asyncComposite) {
      if (!_documentBackCanvas) _documentBackCanvas = document.createElement('canvas');
      const back = _documentBackCanvas;
      if (back.width !== documentCanvas.width || back.height !== documentCanvas.height) {
        back.width = documentCanvas.width;
        back.height = documentCanvas.height;
      }
      const copyBack = () => {
        const dctx = documentCanvas.getContext('2d');
        dctx.setTransform(1, 0, 0, 1, 0, 0);
        dctx.clearRect(0, 0, documentCanvas.width, documentCanvas.height);
        dctx.drawImage(back, 0, 0);
        _finishComposite(render, documentCanvas);
      };
      const renderPromise = _drawDocumentLayersAsync(back.getContext('2d'), render.isCurrent)
        .then(() => {
          if (!render.isCurrent()) return;
          copyBack();
        })
        .catch(() => {
          if (!render.isCurrent()) return;
          _drawDocumentLayers(back.getContext('2d'), render.isCurrent);
          copyBack();
        });
      const job = {};
      job.promise = renderPromise.then(() => {
        if (_asyncCompositeInFlight !== job) return;
        _asyncCompositeInFlight = null;
        if (_asyncCompositeQueued) {
          _asyncCompositeQueued = false;
          composite();
        }
      }, () => {
        if (_asyncCompositeInFlight !== job) return;
        _asyncCompositeInFlight = null;
        if (_asyncCompositeQueued) {
          _asyncCompositeQueued = false;
          composite();
        }
      });
      _asyncCompositeInFlight = job;
      return;
    }
    _drawDocumentLayers(documentCanvas.getContext('2d'), render.isCurrent);
    _finishComposite(render, documentCanvas);
  }

  function _toggleCompare() {
    if (!state.compareBaselineCanvas) {
      uiModule?.showToast?.('Compare is available after the document finishes loading');
      return;
    }
    state.compareActive = !state.compareActive;
    const button = document.getElementById('ge-compare-btn');
    if (button) {
      button.setAttribute('aria-pressed', state.compareActive ? 'true' : 'false');
      button.classList.toggle('active', state.compareActive);
      button.title = state.compareActive ? 'Show the current document' : 'Show the document before editing';
    }
    composite();
  }

  function _drawSnapGuides() {
    const ctx = state.mainCtx;
    ctx.save();
    ctx.strokeStyle = 'rgba(224, 108, 117, 0.85)';
    ctx.lineWidth = 1 / state.zoom;
    ctx.setLineDash([4 / state.zoom, 3 / state.zoom]);
    for (const g of state.activeSnapGuides) {
      ctx.beginPath();
      if (g.vertical) {
        ctx.moveTo(g.x, 0);
        ctx.lineTo(g.x, state.imgHeight);
      } else {
        ctx.moveTo(0, g.y);
        ctx.lineTo(state.imgWidth, g.y);
      }
      ctx.stroke();
    }
    ctx.restore();
  }

  // Draw the dim-everything-else + cleared-crop-window overlay for the
  // current `state.cropRect`. Shared by _continueCrop (live preview during drag)
  // and composite() (re-draw after canvas redraws while the crop is held).
  function _drawCropOverlay() {
    if (!state.cropRect || !state.mainCtx || !state.mainCanvas) return;
    const { x, y, w, h } = state.cropRect;
    state.mainCtx.fillStyle = 'rgba(0,0,0,0.4)';
    state.mainCtx.fillRect(0, 0, state.mainCanvas.width, state.mainCanvas.height);
    state.mainCtx.clearRect(x, y, w, h);
    state.mainCtx.save();
    state.mainCtx.beginPath();
    state.mainCtx.rect(x, y, w, h);
    state.mainCtx.clip();
    _drawCheckerboard(state.mainCtx, state.mainCanvas.width, state.mainCanvas.height);
    if (state.documentCompositeCanvas) state.mainCtx.drawImage(state.documentCompositeCanvas, 0, 0);
    state.mainCtx.globalAlpha = 1;
    state.mainCtx.restore();
    state.mainCtx.strokeStyle = '#fff';
    state.mainCtx.lineWidth = 1 / state.zoom;
    state.mainCtx.setLineDash([4 / state.zoom, 4 / state.zoom]);
    state.mainCtx.strokeRect(x, y, w, h);
    state.mainCtx.setLineDash([]);
  }

  // Screen-space dashed frame for the current crop rect. The crop overlay
  // above is painted on the image-sized main canvas, so a crop that reaches
  // past the image edge would be clipped there. This DOM frame draws the FULL
  // rect (including the part over the canvas-area padding) so the user can see
  // the region that will be ADDED when the crop expands the canvas.
  function _syncCropFrame() {
    const area = state.container?.querySelector('.ge-canvas-area');
    if (!area) return;
    const existing = area.querySelector('.ge-crop-frame');
    if (!state.cropRect || !state.mainCanvas) { if (existing) existing.remove(); return; }
    let el = existing;
    if (!el) { el = document.createElement('div'); el.className = 'ge-crop-frame'; area.appendChild(el); }
    const mRect = state.mainCanvas.getBoundingClientRect();
    const aRect = area.getBoundingClientRect();
    const scaleX = state.mainCanvas.width ? (mRect.width / state.mainCanvas.width) : 1;
    const scaleY = state.mainCanvas.height ? (mRect.height / state.mainCanvas.height) : 1;
    const { x, y, w, h } = state.cropRect;
    el.style.left = (mRect.left - aRect.left + x * scaleX) + 'px';
    el.style.top = (mRect.top - aRect.top + y * scaleY) + 'px';
    el.style.width = Math.max(0, w * scaleX) + 'px';
    el.style.height = Math.max(0, h * scaleY) + 'px';
  }

  function _resetCompositeState() {
    _renderGeneration.invalidate();
    _asyncCompositeQueued = false;
    _asyncCompositeInFlight = null;
  }

  return {
    renderLayerOutput: _renderLayerOutput,
    drawDocumentLayers: _drawDocumentLayers,
    flatten,
    composite,
    toggleCompare: _toggleCompare,
    syncCropFrame: _syncCropFrame,
    resetCompositeState: _resetCompositeState,
  };
}
