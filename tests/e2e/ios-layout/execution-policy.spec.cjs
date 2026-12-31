const { test, expect } = require('@playwright/test');

test('chat settings show only the current chat’s confirmed, unexpired grant', async ({ page, request }) => {
  async function createChat(name) {
    const response = await request.post('/api/session', { form: { name, skip_validation: 'true' } });
    expect(response.ok()).toBeTruthy();
    return (await response.json()).id;
  }
  const first = await createChat('Workspace review');
  const second = await createChat('Separate chat');
  // The layout server runs without accounts. Simulate a signed-in owner and
  // a short grant, keeping the real chat navigation, settings and context meter.
  await page.route('**/api/auth/status', route => route.fulfill({
    json: { auth_enabled: true, authenticated: true, is_admin: true, username: 'owner' },
  }));
  let mode = 'ask';
  let unavailable = false;
  await page.route('**/api/sessions/*/execution-policy', route => {
    const req = route.request();
    if (unavailable && req.method() === 'GET') return route.fulfill({ status: 503, json: {} });
    if (req.method() === 'PUT') mode = req.postDataJSON().mode;
    const active = req.url().includes(first) ? mode : 'ask';
    const grant = active === 'ask' ? null : { status: 'active', permissions: ['workspace'], expires_at: 1010 };
    return route.fulfill({ json: { mode: active, grant, server_time: 1000 } });
  });

  await page.clock.install();
  await page.goto('/#' + first);
  const pill = page.locator('#chat-context-pill:not(.loading)');
  const select = page.locator('#execution-policy-select');
  const popup = page.locator('.chat-context-popup');
  const switchChat = id => page.evaluate(async sid => (await import('/static/js/sessions.js')).selectSession(sid), id);
  await expect(pill).toBeVisible();
  await expect(select).toBeEnabled();
  for (const label of ['Auto', 'YOLO']) {
    await pill.click();
    await expect(popup).toBeVisible();
    await select.selectOption(label.toLowerCase());
    await expect(pill).not.toContainText(/Auto|YOLO/);
    await page.click('#execution-policy-confirm');
    await expect(select).toBeEnabled();
    await page.keyboard.press('Escape');
    await expect(popup).toHaveCount(0);
    await expect(pill).toContainText(label, { useInnerText: true, timeout: 3000 });
    await expect(pill).toHaveAccessibleName(new RegExp(label));
    // A failed refresh must not make a confirmed grant look like Ask.
    unavailable = true;
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await expect(page.locator('#execution-policy-status')).toHaveText('Policy unavailable');
    await expect(select).toBeDisabled();
    await expect(pill).toContainText(label, { timeout: 2000 });
    unavailable = false;
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await expect(select).toBeEnabled();
    await expect(pill).toContainText(label);
    await page.reload();
    await expect(pill).toContainText(label);
    await switchChat(second);
    await expect(pill).not.toContainText(/Auto|YOLO/);
    await switchChat(first);
    await expect(pill).toContainText(label);
    await pill.click();
    await expect(pill).toHaveAttribute('aria-expanded', 'true');
    if (label === 'Auto') {
      await select.selectOption('ask');
      await expect(select).toBeEnabled();
    } else {
      await select.selectOption('auto');
      await expect(pill).toContainText('YOLO');
      await page.clock.fastForward(11000);
    }
    await expect(pill).not.toContainText(/Auto|YOLO/, { timeout: 3000 });
    await pill.click();
    await expect(popup).toHaveCount(0);
    await expect(pill).toHaveAttribute('aria-expanded', 'false');
    await expect(select).toHaveValue('ask');
  }
});
