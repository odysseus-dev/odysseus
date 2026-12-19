/**
 * Selection state shown on the toolbar, the refine rows and the Fill item. Reads
 * the shared `state` store and the DOM; the factory takes the refresh of the saved
 * selections menu, which belongs to the open editor session.
 */
import { state } from './state.js';
import { getActiveMaskLayer as _getActiveMaskLayer } from './layer-model.js';

export function createToolClearIndicators({ _renderSavedSelectionsMenu }) {
  // Reveal/hide the small "X" badge on the Lasso, Wand, and SAM tool buttons
  // based on whether each tool currently holds a selection. Called from
  // anywhere selection state mutates (wand click, lasso close, undo, etc.).
  function _syncToolClearIndicators() {
    // Selection state drives:
    //   (1) the "from-selection" highlight on each layer's Add-mask btn
    //   (2) the visibility of the post-selection refine rows (Feather +
    //       Edge stroke) on the lasso / wand panels.
    //   (3) the topbar Fill button — visible whenever lasso/wand/active
    //       mask gives us a region to fill.
    const lassoHasSel = (state.lassoPoints.length >= 3 && !state.lassoActive)
      || (!!state.wandMask && state.selectionSource === 'lasso');
    const wandHasSel = !!state.wandMask;
    const hasMaskTarget = !!_getActiveMaskLayer();
    const hasSel = lassoHasSel || wandHasSel;
    _renderSavedSelectionsMenu?.();
    document.querySelectorAll('.ge-layer-mask-btn').forEach(b => {
      b.classList.toggle('from-selection', hasSel);
    });
    // Fill action now lives in the Image menu — enable when there's
    // something fillable (selection or active mask).
    const fillItem = document.getElementById('ge-image-action-fill');
    if (fillItem) {
      fillItem.disabled = !(hasSel || hasMaskTarget);
      fillItem.title = fillItem.disabled
        ? 'Make a selection or pick a mask first'
        : 'Fill the active selection / mask with the current color';
    }
    // Topbar Selection button only makes sense with an active selection.
    const edgeWrap = document.getElementById('ge-edge-wrap');
    if (edgeWrap) edgeWrap.hidden = !hasSel;
    const lFeather = document.getElementById('ge-lasso-refine-feather');
    const lGrow = document.getElementById('ge-lasso-refine-grow');
    if (lFeather) lFeather.style.display = lassoHasSel ? '' : 'none';
    if (lGrow) lGrow.style.display = lassoHasSel ? '' : 'none';
    const wFeather = document.getElementById('ge-wand-refine-feather');
    const wGrow = document.getElementById('ge-wand-refine-grow');
    if (wFeather) wFeather.style.display = wandHasSel ? '' : 'none';
    if (wGrow) wGrow.style.display = wandHasSel ? '' : 'none';
    if (!state.container) return;
    // Flyout-only tools (lasso / sam / quickselect / objectselect) carry
    // data-tool-option instead of data-tool, so match either attribute.
    const toolBtn = (id) => state.container.querySelector(
      `.ge-tool-btn[data-tool="${id}"], .ge-tool-btn[data-tool-option="${id}"]`);
    const marqueeBtn = toolBtn('marquee');
    const lassoBtn = toolBtn('lasso');
    const wandBtn  = toolBtn('wand');
    const samBtn   = toolBtn('sam');
    const quickSelectBtn = toolBtn('quickselect');
    const objectSelectBtn = toolBtn('objectselect');
    const inpaintBtn = toolBtn('inpaint');
    if (marqueeBtn) marqueeBtn.classList.toggle('has-selection', !!state.wandMask && state.selectionSource === 'marquee');
    if (lassoBtn) lassoBtn.classList.toggle('has-selection', lassoHasSel);
    if (wandBtn)  wandBtn.classList.toggle('has-selection', !!state.wandMask && state.selectionSource === 'wand');
    if (samBtn)   samBtn.classList.toggle('has-selection', !!state.wandMask && state.selectionSource === 'sam');
    if (quickSelectBtn) quickSelectBtn.classList.toggle('has-selection', !!state.wandMask && state.selectionSource === 'wand');
    if (objectSelectBtn) objectSelectBtn.classList.toggle('has-selection', !!state.wandMask && state.selectionSource === 'sam');
    // The Clear ✕ in the marquee / wand action rows lights up (accent) while a
    // selection is active, matching the tool-button badges above.
      state.container.querySelectorAll('#ge-marquee-clear, #ge-wand-clear, #ge-lasso-clear, #ge-sam-clear, #ge-quickselect-clear, #ge-objectselect-clear').forEach((btn) => {
      btn.classList.toggle('has-selection', !!state.wandMask);
    });
    // Inpaint no longer carries a clear-X badge; masks live as sub-layers
    // in the layer panel and are deleted from there.
    if (inpaintBtn) inpaintBtn.classList.remove('has-selection');
  }

  return {
    syncToolClearIndicators: _syncToolClearIndicators,
  };
}
