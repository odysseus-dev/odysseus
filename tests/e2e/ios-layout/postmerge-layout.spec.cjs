const { test, expect } = require('@playwright/test');
const fs = require('node:fs');
const path = require('node:path');

async function openApp(page) {
  const response = await page.goto('/', { waitUntil: 'domcontentloaded' });
  expect(response?.ok()).toBeTruthy();
  // The runtime currently produces two #message nodes. Select the
  // initialized composer while diagnosing whether both are visible.
  const composers = await page.locator('textarea#message').evaluateAll(nodes =>
    nodes.map((el, index) => ({
      index,
      initialized: el.dataset.startupPreserveBound === '1',
      visible: !!el.getClientRects().length &&
        getComputedStyle(el).visibility !== 'hidden',
      parent: el.parentElement?.className || '',
    }))
  );
  if (composers.length !== 1) {
    console.log('Composer DOM diagnostic:', JSON.stringify(composers));
  }
  const activeComposer = page.locator(
    'textarea#message[data-startup-preserve-bound="1"]'
  );
  await expect(activeComposer).toHaveCount(1);
  await expect(activeComposer).toBeVisible();
  expect(
    composers.filter(composer => composer.visible).length,
    'Exactly one composer should be visible'
  ).toBe(1);
}

function isMobileViewport(testInfo) {
  const width = testInfo.project.use?.viewport?.width || 0;
  return width > 0 && width <= 768;
}

/**
 * Reach Settings through genuine UI controls on either desktop or mobile viewports.
 * On mobile (<=768px), the rail is hidden and the sidebar must be opened via hamburger.
 */
async function openSettings(page, isMobile) {
  let settingsButton;
  if (isMobile) {
    const hamburger = page.locator('#hamburger-btn:visible').first();
    await expect(hamburger, 'Hamburger button must be visible on mobile').toBeVisible({ timeout: 5000 });
    await hamburger.click();
    const sidebar = page.locator('#sidebar:not(.hidden)');
    await expect(sidebar, 'Sidebar must open upon hamburger tap').toBeVisible({ timeout: 5000 });
    await page.waitForTimeout(300);
    settingsButton = sidebar.locator('#user-bar-settings');
  } else {
    settingsButton = page.locator('#rail-settings:visible, #user-bar-settings:visible').first();
  }

  await expect(settingsButton, 'Settings button must be reachable and visible').toBeVisible({ timeout: 5000 });
  await settingsButton.click();
  const dialog = page.locator('#settings-modal');
  await expect(dialog, 'Settings modal must become visible').toBeVisible({ timeout: 5000 });
  return dialog;
}

/**
 * Reach Notes through genuine UI controls on either desktop or mobile viewports.
 */
async function openNotes(page, isMobile) {
  let notesButton;
  if (isMobile) {
    const hamburger = page.locator('#hamburger-btn:visible').first();
    await expect(hamburger, 'Hamburger button must be visible on mobile').toBeVisible({ timeout: 5000 });
    await hamburger.click();
    const sidebar = page.locator('#sidebar:not(.hidden)');
    await expect(sidebar, 'Sidebar must open upon hamburger tap').toBeVisible({ timeout: 5000 });
    await page.waitForTimeout(300);
    notesButton = sidebar.locator('#tool-notes-btn');
  } else {
    notesButton = page.locator('#rail-notes:visible, #tool-notes-btn:visible').first();
  }

  await expect(notesButton, 'Notes button must be reachable and visible').toBeVisible({ timeout: 5000 });
  await notesButton.click();
  const realNotes = page.locator('.notes-pane').first();
  await expect(realNotes, 'Notes pane must become visible').toBeVisible({ timeout: 5000 });
  return realNotes;
}

/**
 * Reach Document editor through genuine UI controls on either desktop or mobile viewports.
 */
async function openDocument(page, isMobile) {
  let docButton;
  if (isMobile) {
    const hamburger = page.locator('#hamburger-btn:visible').first();
    await expect(hamburger, 'Hamburger button must be visible on mobile').toBeVisible({ timeout: 5000 });
    await hamburger.click();
    const sidebar = page.locator('#sidebar:not(.hidden)');
    await expect(sidebar, 'Sidebar must open upon hamburger tap').toBeVisible({ timeout: 5000 });
    await page.waitForTimeout(300);
    docButton = sidebar.locator('#library-new-doc-btn');
  } else {
    docButton = page.locator('#library-new-doc-btn:visible').first();
    if (!(await docButton.count())) {
      const hamburger = page.locator('#hamburger-btn:visible').first();
      if (await hamburger.count()) {
        await hamburger.click();
        await page.waitForTimeout(300);
        docButton = page.locator('#sidebar:not(.hidden) #library-new-doc-btn');
      }
    }
  }

  await expect(docButton, 'Document creation button must be reachable and visible').toBeVisible({ timeout: 5000 });
  await docButton.click();
  const docPane = page.locator('.doc-editor-pane').first();
  await expect(docPane, 'Document editor pane must become visible').toBeVisible({ timeout: 10000 });
  return docPane;
}

test('renders actual Odysseus UI and captures review screenshots', async ({ page }, testInfo) => {
  await openApp(page);
  const out = testInfo.config.metadata.evidenceDir;
  fs.mkdirSync(out, { recursive: true });
  const name = testInfo.project.name;
  const isMobile = isMobileViewport(testInfo);

  // 1. Chat screenshot (default view)
  await page.screenshot({ path: path.join(out, `${name}-chat.png`), fullPage: false, animations: 'disabled' });

  // 2. Settings screenshot via actual user-visible navigation
  await openApp(page);
  await openSettings(page, isMobile);
  await page.screenshot({ path: path.join(out, `${name}-settings.png`), fullPage: false, animations: 'disabled' });

  // 3. Notes screenshot via actual user-visible navigation
  await openApp(page);
  await openNotes(page, isMobile);
  await page.screenshot({ path: path.join(out, `${name}-notes.png`), fullPage: false, animations: 'disabled' });

  testInfo.annotations.push({ type: 'evidence', description: out });
});

test('viewport meta does not restrict user zoom', async ({ page }) => {
  await openApp(page);
  const meta = await page.locator('meta[name="viewport"]').getAttribute('content');
  expect(meta || '').not.toMatch(/maximum-scale\s*=\s*1(?:\b|\.)/i);
  expect(meta || '').not.toMatch(/user-scalable\s*=\s*no/i);
});

test('browser-owned window scrolling is not globally reset', async ({ page }) => {
  await openApp(page);
  const value = await page.evaluate(async () => {
    document.documentElement.style.overflowY = 'auto';
    document.body.style.overflowY = 'auto';
    document.body.style.height = 'auto';
    document.body.style.minHeight = '3200px';
    const spacer = document.createElement('div');
    spacer.style.cssText = 'position:absolute;top:3100px;width:1px;height:10px;pointer-events:none;';
    document.body.appendChild(spacer);
    window.scrollTo(0, 250);
    await new Promise(resolve => setTimeout(resolve, 150));
    return window.scrollY;
  });
  expect(value).toBeGreaterThan(100);
});

test('CSS cascade rules for mobile Notes and Documents respect safe areas', async ({ page }, testInfo) => {
  test.skip(!isMobileViewport(testInfo), 'Only mobile viewports <=768px');
  await openApp(page);
  const results = await page.evaluate(() => {
    document.documentElement.style.setProperty('--safe-top', '44px');
    document.documentElement.style.setProperty('--sheet-top', '68px');
    document.documentElement.style.setProperty('--app-height', '844px');
    const values = {};
    for (const [key, bodyClass, paneClass] of [
      ['notes', 'notes-view', 'notes-pane'],
      ['document', 'doc-view', 'doc-editor-pane'],
    ]) {
      const pane = document.createElement('section');
      pane.className = paneClass;
      pane.style.opacity = '0'; // CSS cascade regression check
      document.body.appendChild(pane);
      document.body.classList.add(bodyClass);
      const style = window.getComputedStyle(pane);
      values[key] = {
        top: style.top,
        height: style.height,
        insetTop: pane.getBoundingClientRect().top,
      };
      pane.remove();
      document.body.classList.remove(bodyClass);
    }
    return values;
  });
  for (const key of ['notes', 'document']) {
    expect(results[key].top, key).toBe('68px');
    expect(parseFloat(results[key].height), key).toBeGreaterThanOrEqual(770);
  }
});

test('real Notes and Document panes honor safe-area geometry in the live application', async ({ page }, testInfo) => {
  const isMobile = isMobileViewport(testInfo);
  test.skip(!isMobile, 'Only mobile viewports <=768px');
  await openApp(page);
  await expect(page.locator('#execution-policy')).toBeHidden();

  // Configure simulated safe-area insets (e.g. iPhone notch / Dynamic Island)
  await page.evaluate(() => {
    document.documentElement.style.setProperty('--safe-top', '44px');
    document.documentElement.style.setProperty('--sheet-top', '68px');
    document.documentElement.style.setProperty('--app-height', '844px');
  });

  // 1. Verify actual Notes UI
  const realNotes = await openNotes(page, isMobile);
  const notesMetrics = await realNotes.evaluate(el => {
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return {
      top: style.top,
      height: style.height,
      maxHeight: style.maxHeight,
      rectTop: rect.top,
      rectHeight: rect.height,
    };
  });

  expect(notesMetrics.top, 'Real Notes pane top must match --sheet-top').toBe('68px');
  expect(parseFloat(notesMetrics.height), 'Real Notes pane height must respect safe area').toBeGreaterThanOrEqual(770);
  expect(notesMetrics.rectTop, 'Real Notes pane must not overlap the 44px safe-area top notch').toBeGreaterThanOrEqual(44);

  // 2. Verify actual Document UI
  await openApp(page);
  await page.evaluate(() => {
    document.documentElement.style.setProperty('--safe-top', '44px');
    document.documentElement.style.setProperty('--sheet-top', '68px');
    document.documentElement.style.setProperty('--app-height', '844px');
  });

  const realDoc = await openDocument(page, isMobile);
  const docMetrics = await realDoc.evaluate(el => {
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return {
      top: style.top,
      height: style.height,
      maxHeight: style.maxHeight,
      rectTop: rect.top,
      rectHeight: rect.height,
    };
  });

  expect(docMetrics.top, 'Real Document pane top must match --sheet-top').toBe('68px');
  expect(parseFloat(docMetrics.height), 'Real Document pane height must respect safe area').toBeGreaterThanOrEqual(770);
  expect(docMetrics.rectTop, 'Real Document pane must not overlap the 44px safe-area top notch').toBeGreaterThanOrEqual(44);
});

test('restored floating windows clamp away from a left safe area', async ({ page }, testInfo) => {
  test.skip(isMobileViewport(testInfo), 'Geometry test uses desktop resizable windows');
  await openApp(page);
  const value = await page.evaluate(async () => {
    document.documentElement.style.setProperty('--safe-left', '58px');
    document.body.style.setProperty('padding-left', '58px', 'important');
    const probe = document.createElement('div');
    probe.style.cssText = 'position:fixed;left:10px;top:80px;width:420px;height:250px;z-index:999999;';
    document.body.appendChild(probe);
    const key = 'odysseus-layout-restore-test';
    localStorage.setItem(key, JSON.stringify({ w: 480, h: 280 }));
    try {
      // Body horizontal padding transitions over 160ms. Wait for the
      // simulated safe-area change to settle before restoring geometry.
      await new Promise(resolve => setTimeout(resolve, 300));

      const padAtRestore = parseFloat(
        getComputedStyle(document.body).paddingLeft
      );

      if (Math.abs(padAtRestore - 58) > 0.5) {
        throw new Error(
          `Safe-area fixture did not settle: ${padAtRestore}px`
        );
      }

      // Verify the running server actually serves the patched module.
      const response = await fetch(
        '/static/js/windowResize.js',
        { cache: 'no-store' }
      );
      if (!response.ok) {
        throw new Error('Cannot fetch windowResize.js');
      }
      const moduleSource = await response.text();
      if (!moduleSource.includes('const rightmostLeft = Math.max(padLeft')) {
        throw new Error('Running server is serving unpatched windowResize.js');
      }

      const { makeWindowResizable } = await import('/static/js/windowResize.js');
      makeWindowResizable(probe, { storageKey: key, mobileSkip: 768 });
      await new Promise(resolve => setTimeout(resolve, 300));
      return {
        left: parseFloat(probe.style.left),
        width: parseFloat(probe.style.width),
        paddingLeft: parseFloat(getComputedStyle(document.body).paddingLeft),
        viewportWidth: window.innerWidth,
      };
    } finally {
      localStorage.removeItem(key);
      probe.remove();
    }
  });

  expect(value.paddingLeft).toBeGreaterThanOrEqual(58);
  expect(value.width).toBe(480);
  expect(value.left).toBeGreaterThanOrEqual(value.paddingLeft);
});

/**
 * Replace window.visualViewport with one the test can resize. Playwright cannot
 * show Safari's toolbar or an on-screen keyboard, so both are reported as a
 * visible area shorter than the layout viewport.
 */
async function fakeVisualViewport(page, { hiddenHeight, standalone = false }) {
  await page.addInitScript(({ initialHidden, isStandalone }) => {
    let hidden = initialHidden;
    let scale = 1;
    const viewport = new EventTarget();
    Object.defineProperties(viewport, {
      height: { get: () => window.innerHeight / scale - hidden },
      width: { get: () => window.innerWidth / scale },
      offsetTop: { value: 0 },
      offsetLeft: { value: 0 },
      scale: { get: () => scale },
    });
    Object.defineProperty(window, 'visualViewport', { configurable: true, value: viewport });
    window.__setHiddenHeight = (next) => { hidden = next; };
    window.__setPinchZoom = (next) => { scale = next; };
    if (isStandalone) {
      const realMatchMedia = window.matchMedia.bind(window);
      window.matchMedia = (query) => {
        const result = realMatchMedia(query);
        if (query !== '(display-mode: standalone)') return result;
        Object.defineProperty(result, 'matches', { value: true });
        return result;
      };
    }
  }, { initialHidden: hiddenHeight, isStandalone: standalone });
}

const setKeyboard = (page, height) => page.evaluate((next) => {
  window.__setHiddenHeight(next);
  window.visualViewport.dispatchEvent(new Event('resize'));
}, height);

const bodyHeight = page => page.evaluate(() => document.body.getBoundingClientRect().height);

test('shell height matches the visible screen on load, rotation and page restore', async ({ page }, testInfo) => {
  test.skip(!isMobileViewport(testInfo), 'Only mobile viewports <=768px');
  await fakeVisualViewport(page, { hiddenHeight: 80 });
  await openApp(page);
  const full = await page.evaluate(() => window.innerHeight);
  await expect.poll(() => bodyHeight(page), 'first load, before any scroll').toBe(full - 80);

  for (const [eventName, hidden] of [['orientationchange', 50], ['pageshow', 20]]) {
    await page.evaluate(([name, next]) => {
      window.__setHiddenHeight(next);
      window.dispatchEvent(new Event(name));
    }, [eventName, hidden]);
    await expect.poll(() => bodyHeight(page), eventName).toBe(full - hidden);
  }
});

test('shell height follows the keyboard opening and closing', async ({ page }, testInfo) => {
  test.skip(!isMobileViewport(testInfo), 'Only mobile viewports <=768px');
  await fakeVisualViewport(page, { hiddenHeight: 0 });
  await openApp(page);
  const full = await page.evaluate(() => window.innerHeight);

  await setKeyboard(page, 300);
  await expect(page.locator('html')).toHaveClass(/keyboard-open/);
  await expect.poll(() => bodyHeight(page), 'keyboard open').toBe(full - 300);
  // The composer slides in for 0.8s after load, so wait for where it settles.
  await expect.poll(async () => {
    const composer = await page.locator('.chat-input-bar').boundingBox();
    return composer.y + composer.height;
  }, { message: 'composer stays above the keyboard', timeout: 3_000 }).toBeLessThanOrEqual(full - 300);

  await setKeyboard(page, 0);
  await expect(page.locator('html')).not.toHaveClass(/keyboard-open/);
  await expect.poll(() => bodyHeight(page), 'keyboard closed').toBe(full);
});

test('installed app keeps the stylesheet shell height', async ({ page }, testInfo) => {
  test.skip(!isMobileViewport(testInfo), 'Only mobile viewports <=768px');
  await fakeVisualViewport(page, { hiddenHeight: 80, standalone: true });
  await openApp(page);
  // init.js has run once it reports the composer clearance.
  await expect.poll(() => page.evaluate(() =>
    document.documentElement.style.getPropertyValue('--composer-clearance'))).not.toBe('');
  expect(await page.evaluate(() =>
    document.documentElement.style.getPropertyValue('--app-height'))).toBe('');
});

for (const [panel, button, field] of [
  ['Library', '#tool-library-btn', '#doclib-search'],
  ['Cookbook', '#tool-cookbook-btn', '#cookbook-dl-repo'],
  ['Tasks', '#tool-tasks-btn', '#tasks-search'],
  ['Compare', '#tool-compare-btn', '#compare-model-overlay input[type="number"]'],
]) {
  test(`${panel} keeps its field on screen when the keyboard opens`, async ({ page }, testInfo) => {
    test.skip(!isMobileViewport(testInfo), 'Only mobile viewports <=768px');
    await fakeVisualViewport(page, { hiddenHeight: 0 });
    await openApp(page);
    await page.waitForLoadState('load');
    await expect(page.locator('#app-loader')).toHaveCount(0);
    // The sheet is under test, not the sidebar, which can close itself during a slow startup
    await page.locator(button).dispatchEvent('click');
    const input = page.locator(field).first();
    await input.click(); // waits for the sheet to stop moving
    const before = await input.boundingBox();

    await setKeyboard(page, 300);
    await expect(page.locator('html')).toHaveClass(/keyboard-open/);
    const after = await input.boundingBox();
    const visible = await page.evaluate(() => window.visualViewport.height);
    expect(after.y, 'field is not pushed off the top').toBeGreaterThanOrEqual(0);
    expect(after.y + after.height, 'field is not behind the keyboard').toBeLessThanOrEqual(visible);
    expect(after.y, 'field does not move').toBeCloseTo(before.y, 0);
  });
}

test('Cookbook does not fold Direct Download while its field is still on screen', async ({ page }, testInfo) => {
  test.skip(!isMobileViewport(testInfo), 'Only mobile viewports <=768px');
  await openApp(page);
  await page.waitForLoadState('load');
  await expect(page.locator('#app-loader')).toHaveCount(0);
  await page.locator('#tool-cookbook-btn').dispatchEvent('click');

  const input = page.locator('#cookbook-dl-repo').first();
  await expect(input).toBeVisible();
  await expect(page.locator('#cookbook-modal .modal-content')).not.toHaveClass(/cookbook-modal-entering/);

  // Wait until Cookbook content is tall enough to scroll past Direct Download.
  await expect.poll(() => page.evaluate(() => {
    const host = document.querySelector('#cookbook-modal .modal-content');
    const field = document.getElementById('cookbook-dl-repo');
    if (!host || !field) return false;
    const hr = host.getBoundingClientRect();
    const fr = field.getBoundingClientRect();
    return host.scrollHeight > host.clientHeight + (fr.bottom - hr.top) + 120;
  }), { message: 'Cookbook list loads enough content to scroll', timeout: 15_000 }).toBe(true);

  const geom = await page.evaluate(() => {
    const host = document.querySelector('#cookbook-modal .modal-content');
    const card = document.getElementById('cookbook-dl-tab-fold').closest('.admin-card');
    const field = document.getElementById('cookbook-dl-repo');
    const hr = host.getBoundingClientRect();
    const cr = card.getBoundingClientRect();
    const fr = field.getBoundingClientRect();
    return {
      cardOffset: cr.top - hr.top,
      fieldTopOffset: fr.top - hr.top,
      fieldBottomOffset: fr.bottom - hr.top,
    };
  });

  // Scroll until the card's top edge is out of view above the scroller, while
  // #cookbook-dl-repo itself is still completely on screen.
  const partialScroll = Math.ceil(geom.cardOffset + 20);
  expect(partialScroll, 'field stays below the top edge at partialScroll').toBeLessThan(geom.fieldTopOffset);
  await page.evaluate((y) => {
    const host = document.querySelector('#cookbook-modal .modal-content');
    host.scrollTop = y;
  }, partialScroll);
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));

  await expect(page.locator('#cookbook-dl-tab-fold')).not.toHaveClass(/is-folded/);
  await input.click({ timeout: 5_000 });
  await expect(input).toBeFocused();

  // Scrolling completely past the field (after blurring it) still auto-folds.
  await input.evaluate(el => el.blur());
  const pastFieldScroll = Math.ceil(geom.fieldBottomOffset + 40);
  await page.evaluate((y) => {
    const host = document.querySelector('#cookbook-modal .modal-content');
    host.scrollTop = y;
  }, pastFieldScroll);
  await expect(page.locator('#cookbook-dl-tab-fold')).toHaveClass(/is-folded/);
});

test('rotating while zoomed in does not keep the old shell height', async ({ page }, testInfo) => {
  test.skip(!isMobileViewport(testInfo), 'Only mobile viewports <=768px');
  await fakeVisualViewport(page, { hiddenHeight: 0 });
  await openApp(page);
  const { width, height } = page.viewportSize();
  await expect.poll(() => bodyHeight(page)).toBe(height);

  await page.evaluate(() => window.__setPinchZoom(2));
  await page.setViewportSize({ width: height, height: width });
  await page.evaluate(() => window.dispatchEvent(new Event('orientationchange')));
  await expect.poll(() => bodyHeight(page)).toBeCloseTo(width, 0);
});
