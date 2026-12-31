import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright';

const origin = process.env.ODYSSEUS_TEST_STATIC_ORIGIN;
assert.ok(origin, 'ODYSSEUS_TEST_STATIC_ORIGIN must be set');

const browser = await chromium.launch({ headless: true });
try {
  for (const device of ['desktop', 'mobile']) {
    const mobile = device === 'mobile';
    const context = await browser.newContext({
      viewport: mobile ? { width: 390, height: 844 } : { width: 1440, height: 1000 },
      hasTouch: mobile,
      isMobile: mobile,
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.stack || String(error)));

    let rev = 1;
    const serverNote = {
      id: 'n1',
      title: 'Shared note',
      note_type: 'note',
      content: 'Original note text',
      updated_at: '2026-12-31T10:00:00Z',
      body_revision: 'rev-1',
      can_edit: true,
      is_owner: true,
      sort_order: 0,
    };
    const putRequests = [];

    await page.route('**/api/**', async route => {
      const request = route.request();
      const pathname = new URL(request.url()).pathname;
      const method = request.method();

      if (pathname === '/api/notes' && method === 'GET') {
        await route.fulfill({ json: { notes: [{ ...serverNote }], me: 'alex' } });
        return;
      }
      if (pathname === `/api/notes/${serverNote.id}` && method === 'GET') {
        await route.fulfill({ json: { ...serverNote } });
        return;
      }
      if (pathname === `/api/notes/${serverNote.id}` && method === 'PUT') {
        const body = request.postDataJSON();
        putRequests.push(body);
        const staleRev = body.body_revision && body.body_revision !== serverNote.body_revision;
        const staleBase = body.base_updated_at && body.base_updated_at !== serverNote.updated_at;
        if (staleRev || staleBase) {
          await route.fulfill({
            status: 409,
            json: { detail: { message: 'Note changed elsewhere', note: { ...serverNote } } },
          });
          return;
        }
        rev += 1;
        if (typeof body.title === 'string') serverNote.title = body.title;
        if (typeof body.content === 'string') serverNote.content = body.content;
        serverNote.body_revision = `rev-${rev}`;
        serverNote.updated_at = `2026-12-31T10:0${rev}:00Z`;
        await route.fulfill({ json: { ...serverNote } });
        return;
      }
      await route.fulfill({ json: {} });
    });

    await page.goto(`${origin}/static/js/panels.js`);
    const shell = fs.readFileSync(new URL('../../static/index.html', import.meta.url), 'utf8');
    const styles = [...shell.matchAll(/<link[^>]+rel="stylesheet"[^>]*>/g)].map(m => m[0]).join('\n');
    await page.setContent(
      `<html><head><meta name="viewport" content="width=device-width,initial-scale=1">${styles}</head>`
      + `<body class="${mobile ? 'notes-mobile-mode' : ''}"><div id="chat-container"></div><div id="toast"></div>`
      + `<button id="tool-notes-btn"><span id="notes-new-note-btn"></span></button><button id="rail-notes"></button></body></html>`
    );
    await page.evaluate(() => {
      localStorage.setItem('odysseus-notes-first-open-hint-v1', '1');
    });
    await page.evaluate(async () => {
      const mod = await import('/static/js/features/notes/index.js');
      window.testNotes = mod;
      mod.openPanel();
    });

    const card = page.locator('.note-card[data-note-id="n1"]');
    await card.waitFor();

    const openCard = async () => {
      const title = page.locator('.note-card[data-note-id="n1"] .note-card-title');
      if (mobile) await title.tap();
      else await title.click();
      await page.locator('.note-form.note-form-new .note-form-content').waitFor();
    };

    // 1. Open note, press Escape, change it somewhere else, open it again, save.
    await openCard();
    const textarea = page.locator('.note-form.note-form-new .note-form-content');
    assert.equal(await textarea.inputValue(), 'Original note text');
    await textarea.press('Escape');
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });

    // Simulate external change on the server.
    rev = 2;
    serverNote.content = 'Newer text written elsewhere';
    serverNote.body_revision = 'rev-2';
    serverNote.updated_at = '2026-12-31T10:12:00Z';

    await openCard();
    assert.equal(await textarea.inputValue(), 'Newer text written elsewhere');
    const putsBeforeSave = putRequests.length;
    await page.locator('.note-form.note-form-new .note-form-save').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    await page.locator('.note-card[data-note-id="n1"]').waitFor();
    assert.ok((await page.locator('.note-card[data-note-id="n1"]').textContent()).includes('Newer text written elsewhere'));
    assert.equal(serverNote.content, 'Newer text written elsewhere');
    assert.equal(putRequests.length, putsBeforeSave, 'saving unchanged newer text must not overwrite');

    // 2. Unsaved draft + Escape + external change + reopen -> newer text still wins.
    await openCard();
    await textarea.fill('Unsaved stale draft');
    await textarea.press('Escape');
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });

    rev = 3;
    serverNote.content = 'Newer text revision 3';
    serverNote.body_revision = 'rev-3';
    serverNote.updated_at = '2026-12-31T10:13:00Z';

    await openCard();
    assert.equal(await textarea.inputValue(), 'Newer text revision 3');
    await page.locator('.note-form.note-form-new .note-form-save').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    assert.equal(serverNote.content, 'Newer text revision 3');

    // 3. Concurrent edit while form is open -> 409 conflict banner -> Reload shows newer copy.
    await openCard();
    await textarea.fill('Local concurrent edit');

    rev = 4;
    serverNote.content = 'Remote concurrent edit';
    serverNote.body_revision = 'rev-4';
    serverNote.updated_at = '2026-12-31T10:14:00Z';

    await page.locator('.note-form.note-form-new .note-form-save').click();
    const conflictBanner = page.locator('.note-form.note-form-new .note-form-conflict');
    await conflictBanner.waitFor();
    assert.equal(serverNote.content, 'Remote concurrent edit');

    await conflictBanner.locator('.note-form-conflict-reload').click();
    await page.waitForFunction(
      () => document.querySelector('.note-form.note-form-new .note-form-content')?.value === 'Remote concurrent edit'
    );
    await page.locator('.note-form.note-form-new .note-form-save').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    assert.equal(serverNote.content, 'Remote concurrent edit');

    assert.deepEqual(errors, [], `unexpected page errors on ${device}`);
    await context.close();
    console.log(JSON.stringify({ device, ok: true, puts: putRequests.length }));
  }
} finally {
  await browser.close();
}
