/**
 * Eyedropper loupe: the floating copy that follows the pointer and the drawing
 * shared with the panel preview. Its element and whether it is shown are private
 * here; the coordinator reads the latter through `isCursorLoupeVisible`.
 */

// Floating eyedropper "loupe": a circle that mirrors the panel's live pixel
// preview next to the pointer while the eyedropper is pressed, so you can see
// exactly which pixel you are sampling. The panel copy (#ge-eyedropper-loupe)
// stays put; this one follows the cursor.
let _cursorLoupeEl = null;
let _cursorLoupeCanvas = null;
let _cursorLoupeVisible = false;

function _ensureCursorLoupe() {
  if (_cursorLoupeCanvas) return _cursorLoupeCanvas;
  const el = document.createElement('div');
  el.className = 'ge-eyedropper-cursor-loupe';
  el.setAttribute('aria-hidden', 'true');
  const canvas = document.createElement('canvas');
  canvas.width = 96;
  canvas.height = 96;
  el.appendChild(canvas);
  document.body.appendChild(el);
  _cursorLoupeEl = el;
  _cursorLoupeCanvas = canvas;
  return canvas;
}

function _positionCursorLoupe(e) {
  if (!_cursorLoupeEl || !e || !Number.isFinite(e.clientX) || !Number.isFinite(e.clientY)) return;
  const size = _cursorLoupeEl.offsetWidth || 108;
  const gap = 18;
  let left = e.clientX + gap;
  let top = e.clientY + gap;
  if (left + size > window.innerWidth - 8) left = e.clientX - gap - size;
  if (top + size > window.innerHeight - 8) top = e.clientY - gap - size;
  _cursorLoupeEl.style.left = `${Math.round(Math.max(8, left))}px`;
  _cursorLoupeEl.style.top = `${Math.round(Math.max(8, top))}px`;
}

function _setCursorLoupe(visible, e) {
  _ensureCursorLoupe();
  _cursorLoupeVisible = !!visible;
  if (!_cursorLoupeEl) return;
  _cursorLoupeEl.classList.toggle('is-visible', _cursorLoupeVisible);
  if (_cursorLoupeVisible) _positionCursorLoupe(e);
}

// Draw the zoomed pixel block + centre crosshair. Shared by the panel readout
// and the floating cursor loupe so both show the same preview.
function _drawEyedropperLoupe(canvas, sample) {
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!sample?.canvas || !Number.isFinite(sample.x) || !Number.isFinite(sample.y)) return;
  const radius = 5;
  const size = radius * 2 + 1;
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(sample.canvas, Math.floor(sample.x) - radius, Math.floor(sample.y) - radius, size, size, 0, 0, canvas.width, canvas.height);
  ctx.strokeStyle = 'rgba(224, 108, 117, 0.92)';
  ctx.lineWidth = canvas.width >= 90 ? 3 : 2;
  ctx.beginPath();
  ctx.moveTo(canvas.width / 2, 0);
  ctx.lineTo(canvas.width / 2, canvas.height);
  ctx.moveTo(0, canvas.height / 2);
  ctx.lineTo(canvas.width, canvas.height / 2);
  ctx.stroke();
}

function _isCursorLoupeVisible() {
  return _cursorLoupeVisible;
}

export {
  _ensureCursorLoupe as ensureCursorLoupe,
  _positionCursorLoupe as positionCursorLoupe,
  _setCursorLoupe as setCursorLoupe,
  _drawEyedropperLoupe as drawEyedropperLoupe,
  _isCursorLoupeVisible as isCursorLoupeVisible,
};
