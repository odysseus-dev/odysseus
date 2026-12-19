/**
 * Crop commands for the image editor: the floating Apply panel (size preset,
 * W x H fields, Apply and close), the cancel path shared by Escape and the
 * tool switch, and the crop itself. The drag gesture lives in tools/crop.js.
 *
 * Reads and writes the shared `state` store directly (`cropRect`, `cropStart`
 * and `cropEnd`). The factory takes the crop tool and the coordinator
 * functions these commands still call.
 *
 * @param {{
 *   _cropTool:         { reset: () => void },
 *   composite:         () => void,
 *   _saveState:        (label: string) => void,
 *   _renderLayerPanel: () => void,
 *   _schedulePersist:  () => void,
 *   _fitZoom:          () => void,
 * }} deps
 */
import { state } from './state.js';
import { cropDocument as _cropDocument } from './document-geometry.js';

export function createCropCommands({
  _cropTool,
  composite,
  _saveState,
  _renderLayerPanel,
  _schedulePersist,
  _fitZoom,
}) {
  function _cancelCrop(reason = 'cancel') {
    if (!state.cropRect && !state.cropping && !state.cropMoving) return false;
    // Remove the crop entirely (same as the Apply-panel ×). cancel() only aborts
    // an in-flight gesture and restores the previous rect, so it is a no-op once
    // the draw gesture has committed — reset() always clears the rect.
    _cropTool.reset();
    const panel = state.container?.querySelector('.ge-crop-apply');
    if (panel) panel.remove();
    return true;
  }

  function _showCropApply() {
    let pop = state.container.querySelector('.ge-crop-apply');
    if (pop) pop.remove();
    // A small floating panel: W × H inputs and the Apply button.
    pop = document.createElement('div');
    pop.className = 'ge-crop-apply';
    pop.innerHTML = `
    <button type="button" class="ge-crop-close" title="Cancel crop" aria-label="Cancel crop"><span class="ge-crop-close-x" aria-hidden="true">&times;</span></button>
    <select class="ge-crop-size-preset" title="Standard crop size" aria-label="Standard crop size">
      <option value="custom">Custom</option>
      <option value="1080x1080">1080 × 1080</option>
      <option value="1080x1350">1080 × 1350</option>
      <option value="1080x1920">1080 × 1920</option>
      <option value="1200x630">1200 × 630</option>
      <option value="1280x720">1280 × 720</option>
      <option value="1920x1080">1920 × 1080</option>
      <option value="2048x1536">2048 × 1536</option>
      <option value="3000x2400">3000 × 2400</option>
      <option value="4000x3000">4000 × 3000</option>
      <option value="original">Original</option>
    </select>
    <input type="number" class="ge-crop-w" min="1" max="20000" value="${Math.round(state.cropRect.w)}" title="Width">
    <span class="ge-crop-x">×</span>
    <input type="number" class="ge-crop-h" min="1" max="20000" value="${Math.round(state.cropRect.h)}" title="Height">
    <button class="ge-crop-apply-btn">Apply</button>
  `;
    const area = state.container.querySelector('.ge-canvas-area');
    if (!area || !state.cropRect || !state.mainCanvas) return;
    area.appendChild(pop);

    // Full teardown, not cancel(): the draw gesture already committed in
    // end(), so gesture.cancel() is a no-op and would leave the rect behind.
    pop.querySelector('.ge-crop-close').addEventListener('click', () => _cropTool.reset());
    pop.querySelector('.ge-crop-apply-btn').addEventListener('click', () => _applyCrop());
    // Editing W/H updates the crop rect anchored at its top-left so the
    // user sees the dimensions live in the overlay.
    const wInput = pop.querySelector('.ge-crop-w');
    const hInput = pop.querySelector('.ge-crop-h');
    const sizeSel = pop.querySelector('.ge-crop-size-preset');
    const onSize = () => {
      if (!state.cropRect) return;
      const w = Math.max(1, parseInt(wInput.value, 10) || state.cropRect.w);
      const h = Math.max(1, parseInt(hInput.value, 10) || state.cropRect.h);
      state.cropRect = { ...state.cropRect, w, h };
      if (sizeSel) sizeSel.value = 'custom';
      composite();
    };
    wInput.addEventListener('input', onSize);
    hInput.addEventListener('input', onSize);
    // Standard-size dropdown: sets the crop rect to a fixed pixel size (or the
    // original image size), anchored at the rect's top-left. Choosing a size
    // that exceeds the image is fine — Apply expands the canvas there.
    sizeSel?.addEventListener('change', () => {
      if (!state.cropRect) return;
      const v = sizeSel.value;
      let w;
      let h;
      if (v === 'original') { w = state.imgWidth; h = state.imgHeight; }
      else {
        const m = /^(\d+)x(\d+)$/.exec(v);
        if (!m) return;
        w = Number(m[1]); h = Number(m[2]);
      }
      state.cropRect = { ...state.cropRect, w, h };
      state.cropStart = { x: state.cropRect.x, y: state.cropRect.y };
      state.cropEnd = { x: state.cropRect.x + w, y: state.cropRect.y + h };
      wInput.value = Math.round(w);
      hInput.value = Math.round(h);
      composite();
    });
    // Enter in either field triggers apply.
    [wInput, hInput].forEach(inp => {
      inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') _applyCrop(); });
    });

    // Position the panel just outside the bottom-right corner of the
    // crop rectangle (where the user finished dragging), in area coords.
    const canvasRect = state.mainCanvas.getBoundingClientRect();
    const areaRect = area.getBoundingClientRect();
    const scaleX = canvasRect.width / state.mainCanvas.width;
    const scaleY = canvasRect.height / state.mainCanvas.height;
    const localX = (canvasRect.left - areaRect.left) + (state.cropRect.x + state.cropRect.w) * scaleX;
    const localY = (canvasRect.top - areaRect.top) + (state.cropRect.y + state.cropRect.h) * scaleY;
    pop.style.position = 'absolute';
    pop.style.left = (localX + 6) + 'px';
    pop.style.top = (localY + 6) + 'px';
    // Clamp inside the CANVAS image bounds (not just the canvas-area) so
    // the panel doesn't sit on the dark padding around the canvas — it
    // stays anchored over the actual image.
    requestAnimationFrame(() => {
      const bRect = pop.getBoundingClientRect();
      const canvasLeft = canvasRect.left - areaRect.left;
      const canvasTop = canvasRect.top - areaRect.top;
      const canvasRight = canvasLeft + canvasRect.width;
      const canvasBottom = canvasTop + canvasRect.height;
      let nx = parseFloat(pop.style.left) || 0;
      let ny = parseFloat(pop.style.top) || 0;
      if (nx + bRect.width > canvasRight - 4) nx = canvasRight - bRect.width - 4;
      if (ny + bRect.height > canvasBottom - 4) ny = canvasBottom - bRect.height - 4;
      nx = Math.max(canvasLeft + 4, nx);
      ny = Math.max(canvasTop + 4, ny);
      pop.style.left = nx + 'px';
      pop.style.top = ny + 'px';
    });
  }

  function _applyCrop() {
    if (!state.cropRect) return;
    _saveState('Crop');
    _cropDocument(state, state.cropRect);
    const btn = state.container.querySelector('.ge-crop-apply');
    if (btn) btn.remove();
    composite();
    _renderLayerPanel();
    _schedulePersist();
    _fitZoom();
  }

  return {
    cancelCrop: _cancelCrop,
    showCropApply: _showCropApply,
    applyCrop: _applyCrop,
  };
}
