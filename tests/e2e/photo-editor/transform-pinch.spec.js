const { test, expect } = require('@playwright/test');
const { openBlankEditor, selectTool } = require('./helpers');

test.use({ hasTouch: true, viewport: { width: 900, height: 800 } });

test('pinch zoom keeps the active transform frame aligned', async ({ page }) => {
  await openBlankEditor(page, { width: 640, height: 480 }, 'Pinch transform');
  await selectTool(page, 'transform');
  await expect(page.locator('#ge-transform-section')).toBeVisible();

  const read = () => page.evaluate(async () => {
    const { state } = await import('/static/js/editor/state.js');
    const canvas = state.mainCanvas.getBoundingClientRect();
    const overlay = state.transformOverlay.getBoundingClientRect();
    return {
      zoom: state.zoom,
      active: state.transformActive,
      display: state.transformOverlay.style.display,
      canvasWidth: canvas.width,
      overlayWidth: overlay.width,
      center: { ...state.transformCenter },
    };
  });

  const before = await read();
  expect(before.active).toBe(true);
  expect(before.display).not.toBe('none');

  const box = await page.locator('.ge-main-canvas').boundingBox();
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  const dispatched = await page.evaluate(({ cx, cy }) => {
    const canvas = document.querySelector('.ge-main-canvas');
    const touch = (id, x, y) => new Touch({
      identifier: id,
      target: canvas,
      clientX: x,
      clientY: y,
      pageX: x,
      pageY: y,
      screenX: x,
      screenY: y,
      radiusX: 1,
      radiusY: 1,
      force: 1,
    });
    const fire = (type, touches) => {
      canvas.dispatchEvent(new TouchEvent(type, {
        touches,
        targetTouches: touches,
        changedTouches: touches,
        bubbles: true,
        cancelable: true,
      }));
    };
    try {
      fire('touchstart', [touch(1, cx, cy)]);
      fire('touchstart', [touch(1, cx - 40, cy), touch(2, cx + 40, cy)]);
      fire('touchmove', [touch(1, cx - 100, cy), touch(2, cx + 100, cy)]);
      return 'ok';
    } catch (error) {
      return `error: ${error.message}`;
    }
  }, { cx, cy });
  expect(dispatched).toBe('ok');

  await expect.poll(async () => (await read()).zoom).toBeGreaterThan(before.zoom);
  const after = await read();
  expect(after.active).toBe(true);
  expect(after.display).not.toBe('none');
  expect(after.canvasWidth).toBeGreaterThan(before.canvasWidth);
  expect(after.overlayWidth).toBeGreaterThan(before.overlayWidth);
  expect(after.center.x).toBeCloseTo(before.center.x, 4);
  expect(after.center.y).toBeCloseTo(before.center.y, 4);
});
