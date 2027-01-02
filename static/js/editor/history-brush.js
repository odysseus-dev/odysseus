/**
 * History Brush source: the pixels a layer had earlier in this session.
 *
 * The oldest undo entry that still holds the layer is used, which is the layer
 * as it was opened until the undo history has been trimmed.
 */
export function historySourceFor(state, layer) {
  if (!layer?.canvas) return { error: 'Select a pixel layer first' };
  for (const entry of state.undoStack || []) {
    const saved = (entry?.layers || []).find(item => item.id === layer.id);
    if (!saved?.imageData) continue;
    const { width, height } = saved.imageData;
    if (width !== layer.canvas.width || height !== layer.canvas.height) {
      return { error: 'This layer was resized since then, so there is no matching earlier version to paint from' };
    }
    return { imageData: saved.imageData };
  }
  return { error: 'Nothing has changed on this layer yet' };
}

/**
 * Mix `target` toward `source` under a round brush, in place. Both are RGBA
 * buffers of the same `width` x `height` area. Colours are weighted by alpha, so
 * areas that used to be transparent come back transparent without dark edges.
 */
export function blendTowards(target, source, width, height, { cx, cy, radius, core, alpha, keepAlpha = false }) {
  const inner = radius * core;
  const falloff = Math.max(0.5, radius - inner);
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const distance = Math.hypot(x + 0.5 - cx, y + 0.5 - cy);
      const weight = alpha * Math.max(0, Math.min(1, (radius - distance) / falloff));
      if (!weight) continue;
      const i = (y * width + x) * 4;
      const from = target[i + 3] * (1 - weight);
      const to = source[i + 3] * weight;
      const total = from + to;
      if (total) {
        for (let c = 0; c < 3; c += 1) target[i + c] = (target[i + c] * from + source[i + c] * to) / total;
      }
      if (!keepAlpha) target[i + 3] = total;
    }
  }
}
