/**
 * Pointer dispatch of the canvas (begin, continue, end) into the active tool, and
 * the brush cursor overlay that follows the pointer.
 *
 * The cursor only touches the shared `state` store and the DOM; `resetBrushCursor`
 * drops its pending frame and cached rect when the editor closes. The factory
 * takes the tools and the coordinator functions the dispatch calls.
 */
import { canvasFrame } from './view-rotation.js';
import { state } from './state.js';
import { canvasCoords as _canvasCoords, invalidateCanvasCoordsCache } from './canvas-coords.js';
import { isCursorLoupeVisible as _isCursorLoupeVisible, setCursorLoupe as _setCursorLoupe } from './cursor-loupe.js';
import {
  allLayerIdsInGroup as _allLayerIdsInGroup,
  groupAncestors as _groupAncestors,
  groupForLayer as _groupForLayer,
  isLayerEffectivelyLocked as _isLayerEffectivelyLocked,
  isLayerPositionLocked as _isLayerPositionLocked,
} from './layer-groups.js';
import { pickTopmostLayerAt as _pickTopmostLayerAt } from './layer-hit-test.js';
import { activeLayer, activeParentLayer as _activeParentLayer, getActiveMaskLayer as _getActiveMaskLayer } from './layer-model.js';
import { ALT_EYEDROPPER_TOOLS as _altEyedropperTools } from './tools/eyedropper.js';

let _lastCursorRect = null;
let _lastCursorRectTime = 0;

let _cursorRaf = null;
let _pendingCursorEvent = null;

const _cursorOverlayTools = new Set([
  'eraser', 'pixel', 'inpaint', 'lasso', 'brush', 'clone', 'heal',
  'historybrush', 'smudge', 'dodge', 'burn', 'liquify', 'quickselect', 'objectselect'
]);

function _invalidateCoordsCaches() {
  invalidateCanvasCoordsCache();
  _lastCursorRect = null;
  _lastCursorRectTime = 0;
}

function _updateBrushCursor(e) {
  if (!state.mainCanvas) return;
  const now = performance.now();
  let rect;
  if (_lastCursorRect && (state.drawing || (now - _lastCursorRectTime < 32))) {
    rect = _lastCursorRect;
  } else {
    rect = canvasFrame(state.mainCanvas);
    _lastCursorRect = rect;
    _lastCursorRectTime = now;
  }
  const clientX = e.touches ? e.touches[0].clientX : e.clientX;
  const clientY = e.touches ? e.touches[0].clientY : e.clientY;

  if (!Number.isFinite(clientX) || !Number.isFinite(clientY)) return;

  if (!state.cursorEl) {
    let layer = document.getElementById('ge-cursor-layer');
    if (!layer) {
      layer = document.createElement('div');
      layer.id = 'ge-cursor-layer';
      layer.style.cssText = 'position:fixed;inset:0;pointer-events:none;contain:strict;z-index:2147483647;';
      document.body.appendChild(layer);
    }
    state.cursorEl = document.createElement('div');
    state.cursorEl.className = 'ge-brush-cursor';
    layer.appendChild(state.cursorEl);
  }

  // Lasso uses the feather radius (or a sensible default) so the circle
  // shows the area that will be selected. Other tools use the brush size.
  let basePx;
  if (state.tool === 'lasso') {
    const f = parseInt(document.getElementById('ge-lasso-feather')?.value || '0');
    basePx = Math.max(10, f * 2);
  } else if (state.tool === 'liquify') {
    basePx = Number(state.liquifySize) || 120;
  } else {
    basePx = state.brushSize;
  }
  // The pixel brush draws hard integer squares, so show a square cursor and
  // snap the preview to whole pixels.
  const pixelBrush = state.tool === 'pixel' || (!!state.brushPixel && (state.tool === 'brush' || state.tool === 'eraser'));
  if (pixelBrush) basePx = Math.max(1, Math.round(basePx));
  // Use the canvas's real rendered scale. This stays accurate when fit-to-view
  // or responsive layout changes the canvas independently of nominal zoom.
  const diameterX = basePx * (rect.width / Math.max(1, state.mainCanvas.width));
  const diameterY = basePx * (rect.height / Math.max(1, state.mainCanvas.height));
  if (state._lastCursorDiameterX !== diameterX || state._lastCursorDiameterY !== diameterY) {
    state._lastCursorDiameterX = diameterX;
    state._lastCursorDiameterY = diameterY;
    state.cursorEl.style.width = diameterX + 'px';
    state.cursorEl.style.height = diameterY + 'px';
  }
  state.cursorEl.classList.toggle('ge-brush-cursor--pixel', pixelBrush);
  // Updating an inline style on every move invalidates document-wide :has()
  // selectors. A paused animation keeps the same transform in the rendering
  // pipeline without mutating the cursor's style attribute on every frame.
  const cursorTransform = `translate3d(${clientX - diameterX / 2}px, ${clientY - diameterY / 2}px, 0)${pixelBrush && state.viewAngle ? ` rotate(${state.viewAngle}deg)` : ''}`;
  if (!state.cursorEl._positionAnimation || state.cursorEl._positionAnimation.playState === 'idle') {
    state.cursorEl._positionAnimation = state.cursorEl.animate(
      [{ transform: cursorTransform }, { transform: cursorTransform }],
      { duration: 1, fill: 'both' },
    );
    state.cursorEl._positionAnimation.pause();
    state.cursorEl._positionAnimation.currentTime = 0;
  } else {
    state.cursorEl._positionAnimation.effect.setKeyframes([{ transform: cursorTransform }, { transform: cursorTransform }]);
  }
  if (state.cursorEl.style.display !== 'block') {
    state.cursorEl.style.display = 'block';
  }
  state.cursorClientX = clientX;
  state.cursorClientY = clientY;
  if (!state.drawing) {
    state.cursorEl.dataset.clientX = String(clientX);
    state.cursorEl.dataset.clientY = String(clientY);
  }
  if (state.tool === 'inpaint') {
    // Visual cue for paint vs erase mode. Ctrl+Alt held mid-hover also
    // flips the cursor so the user sees the effective mode before they
    // click. Red = paint mask, white-dashed = erase mask.
    const flip = e && e.ctrlKey && e.altKey;
    const eraseEffective = flip ? !state.inpaintEraseMode : state.inpaintEraseMode;
    if (eraseEffective) {
      state.cursorEl.style.borderColor = 'rgba(255,255,255,0.9)';
      state.cursorEl.style.background = 'rgba(255,255,255,0.10)';
      state.cursorEl.style.borderStyle = 'dashed';
    } else {
      state.cursorEl.style.borderColor = 'rgba(255,80,80,0.8)';
      state.cursorEl.style.background = 'rgba(255,50,50,0.25)';
      state.cursorEl.style.borderStyle = 'solid';
    }
  } else if (state.tool === 'lasso') {
    state.cursorEl.style.borderColor = 'rgba(255,255,255,0.85)';
    state.cursorEl.style.background = 'rgba(0,0,0,0.15)';
    state.cursorEl.style.borderStyle = 'solid';
  } else {
    const borderColor = state.tool === 'eraser' ? 'rgba(255,255,255,0.6)' : state.color;
    if (state._lastCursorBorderColor !== borderColor) {
      state._lastCursorBorderColor = borderColor;
      state.cursorEl.style.borderColor = borderColor;
      state.cursorEl.style.background = 'transparent';
      state.cursorEl.style.borderStyle = 'solid';
    }
  }
}

function resetBrushCursor() {
  if (_cursorRaf) { cancelAnimationFrame(_cursorRaf); _cursorRaf = null; }
  _pendingCursorEvent = null;
  _lastCursorRect = null;
}

export function createDrawDispatch({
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
}) {
  function _pickLayerAtEvent(e) {
    const point = _canvasCoords(e, state.mainCanvas);
    if (!point) return null;
    // Walk front-to-back and inspect rendered alpha, so retained text/shapes,
    // masks, and ordinary raster layers share the same hit-test semantics.
    return _pickTopmostLayerAt({
      layers: state.layers,
      point,
      isHidden: layer => {
        const parentGroup = (state.layerGroups || []).find(group => (group.layerIds || []).includes(layer.id));
        return !!(parentGroup && _groupAncestors(state, parentGroup, { includeSelf: true }).some(group => group.visible === false));
      },
      // Auto-select only picks position-unlocked layers (Photoshop behaviour).
      isLocked: layer => _isLayerPositionLocked(state, layer),
      getOffset: layer => state.layerOffsets.get(layer.id) || { x: 0, y: 0 },
      sampleAlpha: (layer, x, y) => {
        const rendered = _renderLayerOutput(layer);
        if (!rendered || x >= rendered.width || y >= rendered.height) return null;
        return rendered.getContext('2d', { willReadFrequently: true })
          .getImageData(x, y, 1, 1).data[3];
      },
    });
  }

  function _beginDraw(e) {
    if (state.tool === 'rotateview') return;
    if (state.mainCanvas) {
      // Prime canvas rect and cursor rect once before stroke begins
      // to avoid synchronous layout reads during pointermove.
      _canvasCoords(e, state.mainCanvas);
      const now = performance.now();
      _lastCursorRect = canvasFrame(state.mainCanvas);
      _lastCursorRectTime = now;
    }
    // Move-tool auto-select (Photoshop parity): when the Auto-Select option is
    // on — or Ctrl/Cmd is held for a one-off — pick the topmost visible,
    // position-unlocked layer under the pointer before the drag. If the picked
    // layer is already in the current selection we leave the selection alone so
    // dragging a multi-layer / group selection moves every selected layer.
    if (state.tool === 'move') {
      const autoOn = !!state.autoSelectLayer || e.ctrlKey || e.metaKey;
      if (autoOn) {
        const picked = _pickLayerAtEvent(e);
        if (picked) {
          if (state.autoSelectTarget === 'group') {
            const direct = _groupForLayer(state, picked.id);
            const ancestors = direct ? _groupAncestors(state, direct, { includeSelf: true }) : [];
            const topGroup = ancestors.length ? ancestors[ancestors.length - 1] : null;
            if (topGroup) {
              state.activeGroupId = topGroup.id;
              state.activeLayerId = picked.id;
              state.selectedLayerIds = _allLayerIdsInGroup(state, topGroup);
              _renderLayerPanel();
              _syncToolClearIndicators();
            }
          } else {
            const alreadySelected = (state.selectedLayerIds || []).includes(picked.id);
            if (!alreadySelected && picked.id !== state.activeLayerId) {
              state.activeLayerId = picked.id;
              state.selectedLayerIds = [picked.id];
              state.activeGroupId = null;
              _renderLayerPanel();
              _syncToolClearIndicators();
            }
          }
        }
      }
    }
    // Fall back to the parent resolver so a stale activeLayerId doesn't
    // block strokes when there ARE layers present.
    const layer = activeLayer() || _activeParentLayer();
    // Photoshop parity: hold Alt with a paint tool to borrow the eyedropper — the
    // press samples a colour instead of painting.
    if (e.altKey && _altEyedropperTools.has(state.tool)) {
      _setCursorLoupe(true, e);
      _eyedropperTool.pick(e);
      return;
    }
    if (_pixelPaintTools.has(state.tool) && !_getActiveMaskLayer() && !state.quickMaskActive &&
        ['text', 'shape', 'placed'].includes(layer?.kind)) {
      // Paint tools need pixels: prompt for confirmation before destructive rasterization.
      // If user cancels, editable text/shape/placed layer is preserved intact.
      // If user accepts, layer is converted with an undo boundary so it can be reverted.
      void _confirmRasterizeLayer(layer);
      return;
    }
    // Transform-tool drag (handle grab or move-fallback) — handler in
    // editor/tools/transform-drag.js.
    if (_transformDragTool.tryBegin(e)) return;
    // Magic wand is selection-only — works even on locked layers because
    // it doesn't mutate the layer until an action (Erase/Copy) is taken.
    // Full implementation in editor/tools/wand.js.
    if (state.tool === 'zoom') return _zoomToolClick(e);
    if (state.tool === 'wand') return _wandTool.click(e);
    if (state.tool === 'sam') return _runSamSelection(e);
    if (state.tool === 'text') return _placeText(e);
    if (state.tool === 'shape') return _beginShape(e);
    if (state.tool === 'eyedropper') { _setCursorLoupe(true, e); return _eyedropperTool.pick(e); }
    if (state.tool === 'gradient') return _gradientTool.begin(e);
    if (state.tool === 'marquee') return _marqueeTool.begin(e);
    if (state.tool === 'pen') return _penTool.begin(e);
    if (state.tool === 'path') return _pathTool.begin(e);
    // Inpaint can create its own layer + mask on the fly, so skip the
    // "no active layer → bail" gate for it specifically.
    const activeMask = _getActiveMaskLayer();
    const activeGroup = (state.layerGroups || []).find(group => group.id === state.activeGroupId);
    const groupMaskLocked = activeMask?.mode === 'group' && activeGroup
      ? activeGroup.locked || _groupAncestors(state, activeGroup).some(group => group.locked)
      : null;
    if (state.tool !== 'inpaint' && (!layer || (groupMaskLocked ?? _isLayerEffectivelyLocked(state, layer)))) return;
    // Keep activeLayerId in sync so downstream lookups resolve.
    if (layer && state.activeLayerId !== layer.id) state.activeLayerId = layer.id;
    if (state.tool === 'move') return _beginMove(e);
    if (state.tool === 'crop') return _beginCrop(e);
    if (state.tool === 'bucket') return _bucketTool.fill(e);
    if (state.tool === 'magiceraser') return _bucketTool.fill(e, { erase: true });
    if (state.tool === 'lasso') return _beginLasso(e);
    if (state.tool === 'quickselect') return _quickSelectTool.begin(e);
    if (state.tool === 'objectselect') return _objectSelectTool.begin(e);
    if (state.tool === 'patch') return _patchTool.begin(e);
    // Clone-stamp — source pick + stroke start. Full implementation in
    // editor/tools/clone.js; per-sample stamping continues through the
    // shared `_strokeTo` pipeline below.
    if (state.tool === 'clone' || state.tool === 'heal') return _cloneTool.begin(e);
    if (state.tool === 'liquify') return _liquifyTool.begin(e);
    // Brush / Eraser / Inpaint share a stroke pipeline — handler in
    // editor/tools/stroke.js. Returns true for those tools, false
    // otherwise (any other tool that reached here is a no-op).
    _strokeTool.tryBegin(e);
  }

  function _continueDraw(e) {
    if (state.tool === 'pen') return _penTool.drag(e);
    if (state.tool === 'path') return _pathTool.drag(e);
    if (state.tool === 'liquify') {
      // Liquify hides the native cursor, so keep the size circle following the
      // pointer here; the early return below would otherwise skip the hover pass.
      const overCanvas = state.mainCanvas && e.target === state.mainCanvas;
      if (overCanvas) _updateBrushCursor(e);
      else if (state.cursorEl) state.cursorEl.style.display = 'none';
      return _liquifyTool.drag(e);
    }
    // _continueDraw is now bound to the window so drags can extend past
    // the canvas. The brush-cursor overlay should only follow the cursor
    // when it's actually over the canvas, otherwise hide it.
    const overCanvas = state.mainCanvas && e.target === state.mainCanvas;
    if (state.tool === 'eyedropper' && overCanvas) _eyedropperTool.preview(e);
    if (_cursorOverlayTools.has(state.tool) && state.mainCanvas) {
      const syncCursor = () => {
        if (!overCanvas) {
          if (state.cursorEl) state.cursorEl.style.display = 'none';
          return;
        }
        if (state.drawing) {
          _pendingCursorEvent = e;
          if (!_cursorRaf) {
            _cursorRaf = requestAnimationFrame(() => {
              _cursorRaf = null;
              if (_pendingCursorEvent) {
                _updateBrushCursor(_pendingCursorEvent);
                _pendingCursorEvent = null;
              }
            });
          }
        } else {
          _updateBrushCursor(e);
        }
      };
      // Mid-stroke, move the cursor only after the stroke has sampled the canvas
      // rect: a style write first forces a synchronous style + layout pass of the
      // whole editor on every pointer move, which made long strokes lag.
      if (state.drawing) {
        try { return _continueDrawTools(e); } finally { syncCursor(); }
      }
      syncCursor();
    }
    return _continueDrawTools(e);
  }

  function _continueDrawTools(e) {
    if (state.drawing) return _strokeTool.tryContinue(e);
    // Transform-tool hover-cursor + handle drag — handler in
    // editor/tools/transform-drag.js. Returns true when the drag is
    // consuming the event (rotation / resize); the hover-cursor pass
    // returns false so the dispatcher can still fall through to other
    // tools that share the canvas hover (none currently, but kept for
    // future-proofing).
    if (_transformDragTool.tryContinue(e)) return;
    if (_hasShapeDraft()) return _continueShape(e);
    if (state.gradientActive) return _gradientTool.drag(e);
    if (state.marqueeActive || state.selectionMoving) return _marqueeTool.drag(e);
    if (state.lassoActive) return _continueLasso(e);
    if (state.tool === 'quickselect') return _quickSelectTool.drag(e);
    if (state.tool === 'objectselect') return _objectSelectTool.drag(e);
    if (state.tool === 'patch') return _patchTool.drag(e);
    if (state.moving) return _continueMove(e);
    if (state.cropping || state.cropMoving) return _continueCrop(e);
  }

  function _endDraw(e) {
    if (_cursorRaf) { cancelAnimationFrame(_cursorRaf); _cursorRaf = null; }
    if (_pendingCursorEvent) { _updateBrushCursor(_pendingCursorEvent); _pendingCursorEvent = null; }
    if (_isCursorLoupeVisible()) _setCursorLoupe(false);
    if (state.tool === 'pen') return _penTool.end();
    if (state.tool === 'path') return _pathTool.end(e);
    if (state.tool === 'liquify') return _liquifyTool.end(e);
    // Transform-tool drag end — handler in editor/tools/transform-drag.js.
    if (_transformDragTool.tryEnd(e)) return;
    if (_hasShapeDraft()) return _endShape(e);
    if (state.gradientActive) return _gradientTool.end(e);
    if (state.marqueeActive || state.selectionMoving) return _marqueeTool.end(e);
    if (state.lassoActive) return _endLasso();
    if (state.tool === 'quickselect') return _quickSelectTool.end(e);
    if (state.tool === 'objectselect') return _objectSelectTool.end(e);
    if (state.tool === 'patch') return _patchTool.end(e);
    if (state.moving) return _endMove();
    if (state.cropping || state.cropMoving) return _endCrop(e);
    // Stroke end (brush / eraser / inpaint / clone) — handler in
    // editor/tools/stroke.js.
    _strokeTool.tryEnd(e);
    _invalidateCoordsCaches();
  }

  return {
    beginDraw: _beginDraw,
    continueDraw: _continueDraw,
    endDraw: _endDraw,
  };
}

export {
  _invalidateCoordsCaches as invalidateCoordsCaches,
  _updateBrushCursor as updateBrushCursor,
  resetBrushCursor,
};
