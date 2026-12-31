// frontend/src/features/gallery/ui/library/photoGrid.js
/**
 * Gallery Library: Photos grid rendering. Owns skeleton tiles, the upload
 * tile, the empty state, photo and video cards, Load more visibility and the
 * binding of card events to actions supplied by the gallery coordinator.
 * It holds no library state and performs no requests.
 */

import { escapeHtml } from '/static/js/shared/domain/html.js';
import { derivePhotoFallbackName, isVideoUrl, thumbUrl } from '../../domain/library/photoMetadata.js';

const UPLOAD_TILE_HTML = `
    <div class="gallery-card gallery-card-upload" id="gallery-upload-tile" title="Upload photos or videos">
      <div class="gallery-card-upload-inner">
        <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
        <div class="gallery-card-upload-label">Upload</div>
      </div>
    </div>`;

const EMPTY_LIBRARY_HTML = '<div class="gallery-empty">No photos yet. Click Upload or drag-and-drop to get started!</div>';
const EMPTY_FILTERED_HTML = '<div class="gallery-empty gallery-empty-filtered">No photos match the current filters.</div>';

// Shimmer placeholder tiles shown while the FIRST page loads, so the grid
// doesn't pop from empty to full.
export function renderGallerySkeletons(grid, loadMore, n) {
  if (!grid) return;
  const count = Math.max(8, Math.min(n || 12, 20));
  let html = '';
  for (let i = 0; i < count; i++) html += '<div class="gallery-card gallery-card-skeleton" aria-hidden="true"></div>';
  grid.innerHTML = html;
  if (loadMore) loadMore.style.display = 'none';
}

// Cold-load failure state: replaces the skeletons with an error and a Retry
// action. Deliberately not a `.gallery-empty` node so it is never mistaken for
// the "No photos yet" or filtered-empty messages.
export function renderGalleryLoadError(grid, loadMore, onRetry) {
  if (!grid) return;
  grid.innerHTML = '<div class="gallery-load-error" role="alert" style="grid-column:1/-1;text-align:center;padding:32px 16px;font-size:12px;">'
    + '<div>Couldn\'t load your gallery.</div>'
    + '<button type="button" class="gallery-load-more gallery-retry-btn">Retry</button>'
    + '</div>';
  grid.querySelector('.gallery-retry-btn')?.addEventListener('click', onRetry);
  if (loadMore) loadMore.style.display = 'none';
}

export function buildPhotoCardHtml(img) {
  const date = img.taken_at
    ? new Date(img.taken_at).toLocaleDateString()
    : (img.created_at ? new Date(img.created_at).toLocaleDateString() : '');
  // Card label: prefer the prompt (which doubles as the user-editable
  // name for uploaded photos). Fall back to a cleaned filename so
  // imported photos with empty prompts still show something useful
  // instead of a blank row.
  const fallbackName = derivePhotoFallbackName(img.filename);
  const labelText = (img.caption || '').trim() || (img.prompt || '').trim() || fallbackName || 'Photo';
  const promptPreview = labelText.length > 60 ? labelText.substring(0, 58) + '...' : labelText;
  const favCls = img.favorite ? ' gallery-fav-active' : '';
  const sourceLabel = img.model === 'imported' ? 'Imported' : (img.model || 'Image');
  const video = isVideoUrl(img.url);
  const badges = [
    img.favorite ? '<span class="gallery-card-badge gallery-card-badge-fav">&#9829;</span>' : '',
    img.album_id ? '<span class="gallery-card-badge">Album</span>' : '',
    img.ai_tags ? '<span class="gallery-card-badge">AI tags</span>' : '',
    video ? '<span class="gallery-card-badge">Video</span>' : '',
  ].filter(Boolean).join('');
  return `
      <div class="gallery-card" data-id="${escapeHtml(img.id)}">
        <span class="gallery-select-dot" style="display:none;"></span>
        <button class="gallery-fav-btn${favCls}" data-id="${escapeHtml(img.id)}" title="Favorite">&#9829;</button>
        <button class="gallery-dl-btn" data-id="${escapeHtml(img.id)}" data-url="${escapeHtml(img.url)}" data-filename="${escapeHtml(img.filename || '')}" title="Download">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
        </button>
        ${video
          ? `<video src="${escapeHtml(img.url)}" preload="metadata" muted playsinline></video>
             <span class="gallery-card-play" aria-hidden="true">
               <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
             </span>`
          : `<img src="${escapeHtml(img.thumb_url || thumbUrl(img.url))}" alt="${escapeHtml(img.prompt)}" loading="lazy" decoding="async" fetchpriority="low" />`}
        <div class="gallery-card-overlay" aria-hidden="true">
          ${badges ? `<span class="gallery-card-badges">${badges}</span>` : ''}
        </div>
        <div class="gallery-card-info">
          <div class="gallery-card-prompt">${escapeHtml(promptPreview)}</div>
          <div class="gallery-card-meta">
            ${sourceLabel ? `<span class="gallery-card-model">${escapeHtml(sourceLabel)}</span>` : ''}
            <span class="gallery-card-date">${date}</span>
          </div>
        </div>
      </div>`;
}

/**
 * Render the Photos grid and bind its events.
 *
 * `onOpenPhoto(img)`, `onDownload(button)` and `onToggleFavorite(button)` are
 * owned by the coordinator, which also decides what a card activation means
 * while bulk selection is active. `onWireUploadTile()` binds the coordinator's
 * upload flow to the freshly rendered upload tile.
 */
export function renderGalleryGrid({
  grid, loadMore, items, total, hasActiveFilters = false, onWireUploadTile, onOpenPhoto, onDownload, onToggleFavorite,
}) {
  if (!grid) return;

  if (items.length === 0) {
    grid.innerHTML = UPLOAD_TILE_HTML + (hasActiveFilters ? EMPTY_FILTERED_HTML : EMPTY_LIBRARY_HTML);
    onWireUploadTile();
    if (loadMore) loadMore.style.display = 'none';
    return;
  }

  grid.innerHTML = UPLOAD_TILE_HTML + items.map(buildPhotoCardHtml).join('');
  onWireUploadTile();

  if (loadMore) {
    loadMore.style.display = items.length < total ? 'block' : 'none';
  }

  // Card click opens the detail (the upload tile has its own handler).
  grid.querySelectorAll('.gallery-card[data-id]').forEach(card => {
    const open = () => {
      const img = items.find(i => i.id === card.dataset.id);
      if (img) onOpenPhoto(img);
    };
    card.addEventListener('click', (e) => {
      if (e.target.closest('.gallery-fav-btn')) return;
      if (e.target.closest('.gallery-dl-btn')) return;
      open();
    });
    card.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return;
      e.preventDefault();
      open();
    });
  });

  grid.querySelectorAll('.gallery-dl-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      onDownload(btn);
    });
  });

  grid.querySelectorAll('.gallery-fav-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      onToggleFavorite(btn);
    });
  });
}
