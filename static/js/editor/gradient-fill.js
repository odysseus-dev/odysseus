/**
 * One-click gradient fill of the Gradients panel: drives the gradient tool across
 * the canvas. Reads the shared `state` store directly; the factory takes the tool.
 */
import { state } from './state.js';
import { canvasFrame, canvasToClient } from './view-rotation.js';

export function createGradientFill({ _gradientTool }) {
  // One-click gradient fill used by the Gradients panel: paints the tool's
  // current settings across the whole layer (left → right) so clicking a preset
  // applies the gradient immediately instead of only staging its colors.
  function _applyFullGradient() {
    const canvas = state.mainCanvas;
    if (!canvas) return false;
    const frame = canvasFrame(canvas);
    if (!frame.width || !frame.height) return false;
    const at = x => {
      const point = canvasToClient(frame, canvas, x, canvas.height / 2);
      return { clientX: point.x, clientY: point.y };
    };
    const edge = canvas.width / frame.width;
    const from = at(edge);
    const to = at(canvas.width - edge);
    if (!_gradientTool.begin(from)) return false;
    _gradientTool.drag(to);
    _gradientTool.end(to);
    return true;
  }

  return {
    applyFullGradient: _applyFullGradient,
  };
}
