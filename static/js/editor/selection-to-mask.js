/**
 * Bakes the document selection into the active mask sub-layer, refined with the
 * wand panel's Feather and Edge stroke values.
 *
 * Reads the shared `state` store directly. The factory takes the coordinator
 * functions this calls and the `ui.js` module instance used for
 * toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL).
 */
import { state } from './state.js';
import { activeLayer, ensureActiveMaskLayer as _ensureActiveMaskLayer } from './layer-model.js';
import { selectionMaskToDocument as _selectionMaskToDocument } from './selection-mask.js';

export function createSelectionToMask({
  composite,
  _renderLayerPanel,
  uiModule,
}) {
  // Convert the wand selection into the inpaint mask, mirroring _lassoToMask.
  // Switches to the inpaint tool so the user sees the result right away.
  function _wandToMask() {
    if (!state.wandMask || !state.wandLayerId) return;
    const selectionLayer = state.layers.find(l => l.id === state.wandLayerId);
    const layer = activeLayer() || selectionLayer;
    if (!layer) return;
    const selectionOffset = selectionLayer
      ? (state.layerOffsets.get(selectionLayer.id) || { x: 0, y: 0 })
      : { x: 0, y: 0 };
    // Make the wand's parent active so the mask is attached to it, then
    // get-or-create a mask sub-layer on it. Repoint the global mask
    // plumbing at the new sub-layer's canvas/ctx.
    state.activeLayerId = layer.id;
    const mask = _ensureActiveMaskLayer();
    if (!mask) return;
    state.maskCanvas = mask.canvas;
    state.maskCtx = mask.ctx;
    // Refine the wand mask with the panel's Feather + Edge stroke values
    // before merging into the inpaint mask. Grow/shrink uses the same
    // blur+threshold dilate/erode as the lasso path; feather blurs the
    // result's alpha for a soft edge.
    const wFeather = parseInt(document.getElementById('ge-wand-feather')?.value || '0', 10);
    const wGrow = parseInt(document.getElementById('ge-wand-grow')?.value || '0', 10);
    let refinedWand = _selectionMaskToDocument(
      state.wandMask,
      state.wandMaskSpace || 'layer',
      selectionOffset,
      state.imgWidth,
      state.imgHeight,
    );
    if (wGrow !== 0) {
      const c = document.createElement('canvas');
      c.width = state.wandMask.width; c.height = state.wandMask.height;
      const bctx = c.getContext('2d');
      bctx.filter = `blur(${Math.abs(wGrow)}px)`;
      bctx.drawImage(state.wandMask, 0, 0);
      bctx.filter = 'none';
      const blurred = bctx.getImageData(0, 0, c.width, c.height).data;
      const out = bctx.createImageData(c.width, c.height);
      const od = out.data;
      const thr = wGrow > 0 ? 32 : 200;
      for (let i = 0; i < od.length; i += 4) {
        const a = blurred[i + 3] >= thr ? 255 : 0;
        od[i] = a; od[i + 1] = a; od[i + 2] = a; od[i + 3] = a;
      }
      bctx.putImageData(out, 0, 0);
      refinedWand = c;
    }
    if (wFeather > 0) {
      const c = document.createElement('canvas');
      c.width = refinedWand.width; c.height = refinedWand.height;
      const fctx = c.getContext('2d');
      fctx.filter = `blur(${wFeather}px)`;
      fctx.drawImage(refinedWand, 0, 0);
      fctx.filter = 'none';
      refinedWand = c;
    }
    // Draw the refined wand mask into the inpaint mask canvas at the
    // layer's offset. OR-like merge: any painted pixel in the wand mask
    // is added to the inpaint mask (max alpha wins). Matches the lasso
    // path's semantics.
    const tmp = document.createElement('canvas');
    tmp.width = state.maskCanvas.width;
    tmp.height = state.maskCanvas.height;
    const tctx = tmp.getContext('2d');
    tctx.drawImage(refinedWand, 0, 0);
    const incoming = tctx.getImageData(0, 0, tmp.width, tmp.height);
    const cur = state.maskCtx.getImageData(0, 0, state.maskCanvas.width, state.maskCanvas.height);
    for (let i = 0; i < incoming.data.length; i += 4) {
      if (incoming.data[i + 3] > cur.data[i + 3]) {
        cur.data[i]     = 255;
        cur.data[i + 1] = 255;
        cur.data[i + 2] = 255;
        cur.data[i + 3] = incoming.data[i + 3];
      }
    }
    state.maskCtx.putImageData(cur, 0, 0);
    // Stay on the Wand tool — just bake the selection into the mask.
    // Clear the wand selection so a re-click starts fresh (and the red
    // overlay doesn't double up over the inpaint-mask red tint).
    state.wandMask = null;
    state.wandLayerId = null;
    state.wandMaskSpace = 'layer';
    state.selectionSource = null;
    state.wandLastSeed = null;
    mask.visible = true;
    layer.activeMaskId = mask.id;
    state.maskVisible = true;
    composite();
    _renderLayerPanel();
    if (uiModule) uiModule.showToast('Selection added to mask');
  }

  return {
    wandToMask: _wandToMask,
  };
}
