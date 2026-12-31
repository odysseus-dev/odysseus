/**
 * Outline of the marquee while it is being dragged. Reads the shared `state`
 * store and needs nothing from the coordinator.
 */
import { state } from './state.js';

function _drawMarqueeOverlay() {
  const rect = state.marqueeRect;
  if (!rect || !state.mainCtx) return;
  const ctx = state.mainCtx;
  ctx.save();
  ctx.beginPath();
  if (state.marqueeShape === 'ellipse') {
    ctx.ellipse(rect.x + rect.w / 2, rect.y + rect.h / 2, rect.w / 2, rect.h / 2, 0, 0, Math.PI * 2);
  } else {
    ctx.rect(rect.x, rect.y, rect.w, rect.h);
  }
  ctx.fillStyle = 'rgba(255, 80, 80, 0.12)';
  ctx.fill();
  ctx.strokeStyle = '#fff';
  ctx.lineWidth = 1 / state.zoom;
  ctx.setLineDash([4 / state.zoom, 4 / state.zoom]);
  ctx.stroke();
  ctx.restore();
}

export {
  _drawMarqueeOverlay as drawMarqueeOverlay,
};
