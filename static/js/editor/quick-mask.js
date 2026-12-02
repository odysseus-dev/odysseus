/**
 * Quick Mask of the image editor: its bar, turning the mode on and off, and
 * nudging the selection boundary with the arrow keys.
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions this code calls, and the `ui.js` module instance used
 * for toasts (passed in so this module does not import ui.js under a second
 * cache-busting URL). The nudge timer is private here; closeEditor clears it
 * through `resetSelectionNudge`.
 */
import { state } from './state.js';
import { translateSelectionMask as _translateSelectionMask } from './selection-mask.js';

export function createQuickMask({
  _clickToolButton,
  _selectionMaskAsDocument,
  composite,
  _saveState,
  uiModule,
}) {
  let _selectionNudgeTimer = null;
  let _selectionNudgeHistorySaved = false;

  function _buildQuickMaskBar() {
    const bar = document.createElement('div');
    bar.id = 'ge-quick-mask-bar';
    bar.className = 'ge-quick-mask-bar';
    bar.hidden = true;
    bar.innerHTML = `
    <span class="ge-quick-mask-label">Quick Mask</span>
    <div class="ge-quick-mask-tools" role="group" aria-label="Quick Mask brush mode">
      <button type="button" class="ge-quick-mask-tool active" data-tool="brush">Brush</button>
      <button type="button" class="ge-quick-mask-tool" data-tool="eraser">Erase</button>
    </div>
    <button type="button" class="ge-quick-mask-done">Done</button>`;
    bar.querySelectorAll('.ge-quick-mask-tool').forEach(button => {
      button.addEventListener('click', () => {
        bar.querySelectorAll('.ge-quick-mask-tool').forEach(item => item.classList.toggle('active', item === button));
        _clickToolButton(button.dataset.tool);
      });
    });
    bar.querySelector('.ge-quick-mask-done')?.addEventListener('click', () => _setQuickMaskActive(false));
    return bar;
  }

  function _setQuickMaskActive(active) {
    const next = !!active;
    if (next && !_selectionMaskAsDocument({ materializeLasso: true })) {
      uiModule?.showToast('Make a selection before using Quick Mask');
      return false;
    }
    state.quickMaskActive = next;
    state.wandMaskVisible = true;
    const bar = document.getElementById('ge-quick-mask-bar');
    if (bar) bar.hidden = !next;
    document.querySelectorAll('.ge-quick-mask-toggle').forEach(button => {
      button.classList.toggle('active', next);
      button.setAttribute('aria-pressed', next ? 'true' : 'false');
    });
    if (next) {
      bar?.querySelectorAll('.ge-quick-mask-tool').forEach(item => item.classList.toggle('active', item.dataset.tool === 'brush'));
      _clickToolButton('brush');
    }
    composite();
    return true;
  }

  function _toggleQuickMask() {
    return _setQuickMaskActive(!state.quickMaskActive);
  }

  function _nudgeSelectionBoundary(dx, dy) {
    const mask = _selectionMaskAsDocument({ materializeLasso: true });
    if (!mask) return false;
    if (!_selectionNudgeHistorySaved) {
      _saveState('Nudge selection boundary');
      _selectionNudgeHistorySaved = true;
    }
    state.wandMask = _translateSelectionMask(mask, dx, dy, state.imgWidth, state.imgHeight);
    state.wandMaskSpace = 'document';
    state.wandLastSeed = null;
    state.savedSelections = [];
    state.lastSelection = null;
    state.nextSavedSelectionId = 1;
    clearTimeout(_selectionNudgeTimer);
    _selectionNudgeTimer = setTimeout(() => { _selectionNudgeHistorySaved = false; }, 300);
    composite();
    return true;
  }

  function _resetSelectionNudge() {
    if (_selectionNudgeTimer) clearTimeout(_selectionNudgeTimer);
    _selectionNudgeTimer = null;
    _selectionNudgeHistorySaved = false;
  }

  return {
    buildQuickMaskBar: _buildQuickMaskBar,
    toggleQuickMask: _toggleQuickMask,
    nudgeSelectionBoundary: _nudgeSelectionBoundary,
    resetSelectionNudge: _resetSelectionNudge,
  };
}
