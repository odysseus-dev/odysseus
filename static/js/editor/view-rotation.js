/**
 * Rotated canvas view. Only the view turns: pixels, selections and exports
 * keep their own axes.
 */
import { state } from './state.js';
import { applyCanvasPan } from './canvas-navigation.js';

const RADIANS = Math.PI / 180;

/** Whole tenths of a degree in the range above -180 up to 180. */
export function normalizeViewAngle(value) {
  const angle = Math.round((Number(value) || 0) * 10) / 10;
  const wrapped = ((angle % 360) + 360) % 360;
  return Math.round((wrapped > 180 ? wrapped - 360 : wrapped) * 10) / 10;
}

export function rotateVector(x, y, degrees) {
  if (!degrees) return { x, y };
  const cos = Math.cos(degrees * RADIANS);
  const sin = Math.sin(degrees * RADIANS);
  return { x: x * cos - y * sin, y: x * sin + y * cos };
}

/**
 * Where the canvas is on screen. A rotated element's bounding box is larger
 * than the element, but both share a centre.
 */
export function canvasFrame(canvas, angle = state.viewAngle || 0) {
  const rect = canvas.getBoundingClientRect();
  return {
    centerX: rect.left + rect.width / 2,
    centerY: rect.top + rect.height / 2,
    width: angle ? parseFloat(canvas.style.width) || canvas.offsetWidth : rect.width,
    height: angle ? parseFloat(canvas.style.height) || canvas.offsetHeight : rect.height,
    angle,
  };
}

/** Screen position to canvas pixels. */
export function clientToCanvas(frame, canvas, clientX, clientY) {
  const point = rotateVector(clientX - frame.centerX, clientY - frame.centerY, -frame.angle);
  return {
    x: (point.x + frame.width / 2) * (canvas.width / frame.width),
    y: (point.y + frame.height / 2) * (canvas.height / frame.height),
  };
}

/** Canvas pixels to screen position. */
export function canvasToClient(frame, canvas, x, y) {
  const point = rotateVector(
    x * (frame.width / canvas.width) - frame.width / 2,
    y * (frame.height / canvas.height) - frame.height / 2,
    frame.angle,
  );
  return { x: frame.centerX + point.x, y: frame.centerY + point.y };
}

/** Turn the view around the middle of the workspace. */
export function setViewAngle(canvasArea, value) {
  const next = normalizeViewAngle(value);
  const previous = state.viewAngle || 0;
  if (next === previous || !state.mainCanvas) return false;
  const area = canvasArea.getBoundingClientRect();
  const frame = canvasFrame(state.mainCanvas, previous);
  const fromX = frame.centerX - (area.left + area.width / 2);
  const fromY = frame.centerY - (area.top + area.height / 2);
  const to = rotateVector(fromX, fromY, next - previous);
  state.viewAngle = next;
  applyCanvasPan(state, canvasArea, (state.panX || 0) + to.x - fromX, (state.panY || 0) + to.y - fromY);
  return true;
}

/** Wire the Rotate View tool: drag around the middle, Shift snaps, double-click straightens. */
export function wireViewRotation({ canvasArea, onChange, isBlocked, signal }) {
  let drag = null;
  const set = angle => { if (setViewAngle(canvasArea, angle)) onChange?.(); };
  const pointerAngle = event => {
    const area = canvasArea.getBoundingClientRect();
    return Math.atan2(
      event.clientY - area.top - area.height / 2,
      event.clientX - area.left - area.width / 2,
    ) / RADIANS;
  };
  canvasArea.addEventListener('pointerdown', event => {
    if (state.tool !== 'rotateview' || state.spacePanActive || event.button !== 0 || isBlocked(event)) return;
    if (drag) { drag = null; return; }
    drag = { id: event.pointerId, pointer: pointerAngle(event), turned: state.viewAngle || 0 };
    try { canvasArea.setPointerCapture(event.pointerId); } catch {}
    event.preventDefault();
  }, { signal });
  canvasArea.addEventListener('pointermove', event => {
    if (!drag || event.pointerId !== drag.id) return;
    const pointer = pointerAngle(event);
    const turn = pointer - drag.pointer;
    drag.turned += turn > 180 ? turn - 360 : turn < -180 ? turn + 360 : turn;
    drag.pointer = pointer;
    set(event.shiftKey ? Math.round(drag.turned / 15) * 15 : drag.turned);
  }, { signal });
  const end = event => { if (drag?.id === event.pointerId) drag = null; };
  canvasArea.addEventListener('pointerup', end, { signal });
  canvasArea.addEventListener('pointercancel', end, { signal });
  canvasArea.addEventListener('dblclick', event => {
    if (state.tool === 'rotateview' && !isBlocked(event)) set(0);
  }, { signal });
  canvasArea._setViewAngle = set;
}
