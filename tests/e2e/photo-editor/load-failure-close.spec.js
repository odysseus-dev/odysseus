const { test, expect } = require('@playwright/test');

// When openEditor() cannot load what it was asked to open, it has to close
// the shell it already mounted and give the Edit tab its landing back. A
// plain closeEditor() there is refused (the editor counts as open), which
// left an empty editor behind with a misleading "Close the edit tab first".

let toasts;

test.beforeEach(async ({ page }) => {
  toasts = [];
  // showToast() logs every toast through this endpoint, which makes it a
  // reliable record of what the user was shown, in order.
  await page.route('**/api/tasks/notification-logs*', async route => {
    if (route.request().method() === 'POST') {
      try { toasts.push(JSON.parse(route.request().postData() || '{}').body); } catch (_) {}
    }
    await route.fulfill({ json: { logs: [], notifications: [] } });
  });
  await page.goto('/', { waitUntil: 'domcontentloaded' });
  await page.evaluate(() => localStorage.setItem('ge-preflight-dismissed', '1'));
  await page.locator('#tool-gallery-btn').waitFor({ state: 'attached', timeout: 20_000 });
  // Import in one evaluate, call from a second, synchronous one, as
  // openBlankEditor() does in helpers.js. An async evaluate that awaits the
  // import and then calls into the gallery or the editor fails with
  // "Resulting promise was garbage collected" when a GC lands right after it
  // settles. No evaluate below this point is async.
  await page.evaluate(async () => {
    window.__photoEditorImport = path => import(path);
    window.__photoEditorGallery = await window.__photoEditorImport('/static/js/gallery.js?v=20260830editor4');
    window.__photoEditorModule = await window.__photoEditorImport('/static/js/galleryEditor.js');
  });
  await page.evaluate(() => { window.__photoEditorGallery.openGallery(); });
  await page.locator('#gallery-editor-tab').waitFor({ state: 'visible', timeout: 20_000 });
  await page.locator('#gallery-editor-tab').click();
  await expect(page.locator('#gallery-editor-container .gallery-editor-landing')).toBeVisible();
});

async function openEditor(page, args) {
  await page.evaluate(openArgs => { window.__photoEditorModule.openEditor(...openArgs); }, args);
}

async function expectBackOnLanding(page, expectedToast) {
  await expect.poll(() => toasts).toContain(expectedToast);
  await expect(page.locator('#gallery-editor-container .gallery-editor-landing')).toBeVisible();
  expect(await page.evaluate(() => {
    const editor = window.__photoEditorModule;
    return {
      open: editor.isEditorOpen(),
      mounted: !!document.querySelector('#gallery-editor-container > .ge-editor-body'),
      bodyClass: document.body.classList.contains('ge-editor-open'),
      galleryOpen: !document.getElementById('gallery-modal').classList.contains('hidden'),
    };
  })).toEqual({ open: false, mounted: false, bodyClass: false, galleryOpen: true });
  // Give a late refusal toast time to show up before asserting it never did.
  await page.waitForTimeout(500);
  expect(toasts).toEqual([expectedToast]);
}

test('opening a draft id that does not exist returns to the landing', async ({ page }) => {
  await page.route('**/api/editor-drafts/no-such-draft-id', route => route.fulfill({
    status: 404, json: { detail: 'Not found' },
  }));
  await openEditor(page, [null, null, null, 'Missing draft', 'no-such-draft-id']);
  await expectBackOnLanding(page, 'Draft not found');
});

test('a draft whose project data cannot be restored returns to the landing', async ({ page }) => {
  await page.route('**/api/editor-drafts/broken-draft-id', route => route.fulfill({
    json: { id: 'broken-draft-id', name: 'Broken', payload: { version: 1, imgWidth: 0, imgHeight: 0, layers: [] } },
  }));
  await openEditor(page, [null, null, null, 'Broken draft', 'broken-draft-id']);
  await expect.poll(() => toasts.length).toBeGreaterThan(0);
  expect(toasts[0]).toMatch(/^Failed to load draft: /);
  await expectBackOnLanding(page, toasts[0]);
});

test('an image that fails to load returns to the landing', async ({ page }) => {
  await page.route('**/api/editor-drafts', route => route.fulfill({ json: { drafts: [] } }));
  await page.route('**/no-such-image.png', route => route.fulfill({ status: 404, body: '' }));
  await openEditor(page, ['/static/no-such-image.png', 'no-such-image', null, 'Missing image']);
  await expectBackOnLanding(page, 'Failed to load image');
});

test('a load failure from a closed session leaves the next session open', async ({ page }) => {
  let releaseDraft;
  const draftHeld = new Promise(resolve => { releaseDraft = resolve; });
  await page.route('**/api/editor-drafts/slow-missing-draft', async route => {
    await draftHeld;
    await route.fulfill({ status: 404, json: { detail: 'Not found' } });
  });
  await openEditor(page, [null, null, null, 'Slow draft', 'slow-missing-draft']);
  await page.evaluate(() => {
    const editor = window.__photoEditorModule;
    editor.closeEditor({ force: true });
    editor.openEditor(null, null, { w: 320, h: 240 }, 'Next session');
  });
  await page.locator('.ge-main-canvas').waitFor({ state: 'visible', timeout: 20_000 });
  toasts.length = 0;
  releaseDraft();
  // The stale "not found" answer for the first session must not close the
  // second one, nor tell the user about a draft they are no longer opening.
  await page.waitForTimeout(1000);
  expect(await page.evaluate(() => {
    const editor = window.__photoEditorModule;
    return { open: editor.isEditorOpen(), mounted: !!document.querySelector('.ge-main-canvas') };
  })).toEqual({ open: true, mounted: true });
  expect(toasts).toEqual([]);
});
