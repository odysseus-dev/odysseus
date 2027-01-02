/**
 * Symmetry painting: repeats each brush sample mirrored around the centre of the
 * document. Pure geometry, so the stroke pipeline stays the only code that draws.
 */
export const SYMMETRY_MODES = ['off', 'vertical', 'horizontal', 'both', 'radial'];

export function normaliseSymmetry(mode) {
  return SYMMETRY_MODES.includes(mode) ? mode : 'off';
}

/**
 * All points a sample paints at, the original first.
 *
 * @param {{x: number, y: number}} point document coordinates
 * @param {string} mode one of SYMMETRY_MODES
 * @param {{width: number, height: number, segments?: number, pixel?: boolean}} options
 *   `pixel` mirrors whole pixels (x becomes width - 1 - x) so hard squares
 *   land on the grid instead of one pixel off.
 */
export function symmetryPoints(point, mode, { width, height, segments = 6, pixel = false }) {
  const edge = pixel ? 1 : 0;
  const flipX = p => ({ ...p, x: width - edge - p.x });
  const flipY = p => ({ ...p, y: height - edge - p.y });
  const base = pixel ? { ...point, x: Math.round(point.x), y: Math.round(point.y) } : { ...point };
  switch (normaliseSymmetry(mode)) {
    case 'vertical': return [base, flipX(base)];
    case 'horizontal': return [base, flipY(base)];
    case 'both': return [base, flipX(base), flipY(base), flipX(flipY(base))];
    case 'radial': {
      const count = Math.max(2, Math.min(24, Math.round(Number(segments)) || 6));
      const cx = (width - edge) / 2;
      const cy = (height - edge) / 2;
      const dx = base.x - cx;
      const dy = base.y - cy;
      return Array.from({ length: count }, (_, index) => {
        if (!index) return base;
        const angle = (index / count) * Math.PI * 2;
        const x = cx + dx * Math.cos(angle) - dy * Math.sin(angle);
        const y = cy + dx * Math.sin(angle) + dy * Math.cos(angle);
        return { ...base, x: pixel ? Math.round(x) : x, y: pixel ? Math.round(y) : y };
      });
    }
    default: return [base];
  }
}

/** Line segments, in document coordinates, that show where the mirrors are. */
export function symmetryGuides(mode, { width, height, segments = 6 }) {
  const cx = width / 2;
  const cy = height / 2;
  const vertical = [cx, 0, cx, height];
  const horizontal = [0, cy, width, cy];
  switch (normaliseSymmetry(mode)) {
    case 'vertical': return [vertical];
    case 'horizontal': return [horizontal];
    case 'both': return [vertical, horizontal];
    case 'radial': {
      const count = Math.max(2, Math.min(24, Math.round(Number(segments)) || 6));
      const reach = Math.hypot(width, height) / 2;
      return Array.from({ length: count }, (_, index) => {
        const angle = (index / count) * Math.PI * 2 - Math.PI / 2;
        return [cx, cy, cx + Math.cos(angle) * reach, cy + Math.sin(angle) * reach];
      });
    }
    default: return [];
  }
}
