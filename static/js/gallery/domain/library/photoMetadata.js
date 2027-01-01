// frontend/src/features/gallery/domain/library/photoMetadata.js
/**
 * Gallery Library: pure photo metadata shared by the Photos grid and the
 * photo detail view. Card and detail wording stay with their own views.
 */

const VIDEO_EXTENSIONS = ['mp4', 'mov', 'webm', 'mkv', 'm4v'];

// True if a URL/filename refers to a video, used to pick <video> vs <img>.
export function isVideoUrl(url) {
  const ext = (url || '').toLowerCase().split('?')[0].split('.').pop();
  return VIDEO_EXTENSIONS.includes(ext);
}

// Readable label from an uploaded filename: drops a date prefix and the
// extension, and turns separators into spaces.
export function derivePhotoFallbackName(filename) {
  return (filename || '')
    .replace(/^\d{4,}[_-]/, '')
    .replace(/\.[^.]+$/, '')
    .replace(/[_-]+/g, ' ')
    .trim();
}

// Gallery tiles should not decode camera-sized originals: on phones that alone
// can exhaust memory and crash the tab. The server caches these previews.
export function thumbUrl(url) {
  if (typeof url !== 'string' || !url.startsWith('/api/generated-image/')) return url;
  if (/\.(mp4|mov|webm|mkv|m4v)(?:$|\?)/i.test(url)) return url;
  return url + (url.includes('?') ? '&' : '?') + 'thumb=1&w=600';
}

// Format a batch vision-tagging cost estimate. Null/undefined/non-numeric
// values mean the price is unknown and must be omitted rather than shown as $0.00.
export function formatBatchVisionCost(estimatedCostUsd) {
  if (estimatedCostUsd === null || estimatedCostUsd === undefined || estimatedCostUsd === '') {
    return '';
  }
  const estimated = Number(estimatedCostUsd);
  if (!Number.isFinite(estimated) || estimated < 0) return '';
  return ` Estimated vision cost: ~$${estimated.toFixed(estimated > 0 && estimated < 0.01 ? 4 : 2)}.`;
}
