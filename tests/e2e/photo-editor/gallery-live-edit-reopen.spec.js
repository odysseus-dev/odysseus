const { test, expect } = require('@playwright/test');

// With an edit open the Gallery refuses to close ("Close the edit tab
// first"). Neither the sidebar button nor a swipe-down on the sheet may leave
// that edit stranded behind a hidden sheet.

test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });

const layerCount = page => page.evaluate(async () => {
  const { state } = await import('/static/js/editor/state.js');
  return state.layers.length;
});

// The button lives in the sidebar, which is closed on a phone. Click it the
// way app.js wires it, through the app's own gallery module instance.
const tapGalleryButton = page => page.evaluate(() => document.getElementById('tool-gallery-btn').click());

async function openGalleryEdit(page) {
  await page.goto('/', { waitUntil: 'domcontentloaded' });
  await page.evaluate(() => localStorage.setItem('ge-preflight-dismissed', '1'));
  await page.locator('#tool-gallery-btn').waitFor({ state: 'attached', timeout: 20_000 });
  await tapGalleryButton(page);
  await expect(page.locator('#gallery-modal')).toBeVisible();
  await page.locator('#gallery-editor-tab').click();
  await page.locator('.gallery-editor-template-option').first().click();
  await page.locator('.ge-main-canvas').waitFor({ state: 'visible', timeout: 20_000 });
  await page.locator('.ge-tour-close').click({ timeout: 500 }).catch(() => {});
  await page.evaluate(async () => {
    const result = await window.geEditorControl.invoke('layers.addRaster', {});
    if (!result?.ok) throw new Error(result?.error || 'layers.addRaster failed');
  });
  const layers = await layerCount(page);
  expect(layers).toBeGreaterThan(1);
  return layers;
}

async function swipeSheetDown(page) {
  // A touch that starts on the header but outside its buttons and tabs is
  // what ui.js treats as swipe-to-dismiss.
  const start = await page.evaluate(() => {
    const header = document.querySelector('#gallery-modal .modal-header');
    const rect = header.getBoundingClientRect();
    for (let x = rect.left + 4; x < rect.right - 4; x += 6) {
      for (const y of [rect.top + 4, rect.top + rect.height / 2, rect.bottom - 4]) {
        const el = document.elementFromPoint(x, y);
        if (el && header.contains(el) && !el.closest('button, a, input, select')) return { x, y };
      }
    }
    return null;
  });
  expect(start).toBeTruthy();
  const cdp = await page.context().newCDPSession(page);
  const point = y => [{ x: start.x, y, id: 1, radiusX: 6, radiusY: 6 }];
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: point(start.y) });
  for (let step = 1; step <= 15; step += 1) {
    await page.waitForTimeout(16);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: point(start.y + step * 30) });
  }
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await expect(page.locator('#gallery-modal')).toBeHidden();
}

test('the Gallery button keeps the sheet open while an edit is live', async ({ page }) => {
  const layers = await openGalleryEdit(page);

  await tapGalleryButton(page);
  await expect(page.locator('#toast')).toContainText('Close the edit tab first');
  await expect(page.locator('#gallery-modal')).toBeVisible();

  await tapGalleryButton(page);
  await expect(page.locator('#gallery-modal')).toBeVisible();
  expect(await layerCount(page)).toBe(layers);
});

test('one tap brings back a Gallery swiped away during an edit', async ({ page, browserName }) => {
  test.skip(browserName !== 'chromium', 'Uses Chromium CDP touch injection');
  const layers = await openGalleryEdit(page);

  await swipeSheetDown(page);
  expect(await layerCount(page)).toBe(layers);

  await tapGalleryButton(page);
  await expect(page.locator('#gallery-modal')).toBeVisible();
  await expect(page.locator('#gallery-editor-container .ge-main-canvas')).toBeVisible();
  expect(await layerCount(page)).toBe(layers);
});

test('one tap brings back a Gallery hidden by a refused dock close', async ({ page }) => {
  const layers = await openGalleryEdit(page);

  // The dock closes a tool through Modals.close(), which hides and
  // unregisters the sheet even though the Gallery refuses.
  await page.evaluate(async () => {
    const modals = await import('/static/js/modalManager.js');
    modals.close('gallery-modal');
  });
  await expect(page.locator('#gallery-modal')).toBeHidden();

  await tapGalleryButton(page);
  await expect(page.locator('#gallery-modal')).toBeVisible();
  expect(await layerCount(page)).toBe(layers);
  expect(await page.evaluate(async () => {
    const modals = await import('/static/js/modalManager.js');
    return modals.isRegistered('gallery-modal');
  })).toBe(true);
});
