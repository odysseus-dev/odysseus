/**
 * Quick Edit helpers: run one editor control op, and read an adjustment type
 * or a layer reorder direction out of a prompt. Needs nothing from the
 * coordinator.
 */

async function _runQuickControlOp(op, params) {
  const control = window.geEditorControl;
  if (!control || typeof control.invoke !== 'function') throw new Error('editor control unavailable');
  const r = await control.invoke(op, params || {});
  if (!r || !r.ok) throw new Error((r && r.error) || `${op} failed`);
  return r.result;
}

const _QUICK_ADJ_TYPES = [
  [/\bbrightness\b|\bcontrast\b/, 'brightness-contrast'],
  [/\bexposure\b/, 'exposure'],
  [/\bwhite\s*balance\b/, 'white-balance'],
  [/\bhue\b|\bsaturation\b|\bcolorize\b|\bcolourize\b/, 'hue-saturation'],
  [/\bvibrance\b/, 'vibrance'],
  [/\bblack\s*(?:and|&)?\s*white\b|\bgrayscale\b|\bgrey\s*scale\b|\bmonochrome\b/, 'black-white'],
  [/\bshadows?\b|\bhighlights?\b/, 'shadows-highlights'],
  [/\blevels\b/, 'levels'],
  [/\bcurves\b/, 'curves'],
  [/\bcolou?r\s*balance\b/, 'color-balance'],
  [/\bselective\s*colou?r\b/, 'selective-color'],
  [/\bgradient\s*map\b/, 'gradient-map'],
  [/\binvert\b/, 'invert'],
  [/\bposterize\b/, 'posterize'],
  [/\bthreshold\b/, 'threshold'],
  [/\bphoto\s*filter\b/, 'photo-filter'],
  [/\bchannel\s*mixer\b/, 'channel-mixer'],
  [/\bcolou?r\s*lookup\b|\blut\b/, 'color-lookup'],
];
function _detectAdjustmentType(p) {
  for (const [re, type] of _QUICK_ADJ_TYPES) if (re.test(p)) return type;
  if (/\badjustment\b/.test(p)) return 'brightness-contrast';
  return null;
}
function _layerReorderDirection(p) {
  if (/\b(bring|move)\b.*\bto\s*(the\s*)?(top|front)\b|\braise\b|\bto\s*front\b/.test(p)) return 'top';
  if (/\b(send|move)\b.*\bto\s*(the\s*)?(bottom|back)\b|\bto\s*back\b/.test(p)) return 'bottom';
  if (/\bup\b|\bforward\b|\babove\b|\bhigher\b/.test(p)) return 'up';
  if (/\bdown\b|\bbackward\b|\bbelow\b|\blower\b/.test(p)) return 'down';
  return null;
}

export {
  _runQuickControlOp as runQuickControlOp,
  _detectAdjustmentType as detectAdjustmentType,
  _layerReorderDirection as layerReorderDirection,
};
