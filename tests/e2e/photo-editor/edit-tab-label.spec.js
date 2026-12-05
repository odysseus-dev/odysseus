const { test, expect } = require('@playwright/test');
const { openBlankEditor } = require('./helpers.js');

// The Gallery's Edit tab shows "Edit: <name>" while a document is open and
// plain "Edit" once the editor is closed. closeEditor() used to reset the
// label while the editor still counted as open, and the document tab strip
// immediately wrote the old name back.

test.beforeEach(async ({ page }) => {
  await page.route('**/api/tasks/notification-logs*', route => route.fulfill({
    json: { logs: [], notifications: [] },
  }));
});

const primaryLabel = page => page.locator('#gallery-editor-tab .gallery-tab-label');
const extraTabs = page => page.locator('#gallery-editor-tabs-extra .gallery-tab');

test('closing the edit from the tab x resets the Edit tab label', async ({ page }) => {
  // Open through the landing so the Gallery loads the editor itself, the same
  // module instance its tab x and isEditorOpen() check talk to.
  await page.goto('/', { waitUntil: 'domcontentloaded' });
  await page.evaluate(() => localStorage.setItem('ge-preflight-dismissed', '1'));
  await page.locator('#tool-gallery-btn').click();
  await page.locator('#gallery-editor-tab').click();
  await page.locator('.gallery-editor-template-option').first().click();
  await page.locator('.ge-main-canvas').waitFor({ state: 'visible', timeout: 20_000 });
  await expect(primaryLabel(page)).toHaveText('Edit: 1024×1024');
  await expect(page.locator('#gallery-editor-tab')).toHaveClass(/has-edit/);

  await page.locator('#gallery-editor-tab').hover();
  await page.locator('#gallery-editor-tab-close').click();
  await page.locator('#styled-confirm-ok').click();

  await expect(page.locator('.ge-main-canvas')).toHaveCount(0);
  await expect(primaryLabel(page)).toHaveText('Edit');
  await expect(page.locator('#gallery-editor-tab')).not.toHaveClass(/has-edit/);
  await expect(extraTabs(page)).toHaveCount(0);

  await page.locator('#gallery-editor-tab').click();
  await expect(page.locator('#gallery-editor-container .gallery-editor-landing')).toBeVisible();
  await expect(primaryLabel(page)).toHaveText('Edit');
});

test('the document tab strip still follows the open documents up to the close', async ({ page }) => {
  await openBlankEditor(page, { width: 320, height: 240 }, 'First doc');
  await page.evaluate(() => window.geEditorControl.invoke('document.create', { width: 200, height: 100, name: 'Second doc' }));

  await expect(primaryLabel(page)).toHaveText('Edit: Second doc');
  await expect(extraTabs(page)).toHaveText(['Edit: First doc×', '+']);

  // With two documents the tab x closes only the active one.
  await page.locator('#gallery-editor-tab').hover();
  await page.locator('#gallery-editor-tab-close').click();
  await expect(primaryLabel(page)).toHaveText('Edit: First doc');
  await expect(extraTabs(page)).toHaveText(['+']);
  expect(await page.evaluate(() => window.geGalleryEditor.isEditorOpen())).toBe(true);

  await page.evaluate(() => window.geGalleryEditor.closeEditor({ force: true }));
  await expect(primaryLabel(page)).toHaveText('Edit');
  await expect(extraTabs(page)).toHaveCount(0);
});
