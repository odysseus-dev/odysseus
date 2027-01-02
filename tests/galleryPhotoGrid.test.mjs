// tests/galleryPhotoGrid.test.mjs
/**
 * Behavior tests for the Gallery Library photo metadata and Photos grid
 * modules published under static/js/gallery/. Rendering is checked through
 * its markup and event binding; the real Gallery entrypoint is covered by
 * tests/test_gallery_photo_grid_browser.py.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { register } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import path from 'node:path';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
// The published module imports its shared helper by canonical /static/ URL.
// Map that URL to the repository's static tree for this Node process only.
register(`data:text/javascript,${encodeURIComponent(`
  const base = ${JSON.stringify(pathToFileURL(ROOT + '/static/').href)};
  export async function resolve(specifier, context, next) {
    if (specifier.startsWith('/static/')) return next(base + specifier.slice('/static/'.length), context);
    return next(specifier, context);
  }
`)}`);

const { isVideoUrl, derivePhotoFallbackName, thumbUrl, formatBatchVisionCost, splitCaption, describeModelIds } = await import('../static/js/gallery/domain/library/photoMetadata.js');
const { renderGallerySkeletons, renderGalleryGrid, buildPhotoCardHtml } = await import('../static/js/gallery/ui/library/photoGrid.js');

function fakeButton(dataset = {}) {
  const listeners = {};
  return {
    dataset,
    listeners,
    addEventListener(type, fn) { listeners[type] = fn; },
  };
}

function fakeGrid(cardIds = []) {
  const cards = cardIds.map(id => ({ ...fakeButton({ id }) }));
  const downloads = cardIds.map(id => fakeButton({ id }));
  const favorites = cardIds.map(id => fakeButton({ id }));
  return {
    innerHTML: '',
    cards, downloads, favorites,
    querySelectorAll(selector) {
      if (selector === '.gallery-card[data-id]') return cards;
      if (selector === '.gallery-dl-btn') return downloads;
      if (selector === '.gallery-fav-btn') return favorites;
      return [];
    },
  };
}

test('isVideoUrl recognizes video extensions and ignores query strings', () => {
  for (const url of ['a.mp4', 'a.MOV', '/x/y.webm?t=1', 'clip.mkv', 'z.m4v']) assert.equal(isVideoUrl(url), true, url);
  for (const url of ['a.png', '/api/generated-image/a.jpg?x=.mp4', '', null, undefined]) {
    assert.equal(isVideoUrl(url), false, String(url));
  }
});

test('derivePhotoFallbackName drops date prefix and extension and softens separators', () => {
  assert.equal(derivePhotoFallbackName('20260101_beach-trip_01.jpg'), 'beach trip 01');
  assert.equal(derivePhotoFallbackName('123-short.png'), '123 short');
  assert.equal(derivePhotoFallbackName(''), '');
  assert.equal(derivePhotoFallbackName(null), '');
  assert.equal(derivePhotoFallbackName('  spaced.name.png '), 'spaced.name');
});

test('formatBatchVisionCost omits unknown/null prices and keeps real zero distinct', () => {
  assert.equal(formatBatchVisionCost(null), '');
  assert.equal(formatBatchVisionCost(undefined), '');
  assert.equal(formatBatchVisionCost(''), '');
  assert.equal(formatBatchVisionCost(Number.NaN), '');
  assert.equal(formatBatchVisionCost(-1), '');
  assert.equal(formatBatchVisionCost(0), ' Estimated vision cost: ~$0.00.');
  assert.equal(formatBatchVisionCost(0.0025), ' Estimated vision cost: ~$0.0025.');
  assert.equal(formatBatchVisionCost(1.234), ' Estimated vision cost: ~$1.23.');
});

test('splitCaption folds only a long second part', () => {
  const rest = 'A red bicycle leans on the wall. '.repeat(8).trim();
  assert.deepEqual(splitCaption(`A street.\n\n${rest}`), { summary: 'A street.', rest });
  assert.deepEqual(splitCaption('A street.\n\nOne bicycle.'), { summary: 'A street.\n\nOne bicycle.', rest: '' });
  assert.deepEqual(splitCaption(rest), { summary: rest, rest: '' });
  assert.deepEqual(splitCaption(null), { summary: '', rest: '' });
});

test('describeModelIds lists each usable chat model once', () => {
  const items = [
    { model_type: 'llm', models: ['zeta-vl', 'whisper-1', 'text-embedding-3'] },
    { models: ['alpha-vl', 'zeta-vl'] },
    { model_type: 'image', models: ['flux'] },
    { offline: true, models: ['gone-vl'] },
  ];
  assert.deepEqual(describeModelIds(items), ['alpha-vl', 'zeta-vl']);
  assert.deepEqual(describeModelIds(undefined), []);
});

test('skeletons clamp their count and hide Load more', () => {
  for (const [input, expected] of [[0, 12], [3, 8], [14, 14], [99, 20], [undefined, 12]]) {
    const grid = { innerHTML: '' };
    const loadMore = { style: { display: 'block' } };
    renderGallerySkeletons(grid, loadMore, input);
    assert.equal((grid.innerHTML.match(/gallery-card-skeleton/g) || []).length, expected, String(input));
    assert.equal(loadMore.style.display, 'none');
  }
  assert.doesNotThrow(() => renderGallerySkeletons(null, null, 5));
});

test('card markup keeps escaping, labels, badges and media kind', () => {
  const html = buildPhotoCardHtml({
    id: 'a"><b>', url: '/img/x.png?"q', filename: '2026_my-photo.png', prompt: '<script>alert(1)</script>',
    model: 'imported', favorite: true, album_id: 'al', ai_tags: 'x', created_at: '2026-08-31T00:00:00Z',
  });
  assert.ok(!html.includes('<script>'));
  assert.ok(!html.includes('"><b>'));
  assert.ok(html.includes('data-id="a&quot;&gt;&lt;b&gt;"'));
  assert.ok(html.includes('gallery-fav-active'));
  assert.ok(html.includes('gallery-card-badge-fav'));
  assert.ok(html.includes('>Album<'));
  assert.ok(html.includes('>AI tags<'));
  assert.ok(html.includes('>Imported<'));
  assert.ok(html.includes('<img src="/img/x.png?&quot;q"'));
  assert.ok(html.includes('decoding="async"'));
  assert.ok(html.includes('fetchpriority="low"'));
  assert.ok(!html.includes('<video'));

  const genCard = buildPhotoCardHtml({ id: 'g', url: '/api/generated-image/abcdef123456.png', filename: 'abcdef123456.png' });
  assert.ok(genCard.includes('<img src="/api/generated-image/abcdef123456.png?thumb=1&amp;w=600"'));
  assert.equal(thumbUrl('/api/generated-image/abcdef123456.mp4'), '/api/generated-image/abcdef123456.mp4');

  const video = buildPhotoCardHtml({ id: 'v', url: '/v/clip.mp4', filename: 'clip.mp4', model: '' });
  assert.ok(video.includes('<video src="/v/clip.mp4"'));
  assert.ok(video.includes('gallery-card-play'));
  assert.ok(video.includes('>Video<'));
  assert.ok(video.includes('>Image<'));
  assert.ok(video.includes('>clip<'));
});

test('card label precedence is caption, prompt, filename, then Photo, and truncates', () => {
  const label = img => buildPhotoCardHtml({ id: 'a', url: '/a.png', ...img }).match(/gallery-card-prompt">([^<]*)</)[1];
  assert.equal(label({ caption: 'cap', prompt: 'pr', filename: 'f.png' }), 'cap');
  assert.equal(label({ caption: ' ', prompt: 'pr', filename: 'f.png' }), 'pr');
  assert.equal(label({ filename: '20260101-my_shot.png' }), 'my shot');
  assert.equal(label({}), 'Photo');
  assert.equal(label({ prompt: 'x'.repeat(61) }), 'x'.repeat(58) + '...');
  assert.equal(label({ prompt: 'x'.repeat(60) }), 'x'.repeat(60));
});

test('empty grid renders upload tile and fresh-library message and hides Load more', () => {
  const grid = fakeGrid();
  const loadMore = { style: { display: 'block' } };
  let wired = 0;
  renderGalleryGrid({ grid, loadMore, items: [], total: 0, hasActiveFilters: false, onWireUploadTile: () => { wired++; } });
  assert.ok(grid.innerHTML.includes('id="gallery-upload-tile"'));
  assert.ok(grid.innerHTML.includes('No photos yet. Click Upload or drag-and-drop to get started!'));
  assert.ok(!grid.innerHTML.includes('gallery-empty-filtered'));
  assert.equal(loadMore.style.display, 'none');
  assert.equal(wired, 1);
});

test('filtered empty grid distinguishes no-match filters from a fresh library', () => {
  const grid = fakeGrid();
  const loadMore = { style: { display: 'block' } };
  let wired = 0;
  renderGalleryGrid({ grid, loadMore, items: [], total: 0, hasActiveFilters: true, onWireUploadTile: () => { wired++; } });
  assert.ok(grid.innerHTML.includes('id="gallery-upload-tile"'));
  assert.ok(grid.innerHTML.includes('gallery-empty-filtered'));
  assert.ok(grid.innerHTML.includes('No photos match the current filters.'));
  assert.ok(!grid.innerHTML.includes('No photos yet.'));
  assert.equal(loadMore.style.display, 'none');
  assert.equal(wired, 1);
});

test('populated grid shows Load more only while more photos remain', () => {
  for (const [count, total, expected] of [[2, 5, 'block'], [2, 2, 'none'], [2, 1, 'none']]) {
    const ids = Array.from({ length: count }, (_, i) => `p${i}`);
    const grid = fakeGrid(ids);
    const loadMore = { style: { display: '' } };
    renderGalleryGrid({
      grid, loadMore, total, items: ids.map(id => ({ id, url: `/${id}.png` })),
      onWireUploadTile() {}, onOpenPhoto() {}, onDownload() {}, onToggleFavorite() {},
    });
    assert.equal(loadMore.style.display, expected);
    assert.ok(grid.innerHTML.includes('id="gallery-upload-tile"'));
  }
});

test('card events call coordinator actions and nested controls do not open the photo', () => {
  const items = [{ id: 'p0', url: '/p0.png' }, { id: 'p1', url: '/p1.png' }];
  const grid = fakeGrid(['p0', 'p1']);
  const opened = [], downloaded = [], toggled = [];
  renderGalleryGrid({
    grid, loadMore: null, items, total: 2,
    onWireUploadTile() {},
    onOpenPhoto: img => opened.push(img.id),
    onDownload: btn => downloaded.push(btn.dataset.id),
    onToggleFavorite: btn => toggled.push(btn.dataset.id),
  });
  const target = hit => ({ closest: sel => (hit && sel === hit ? {} : null) });

  grid.cards[0].listeners.click({ target: target(null) });
  grid.cards[1].listeners.click({ target: target('.gallery-fav-btn') });
  grid.cards[1].listeners.click({ target: target('.gallery-dl-btn') });
  assert.deepEqual(opened, ['p0']);

  let prevented = 0;
  for (const key of ['Enter', ' ', 'Spacebar']) {
    grid.cards[1].listeners.keydown({ key, target: target(null), preventDefault: () => { prevented++; } });
  }
  grid.cards[1].listeners.keydown({ key: 'a', target: target(null), preventDefault: () => { prevented++; } });
  assert.deepEqual(opened, ['p0', 'p1', 'p1', 'p1']);
  assert.equal(prevented, 3);

  let stopped = 0;
  grid.downloads[0].listeners.click({ stopPropagation: () => { stopped++; } });
  grid.favorites[1].listeners.click({ stopPropagation: () => { stopped++; } });
  assert.deepEqual(downloaded, ['p0']);
  assert.deepEqual(toggled, ['p1']);
  assert.equal(stopped, 2);
});
