/**
 * Liquify displacement field.
 *
 * Photoshop's Liquify warps a mesh of control points and resamples the image
 * through it, so every tool (warp, twirl, pucker, bloat, push left, mirror,
 * turbulence, reconstruct) is the same operation: nudge the sampling offsets
 * of the pixels under the brush. Freeze/Thaw paint a protection mask that the
 * warp skips, and Reconstruct relaxes the offsets back toward zero.
 *
 * The field is stored at preview resolution; `warpResampled` replays it at the
 * layer's native size when the dialog is applied.
 */

export const LIQUIFY_TOOL_IDS = [
  'forward', 'smooth', 'twirl', 'pucker', 'bloat', 'pushleft',
  'mirror', 'turbulence', 'reconstruct', 'freeze', 'thaw',
];

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

export function createLiquifyField(width, height) {
  const w = Math.max(1, Math.round(width));
  const h = Math.max(1, Math.round(height));
  return {
    width: w,
    height: h,
    dx: new Float32Array(w * h),
    dy: new Float32Array(w * h),
    frozen: new Uint8Array(w * h),
    version: 0,
  };
}

export function resetLiquifyField(field) {
  field.dx.fill(0);
  field.dy.fill(0);
  field.frozen.fill(0);
  field.version += 1;
}

export function liquifyFieldHasChanges(field) {
  const dx = field.dx, dy = field.dy;
  for (let i = 0; i < dx.length; i++) {
    if (Math.abs(dx[i]) > 0.05 || Math.abs(dy[i]) > 0.05) return true;
  }
  return false;
}

// Deterministic value noise so a turbulence stroke looks the same on every
// re-render instead of shimmering between frames.
function noise2d(x, y, seed) {
  let h = Math.imul(x | 0, 374761393) + Math.imul(y | 0, 668265263) + Math.imul(seed | 0, 1442695041);
  h = Math.imul(h ^ (h >>> 13), 1274126177);
  return ((h ^ (h >>> 16)) >>> 0) / 4294967295;
}

/**
 * Apply one brush dab to the displacement field.
 * Coordinates are in field (preview) pixels; `dx`/`dy` are the pointer motion
 * for this dab (unused by freeze/thaw).
 */
export function dabLiquifyField(field, options) {
  const {
    tool,
    x, y,
    dx = 0, dy = 0,
    radius = 60,
    pressure = 1,
    density = 0.5,
    spin = 1,
    seed = 1,
  } = options;
  const fw = field.width, fh = field.height;
  const r = Math.max(1, radius);
  const x0 = Math.max(0, Math.floor(x - r));
  const y0 = Math.max(0, Math.floor(y - r));
  const x1 = Math.min(fw, Math.ceil(x + r));
  const y1 = Math.min(fh, Math.ceil(y + r));
  if (x1 <= x0 || y1 <= y0) return 0;

  const p = clamp(pressure, 0, 1);
  const exponent = 2.2 - 1.7 * clamp(density, 0, 1);
  const motion = Math.hypot(dx, dy);
  const ux = motion > 0.0001 ? dx / motion : 0;
  const uy = motion > 0.0001 ? dy / motion : 0;
  const isMaskTool = tool === 'freeze' || tool === 'thaw';
  const isReconstruct = tool === 'reconstruct';
  let touched = 0;

  for (let py = y0; py < y1; py++) {
    const oy = py + 0.5 - y;
    for (let px = x0; px < x1; px++) {
      const ox = px + 0.5 - x;
      const dist = Math.hypot(ox, oy);
      if (dist >= r) continue;
      const i = py * fw + px;
      const fall = Math.pow(1 - dist / r, exponent);
      if (isMaskTool) {
        if (fall < 0.12) continue;
        field.frozen[i] = tool === 'freeze' ? 255 : 0;
        touched++;
        continue;
      }
      if (!isReconstruct && field.frozen[i]) continue;
      const amount = fall * p;

      if (tool === 'forward' || tool === 'pushleft') {
        if (tool === 'forward') {
          field.dx[i] -= dx * amount;
          field.dy[i] -= dy * amount;
        } else {
          // Pointer motion moved to the left: pixels slide perpendicular to it.
          field.dx[i] -= uy * motion * amount * 0.8;
          field.dy[i] += ux * motion * amount * 0.8;
        }
      } else if (tool === 'twirl') {
        const angle = spin * amount * 0.35;
        const ca = Math.cos(angle), sa = Math.sin(angle);
        const sx = px + 0.5 + field.dx[i];
        const sy = py + 0.5 + field.dy[i];
        const vx = sx - x, vy = sy - y;
        const rx = x + vx * ca - vy * sa;
        const ry = y + vx * sa + vy * ca;
        field.dx[i] += rx - sx;
        field.dy[i] += ry - sy;
      } else if (tool === 'pucker' || tool === 'bloat') {
        const k = (tool === 'pucker' ? 0.35 : -0.35) * amount;
        const sx = px + 0.5 + field.dx[i];
        const sy = py + 0.5 + field.dy[i];
        field.dx[i] += (sx - x) * k;
        field.dy[i] += (sy - y) * k;
      } else if (tool === 'mirror') {
        if (motion < 0.0001) continue;
        const sx = px + 0.5 + field.dx[i];
        const sy = py + 0.5 + field.dy[i];
        const vx = sx - x, vy = sy - y;
        const along = vx * ux + vy * uy;
        const rx = x + along * ux - (vx - along * ux);
        const ry = y + along * uy - (vy - along * uy);
        field.dx[i] += (rx - sx) * amount;
        field.dy[i] += (ry - sy) * amount;
      } else if (tool === 'turbulence') {
        const a = noise2d(px, py, seed) * Math.PI * 2;
        field.dx[i] += Math.cos(a) * r * 0.12 * amount;
        field.dy[i] += Math.sin(a) * r * 0.12 * amount;
      } else if (tool === 'reconstruct' || tool === 'smooth') {
        const k = 1 - (tool === 'reconstruct' ? 0.8 : 0.45) * amount;
        field.dx[i] *= k;
        field.dy[i] *= k;
      }
      touched++;
    }
  }
  field.version += 1;
  return touched;
}

export function strokeLiquifyField(field, options, fromX, fromY, toX, toY) {
  const radius = Math.max(1, options.radius || 60);
  const distance = Math.hypot(toX - fromX, toY - fromY);
  const steps = Math.max(1, Math.ceil(distance / Math.max(1, radius * 0.25)));
  const stepX = (toX - fromX) / steps;
  const stepY = (toY - fromY) / steps;
  for (let i = 1; i <= steps; i++) {
    dabLiquifyField(field, {
      ...options,
      x: fromX + stepX * i,
      y: fromY + stepY * i,
      dx: stepX,
      dy: stepY,
    });
  }
  return steps;
}

function sampleBilinear(data, w, h, fx, fy, out, oi) {
  const x = clamp(fx - 0.5, 0, w - 1);
  const y = clamp(fy - 0.5, 0, h - 1);
  const x1 = Math.floor(x), y1 = Math.floor(y);
  const x2 = Math.min(w - 1, x1 + 1), y2 = Math.min(h - 1, y1 + 1);
  const tx = x - x1, ty = y - y1;
  const i11 = (y1 * w + x1) * 4, i21 = (y1 * w + x2) * 4;
  const i12 = (y2 * w + x1) * 4, i22 = (y2 * w + x2) * 4;
  const wx1 = 1 - tx, wy1 = 1 - ty, wx2 = tx, wy2 = ty;
  for (let c = 0; c < 4; c++) {
    out[oi + c] = data[i11 + c] * wx1 * wy1 + data[i21 + c] * wx2 * wy1
      + data[i12 + c] * wx1 * wy2 + data[i22 + c] * wx2 * wy2;
  }
}

function sampleFieldValue(values, w, h, fx, fy) {
  const x = clamp(fx, 0, w - 1);
  const y = clamp(fy, 0, h - 1);
  const x1 = Math.floor(x), y1 = Math.floor(y);
  const x2 = Math.min(w - 1, x1 + 1), y2 = Math.min(h - 1, y1 + 1);
  const tx = x - x1, ty = y - y1;
  return values[y1 * w + x1] * (1 - tx) * (1 - ty)
    + values[y1 * w + x2] * tx * (1 - ty)
    + values[y2 * w + x1] * (1 - tx) * ty
    + values[y2 * w + x2] * tx * ty;
}

/** Render the warped preview from the untouched source pixels. */
export function renderLiquifyField(source, width, height, field, out) {
  const dxs = field.dx, dys = field.dy;
  const sw = field.width, sh = field.height;
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const i = y * width + x;
      const fx = (x + 0.5) * sw / width;
      const fy = (y + 0.5) * sh / height;
      const ox = sampleFieldValue(dxs, sw, sh, fx, fy);
      const oy = sampleFieldValue(dys, sw, sh, fx, fy);
      sampleBilinear(source, width, height, x + 0.5 + ox, y + 0.5 + oy, out, i * 4);
    }
  }
  return out;
}

/**
 * Replay the preview-resolution field at native layer resolution.
 * `source` must hold the layer's original pixels at outWidth x outHeight.
 */
export function warpLiquifyResampled(source, outWidth, outHeight, field, out) {
  const sw = field.width, sh = field.height;
  const scaleX = sw / outWidth;
  const scaleY = sh / outHeight;
  for (let y = 0; y < outHeight; y++) {
    const fy = (y + 0.5) * scaleY - 0.5;
    for (let x = 0; x < outWidth; x++) {
      const fx = (x + 0.5) * scaleX - 0.5;
      const ox = sampleFieldValue(field.dx, sw, sh, fx, fy) / scaleX;
      const oy = sampleFieldValue(field.dy, sw, sh, fx, fy) / scaleY;
      sampleBilinear(source, outWidth, outHeight, x + 0.5 + ox, y + 0.5 + oy, out, (y * outWidth + x) * 4);
    }
  }
  return out;
}
