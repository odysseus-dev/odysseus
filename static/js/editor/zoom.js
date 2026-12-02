/**
 * Zoom of the image editor: fit zoom, applying the current zoom to the canvas
 * and its overlays, the zoom tool's click and the fit / actual size button.
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions this code calls. The rulers are assigned by
 * `_buildEditor` and dropped on close, so they come in through a getter.
 */
import { state } from './state.js';

export function createZoom({
  _invalidateCoordsCaches,
  _syncSelectionOverlay,
  _drawTransformHandles,
  _getPrecisionGuides,
}) {
  function _fitZoom() {
    const fit = _getFitZoom();
    if (!fit) return;
    state.zoom = fit;
    state.zoomViewMode = 'fit';
    _applyZoom({ resetPan: true });
  }

  function _getFitZoom() {
    const area = state.container.querySelector('.ge-canvas-area');
    if (!area || !state.imgWidth) return null;
    const pad = state._footerDocked ? 0 : 20;
    const rulerPad = state.rulersVisible ? 18 : 0;
    const maxW = area.clientWidth - pad * 2 - rulerPad;
    const maxH = area.clientHeight - pad * 2 - rulerPad;
    return Math.min(1, maxW / state.imgWidth, maxH / state.imgHeight);
  }

  function _applyZoom({ resetPan = false } = {}) {
    _invalidateCoordsCaches();
    if (!state.mainCanvas) return;
    state.mainCanvas.style.width = (state.imgWidth * state.zoom) + 'px';
    state.mainCanvas.style.height = (state.imgHeight * state.zoom) + 'px';
    const label = state.container.querySelector('.ge-zoom-label');
    if (label) label.textContent = Math.round(state.zoom * 100) + '%';
    _syncZoomControls();
    const area = state.container && state.container.querySelector('.ge-canvas-area');
    if (resetPan && area && area._resetPan) area._resetPan();
    _syncSelectionOverlay();
    // The transform overlay is sized and placed for the zoom it was drawn at;
    // a refit (e.g. the phone Layers sheet collapsing) must redraw it.
    if (state.transformActive) _drawTransformHandles();
    _getPrecisionGuides()?.redrawRulers();
  }

  // Zoom tool (Z): click to zoom in one step, Alt/Option-click to zoom out.
  // Photoshop-style — keeps the current pan and only changes the scale.
  function _zoomToolClick(e) {
    const zoomOut = !!(e && (e.altKey || e.metaKey));
    const factor = zoomOut ? (1 / 1.5) : 1.5;
    const next = Math.max(0.02, Math.min(64, (state.zoom || 1) * factor));
    if (Math.abs(next - state.zoom) < 0.0001) return;
    state.zoom = next;
    state.zoomViewMode = 'scale';
    _applyZoom();
  }

  function _syncZoomControls() {
    const actualBtn = document.getElementById('ge-zoom-100');
    const fit = _getFitZoom();
    const isFit = fit !== null && Math.abs(state.zoom - fit) < 0.001 &&
      (fit < 0.999 || state.zoomViewMode !== 'scale');
    if (actualBtn) {
      const isActual = !isFit && Math.abs(state.zoom - 1) < 0.001;
      actualBtn.classList.toggle('active', isFit || isActual);
      actualBtn.setAttribute('aria-pressed', isActual ? 'true' : 'false');
      actualBtn.title = isActual ? 'Switch to fit view' : 'Switch to actual size';
      actualBtn.setAttribute('aria-label', isActual ? 'Actual size; switch to fit view' : 'Fit view; switch to actual size');
      const label = actualBtn.querySelector('.ge-stacked-label');
      if (label) label.textContent = isActual ? 'SCALE' : 'FIT';
      const glyph = actualBtn.querySelector('.ge-stacked-glyph');
      if (glyph) glyph.innerHTML = isActual ? '1:1' : '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 14 4 20 10 20"/><polyline points="20 10 20 4 14 4"/><line x1="14" y1="10" x2="21" y2="3"/><line x1="3" y1="21" x2="10" y2="14"/></svg>';
    }
  }

  return {
    fitZoom: _fitZoom,
    applyZoom: _applyZoom,
    zoomToolClick: _zoomToolClick,
    syncZoomControls: _syncZoomControls,
  };
}
