/**
 * Tool rail of the image editor: builds the toolbar and runs the tool switch,
 * which ends the gesture of the previous tool, shows the options of the new one
 * and sets the canvas cursor.
 *
 * Reads and writes the shared `state` store directly. The options bar, the dock,
 * canvas navigation and the text editor are created after the toolbar, so they
 * come in through getters that are read when a tool is picked.
 */
import { buildToolbar as _buildToolbar, TOOLS as _TOOLS } from './build/toolbar.js?v=20261010brushpresets';
import { renderOptionsBar as _renderOptionsBar } from './build/options-bar.js?v=20261231release104';
import { state } from './state.js';
import { positionInpaintPanel as _positionInpaintPanel } from './inpaint-popover.js';
import { syncShapeControls as _syncShapeControls } from './shape-controls.js';
import { syncTextControls as _syncTextControls } from './text-controls.js';
import {
  activeParentLayer as _activeParentLayer,
  getActiveMaskLayer as _getActiveMaskLayer,
  ensureActiveMaskLayer as _ensureActiveMaskLayer,
} from './layer-model.js';

// Inpaint uses a much bigger default brush — when the user enters
// the inpaint tool for the first time in this editor session we bump
// the slider to this value (without touching other tools).
const _INPAINT_DEFAULT_BRUSH = 100;

export function wireToolbar({
  signal,
  _wandClear,
  _openSamPrompt,
  _syncToolClearIndicators,
  _penTool,
  _strokeTool,
  _cropTool,
  _marqueeTool,
  _quickSelectTool,
  _objectSelectTool,
  _gradientTool,
  _transformDragTool,
  _confirmTransform,
  _pixelPaintTools,
  _offerRasterizeForTool,
  _startTransform,
  _wirePathControls,
  _layerGeometry,
  _wandToMask,
  _renderLayerPanel,
  _checkRembgInstalled,
  composite,
  _maybeShowTransformHint,
  getOptionsBar,
  getDock,
  getCanvasNavigation,
  getTextEditor,
}) {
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
      if (toolId !== 'text' && getTextEditor()?.isOpen()) getTextEditor().close(true);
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
      const controls = document.querySelector('.ge-controls');
      if (controls) {
        if (reactivated && window.innerWidth <= 820) controls.classList.toggle('dismissed');
        else controls.classList.remove('dismissed');
      }
      // On mobile, picking a tool that's about to SHOW its controls
      // panel auto-minimises the layers sheet so the controls aren't
      // covered. Swiping the layers handle back up restores it.
      const isMobile = window.innerWidth <= 820;
      const hasToolControls = ['move', 'transform', 'brush', 'pixel', 'gradient', 'bucket', 'magiceraser', 'crop', 'eraser', 'clone', 'heal', 'historybrush', 'smudge', 'dodge', 'burn', 'liquify', 'eyedropper', 'text', 'shape', 'path', 'marquee', 'lasso', 'pen', 'quickselect', 'objectselect', 'wand', 'inpaint', 'sam'].includes(toolId);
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
      _renderOptionsBar(getOptionsBar(), state.tool);
      // The mirror lines are only drawn for painting tools.
      if (state.paintSymmetry !== 'off' && state.mainCanvas) composite();
      // Desktop dock: Move/Transform drive the Position X/Y/W/H fields that
      // now live in the Properties panel, so reveal them. (Tool Options is
      // no longer a dock panel — it renders in the options bar.)
      if (getDock() && (toolId === 'move' || toolId === 'transform')) getDock().show('properties');
      // Activate drag-resize handles when picking the Resize tool
      if (toolId === 'transform' && !state.transformActive) {
        _startTransform();
        _maybeShowTransformHint();
      }
      // Show/hide brush controls. Brush, Eraser AND Clone use the
      // shared size+color row; Inpaint has its OWN size slider.
      const brushControls = document.getElementById('ge-brush-controls');
      const needsBrush = ['brush', 'pixel', 'eraser', 'clone', 'heal', 'historybrush', 'smudge', 'dodge', 'burn'].includes(toolId);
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
      if (colorRow) colorRow.style.display = ['eraser', 'clone', 'heal', 'historybrush', 'smudge', 'dodge', 'burn', 'liquify'].includes(toolId) ? 'none' : '';
      const colorLabel = colorRow?.querySelector('label');
      if (colorLabel) colorLabel.textContent = 'Color';
      // Secondary modifiers stay in More; brush softness remains in the main
      // strip. Only the active tool's secondary group is shown.
      const strokeTool = ['brush', 'pixel', 'dodge', 'burn', 'historybrush'].includes(toolId) ? 'brush'
        : toolId === 'eraser' ? 'eraser'
          : (toolId === 'clone' || toolId === 'heal') ? 'clone'
            : toolId === 'smudge' ? 'smudge'
              : '';
      document.querySelectorAll('#ge-brush-more-menu [data-stroke-tool]').forEach((row) => {
        row.style.display = row.dataset.strokeTool === strokeTool ? '' : 'none';
      });
      const dodgeBurnRow = document.getElementById('ge-dodgeburn-intensity-row');
      const brushSoftnessRow = document.getElementById('ge-brush-softness-row');
      if (brushSoftnessRow) brushSoftnessRow.style.display = ['brush', 'dodge', 'burn', 'historybrush'].includes(toolId) ? '' : 'none';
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
      if (bucketSection) {
        bucketSection.style.display = ['bucket', 'magiceraser'].includes(toolId) ? '' : 'none';
        const bucketTitle = bucketSection.querySelector('.ge-section-title');
        if (bucketTitle) bucketTitle.textContent = _TOOLS[toolId]?.label || 'Paint Bucket';
      }
      const symmetryRow = document.getElementById('ge-symmetry-row');
      if (symmetryRow) symmetryRow.style.display = ['brush', 'pixel', 'eraser', 'dodge', 'burn'].includes(toolId) ? '' : 'none';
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
      const styleSection = document.getElementById('ge-style-section');
      if (styleSection) styleSection.style.display = state.tool === 'style' ? '' : 'none';
      // Toggle cursor — hide native cursor for tools that draw via our
      // own circle overlay (brush/eraser/inpaint/lasso); for other tools
      // pick a cursor that matches the tool's affordance.
      const useCircle = ['brush', 'pixel', 'eraser', 'inpaint', 'lasso', 'clone', 'heal', 'historybrush', 'smudge', 'dodge', 'burn', 'liquify'].includes(state.tool);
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
        else if (state.tool === 'hand' || state.tool === 'rotateview') cursor = 'grab';
        else if (state.tool === 'transform') cursor = 'default';
        else if (state.tool === 'zoom') cursor = 'zoom-in';
        else if (useCircle) cursor = 'none';
        state.mainCanvas.style.cursor = cursor;
      }
      if (state.cursorEl) state.cursorEl.style.display = useCircle ? '' : 'none';
      getCanvasNavigation()?.updateCursor();
      composite();
    },
  });
  return { toolbar, toolKeyMap: _toolKeyMap };
}
