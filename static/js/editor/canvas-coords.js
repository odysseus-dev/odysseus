/**
 * Convert a pointer event's client coordinates into the canvas's
 * internal pixel coordinates, accounting for current display scale.
 *
 * Handles both mouse and the first finger of a touch event.
 *
 * @param {MouseEvent|TouchEvent} e
 * @param {HTMLCanvasElement} canvas
 * @returns {{x: number, y: number}}
 */
import { state } from './state.js';
import { canvasFrame, clientToCanvas } from './view-rotation.js';

let _cachedCanvas = null;
let _cachedFrame = null;
let _cachedFrameTime = 0;

export function invalidateCanvasCoordsCache() {
  _cachedCanvas = null;
  _cachedFrame = null;
  _cachedFrameTime = 0;
}

export function canvasCoords(e, canvas) {
  const now = performance.now();
  let frame;
  if (_cachedCanvas === canvas && _cachedFrame && (state.drawing || (now - _cachedFrameTime < 64))) {
    frame = _cachedFrame;
  } else {
    frame = canvasFrame(canvas);
    _cachedCanvas = canvas;
    _cachedFrame = frame;
    _cachedFrameTime = now;
  }
  const clientX = e.touches && e.touches.length ? e.touches[0].clientX : e.clientX;
  const clientY = e.touches && e.touches.length ? e.touches[0].clientY : e.clientY;
  return clientToCanvas(frame, canvas, clientX, clientY);
}
