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
