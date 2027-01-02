/** Layer list search: which layers match the typed name and chosen kind. */
export const LAYER_KINDS = [
  ['all', 'All kinds'], ['raster', 'Pixel'], ['text', 'Text'], ['shape', 'Shape'],
  ['adjustment', 'Adjustment'], ['placed', 'Placed image'], ['effects', 'With effects'],
  ['masked', 'With a mask'], ['hidden', 'Hidden'],
];

export function layerFilterActive({ query = '', kind = 'all' } = {}) {
  return !!query.trim() || (kind !== 'all' && LAYER_KINDS.some(([id]) => id === kind));
}

export function layerMatchesFilter(layer, { query = '', kind = 'all' } = {}) {
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const text = `${layer?.name || ''} ${layer?.text?.content || layer?.text?.text || ''}`.toLowerCase();
  if (!words.every(word => text.includes(word))) return false;
  if (kind === 'effects') return !!layer.effects?.length;
  if (kind === 'masked') return !!layer.masks?.length;
  if (kind === 'hidden') return layer.visible === false;
  if (kind === 'all' || !LAYER_KINDS.some(([id]) => id === kind)) return true;
  return (layer?.kind || 'raster') === kind;
}
