/**
 * One-click gradient fill of the Gradients panel: drives the gradient tool across
 * the canvas. Reads the shared `state` store directly; the factory takes the tool.
 */
import { state } from './state.js';

export function createGradientFill({ _gradientTool }) {
  // One-click gradient fill used by the Gradients panel: paints the tool's
  // current settings across the whole layer (left → right) so clicking a preset
  // applies the gradient immediately instead of only staging its colors.
  function _applyFullGradient() {
    const canvas = state.mainCanvas;
    if (!canvas) return false;
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return false;
    const midY = rect.top + rect.height / 2;
    const from = { clientX: rect.left + 1, clientY: midY };
    const to = { clientX: rect.right - 1, clientY: midY };
    if (!_gradientTool.begin(from)) return false;
    _gradientTool.drag(to);
    _gradientTool.end(to);
    return true;
  }

  return {
    applyFullGradient: _applyFullGradient,
  };
}
