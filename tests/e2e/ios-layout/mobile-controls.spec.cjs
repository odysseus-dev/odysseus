const { test, expect } = require('@playwright/test');

test.use({
  launchOptions: { firefoxUserPrefs: { 'dom.storage.enabled': false } },
});

test('mobile sidebar and chat send work when site storage is blocked', async ({ page, request, browserName }) => {
  test.skip(!test.info().project.use.hasTouch || page.viewportSize().width > 768);
  const response = await request.post('/api/session', { form: { name: 'Touch test', skip_validation: 'true' } });
  expect(response.ok()).toBeTruthy();
  const { id } = await response.json();
  // Firefox returns null with DOM storage disabled. Other browsers can throw on access.
  if (browserName !== 'firefox') {
    await page.addInitScript(() => {
      for (const key of ['localStorage', 'sessionStorage']) {
        Object.defineProperty(window, key, {
          get() { throw new DOMException('Site storage blocked', 'SecurityError'); },
        });
      }
    });
  }
  await page.route('**/api/chat_stream', route => route.fulfill({
    contentType: 'text/event-stream',
    body: 'data: [DONE]\n\n',
  }));
  await page.goto('/#' + id);
  if (browserName === 'firefox') {
    expect(await page.evaluate(() => !window.localStorage && !window.sessionStorage)).toBe(true);
  }
  const menu = page.locator('#hamburger-btn');
  await expect(menu).toHaveAttribute('aria-expanded', 'false');
  await menu.tap();
  await expect(page.locator('#sidebar')).toBeVisible();
  await page.touchscreen.tap(20, 200); // Outside the right-hand drawer.
  await expect(page.locator('#sidebar')).toBeHidden();

  await page.locator('textarea#message').fill('Touch test message');
  const sent = page.waitForRequest('**/api/chat_stream');
  await page.locator('.send-btn').tap();
  const post = await sent;
  expect(post.method()).toBe('POST');
  expect(post.postData()).toContain('Touch test message');
  expect(post.postData()).toContain(id);
});
