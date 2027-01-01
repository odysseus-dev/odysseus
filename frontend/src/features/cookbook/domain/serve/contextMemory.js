// How much memory a model's context takes. The same formula as
// services/hwfit/kv_cache.py, which explains it; a test keeps them equal.

const CACHE_TYPE_BYTES = {
  f32: 4, f16: 2, bf16: 2,
  q8_0: 34 / 32, fp8: 1, f8_e4m3: 1,
  q5_0: 22 / 32, q5_1: 24 / 32,
  q4_0: 18 / 32, q4_1: 20 / 32, iq4_nl: 18 / 32,
};
const TYPICAL_BYTES_PER_BILLION = 16384;

export function contextBytesPerToken(model, activeParamsB = 0, cacheType = '') {
  // Servers store 16-bit values unless told otherwise.
  const width = CACHE_TYPE_BYTES[String(cacheType || 'f16').toLowerCase()] || 2;
  const values = Number(model?.kv_values_per_token) || 0;
  if (values > 0) return values * width;
  return Math.max(0, activeParamsB) * TYPICAL_BYTES_PER_BILLION * width / 2;
}

export function contextGbPerToken(model, activeParamsB, cacheType) {
  return contextBytesPerToken(model, activeParamsB, cacheType) / 1024 ** 3;
}
