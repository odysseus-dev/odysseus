/** Blend If: hide parts of a layer by its own brightness or by what lies below. */
import { blendDraw } from './blend-modes.js';

const DEFAULTS = Object.freeze({ layerDark: 0, layerBright: 255, belowDark: 0, belowBright: 255, soft: 20 });

/** Valid settings, or null when they hide nothing. */
export function normalizeBlendIf(value) {
  if (!value || typeof value !== 'object') return null;
  const result = {};
  for (const [key, fallback] of Object.entries(DEFAULTS)) {
    const number = Math.round(Number(value[key] ?? fallback));
    result[key] = Number.isFinite(number) ? Math.max(0, Math.min(255, number)) : fallback;
  }
  const { layerDark, layerBright, belowDark, belowBright } = result;
  return layerDark || belowDark || layerBright < 255 || belowBright < 255 ? result : null;
}

export const blendIfValues = value => normalizeBlendIf(value) || { ...DEFAULTS, soft: value?.soft ?? DEFAULTS.soft };

/** How much shows (0 to 1) at each brightness between `dark` and `bright`. */
function brightnessCurve(dark, bright, soft) {
  return Float32Array.from({ length: 256 }, (_, value) => {
    const low = dark ? (value - dark) / (soft || 1) + (soft ? 0 : 1) : 1;
    const high = bright < 255 ? (bright - value) / (soft || 1) + (soft ? 0 : 1) : 1;
    return Math.max(0, Math.min(1, low, high));
  });
}

const brightness = (data, i) => (data[i] * 77 + data[i + 1] * 150 + data[i + 2] * 29) >> 8;

/** Lower the alpha of `layer` pixels in place. Nothing below counts as no limit. */
export function applyBlendIf(layer, below, settings) {
  const own = brightnessCurve(settings.layerDark, settings.layerBright, settings.soft);
  const under = brightnessCurve(settings.belowDark, settings.belowBright, settings.soft);
  for (let i = 0; i < layer.length; i += 4) {
    if (!layer[i + 3]) continue;
    const covered = below[i + 3] / 255;
    const shown = own[brightness(layer, i)] * (1 - covered + covered * under[brightness(below, i)]);
    layer[i + 3] = Math.round(layer[i + 3] * shown);
  }
  return layer;
}

/** Draw a rendered layer with its opacity, blend mode and Blend If limits. */
export function drawBlendedLayer(ctx, source, layer, x = 0, y = 0) {
  const settings = normalizeBlendIf(layer.blendIf);
  const opacity = Number.isFinite(layer.opacity) ? layer.opacity : 1;
  if (!settings || !source?.width || !source.height) {
    blendDraw(ctx, source, layer.blendMode, opacity, x, y);
    return;
  }
  const { width, height } = ctx.canvas;
  const limited = document.createElement('canvas');
  limited.width = width;
  limited.height = height;
  const limitedCtx = limited.getContext('2d', { willReadFrequently: true });
  limitedCtx.drawImage(source, x, y);
  const image = limitedCtx.getImageData(0, 0, width, height);
  applyBlendIf(image.data, ctx.getImageData(0, 0, width, height).data, settings);
  limitedCtx.putImageData(image, 0, 0);
  blendDraw(ctx, limited, layer.blendMode, opacity, 0, 0);
}
