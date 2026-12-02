const { test, expect } = require('@playwright/test');
const { editorState, flattenedPixelDigest, openBlankEditor, selectTool } = require('./helpers');

test('Fill opens a Photoshop-style dialog and applies the chosen options', async ({ page }) => {
  await openBlankEditor(page, { width: 320, height: 240 }, 'Fill dialog');
  await page.evaluate(async () => {
    await window.geEditorControl.invoke('selection.selectAll');
  });
  await expect.poll(async () => (await editorState(page)).selection).not.toBeNull();

  const before = await flattenedPixelDigest(page);
  await page.locator('#ge-layer-fill').click();
  const dialog = page.locator('.ge-filter-modal');
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('.ge-filter-modal-head')).toHaveText('Fill');
  await expect(dialog).toContainText('Contents');
  await expect(dialog).toContainText('Blending mode');
  await expect(dialog).toContainText('Opacity');
  await expect(dialog).toContainText('Preserve Transparency');
  await expect(dialog.locator('[data-key="contents"]')).toHaveValue('foreground');
  await expect(dialog.locator('[data-key="mode"]')).toHaveValue('source-over');
  await expect(dialog.locator('[data-key="opacity"]')).toHaveValue('100');
  await expect(dialog.locator('[data-filter-row="color"]')).toBeHidden();
  const contentsSwatch = dialog.locator('[data-swatch-for="contents"]');
  await expect(contentsSwatch).toBeVisible();
  expect(await contentsSwatch.evaluate(el => getComputedStyle(el).borderRadius)).toBe('50%');
  expect(await flattenedPixelDigest(page)).toEqual(before);

  await dialog.locator('[data-key="contents"]').selectOption('white');
  await expect.poll(async () => contentsSwatch.evaluate(el => getComputedStyle(el).backgroundColor))
    .toBe('rgb(255, 255, 255)');

  await dialog.locator('[data-key="contents"]').selectOption('custom');
  const customSwatch = dialog.locator('[data-filter-row="color"] input[type="color"]');
  await expect(customSwatch).toBeVisible();
  expect(await customSwatch.evaluate(el => getComputedStyle(el).borderRadius)).toBe('50%');
  await dialog.locator('[data-key="contents"]').selectOption('gradient');
  await expect(dialog.locator('[data-filter-row="gradientStart"]')).toBeVisible();
  await expect(dialog.locator('[data-filter-row="gradientEnd"]')).toBeVisible();
  await expect(dialog.locator('[data-key="gradientType"]')).toHaveValue('linear');
  await expect.poll(async () => contentsSwatch.evaluate(el => getComputedStyle(el).backgroundImage))
    .toContain('linear-gradient');

  await dialog.locator('[data-action="cancel"]').click();
  await expect(dialog).toHaveCount(0);
  expect(await flattenedPixelDigest(page)).toEqual(before);

  await page.locator('#ge-layer-fill').click();
  await page.locator('.ge-filter-modal [data-key="contents"]').selectOption('black');
  await page.locator('.ge-filter-modal [data-action="apply"]').click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(async () => (await flattenedPixelDigest(page)).sha256).not.toBe(before.sha256);

  const blackDigest = await flattenedPixelDigest(page);
  await page.locator('#ge-layer-fill').click();
  await page.locator('.ge-filter-modal [data-key="contents"]').selectOption('gradient');
  await page.locator('.ge-filter-modal [data-action="apply"]').click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(async () => (await flattenedPixelDigest(page)).sha256).not.toBe(blackDigest.sha256);
});

test('Fill leaves the Gradient tool so the next drag does not add another gradient', async ({ page }) => {
  await openBlankEditor(page, { width: 320, height: 240 }, 'Fill leaves gradient tool');
  await selectTool(page, 'gradient');
  await page.evaluate(async () => {
    await window.geEditorControl.invoke('selection.selectAll');
  });
  await page.locator('#ge-layer-fill').click();
  await page.locator('.ge-filter-modal [data-key="contents"]').selectOption('gradient');
  await page.locator('.ge-filter-modal [data-action="apply"]').click();
  await expect.poll(async () => page.evaluate(async () => {
    const { state } = await import('/static/js/editor/state.js');
    return state.tool;
  })).toBe('move');
});
