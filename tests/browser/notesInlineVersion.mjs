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
    let nextId = 2;
    const notesById = new Map([
      ['n1', {
        id: 'n1',
        title: 'Shared note',
        note_type: 'note',
        content: 'Original note text',
        updated_at: '2026-12-31T10:00:00Z',
        body_revision: 'rev-1',
        can_edit: true,
        is_owner: true,
        sort_order: 0,
      }],
      ['c1', {
        id: 'c1',
        title: 'Week plan',
        note_type: 'checklist',
        content: '## Monday\n- [ ] a1\n- [ ] a2\n## Tuesday\n- [ ] b1',
        updated_at: '2026-12-31T10:00:00Z',
        body_revision: 'crev-1',
        can_edit: true,
        is_owner: true,
        sort_order: 1,
      }],
      ['c2', {
        id: 'c2',
        title: 'Plain list',
        note_type: 'checklist',
        content: 'milk\neggs',
        updated_at: '2026-12-31T10:00:00Z',
        body_revision: 'c2rev-1',
        can_edit: true,
        is_owner: true,
        sort_order: 2,
      }],
    ]);
    const serverNote = notesById.get('n1');
    const putRequests = [];

    await page.route('**/api/**', async route => {
      const request = route.request();
      const pathname = new URL(request.url()).pathname;
      const method = request.method();

      if (pathname === '/api/notes' && method === 'GET') {
        await route.fulfill({ json: { notes: [...notesById.values()].map(n => ({ ...n })), me: 'alex' } });
        return;
      }
      if (pathname === '/api/notes' && method === 'POST') {
        const body = request.postDataJSON();
        const created = {
          id: `new-${nextId++}`,
          title: body.title || '',
          note_type: body.note_type || 'note',
          content: body.content || '',
          updated_at: '2026-12-31T10:30:00Z',
          body_revision: `nrev-${nextId}`,
          can_edit: true,
          is_owner: true,
          sort_order: -1,
        };
        notesById.set(created.id, created);
        await route.fulfill({ json: { ...created } });
        return;
      }
      const noteMatch = /^\/api\/notes\/([^/]+)$/.exec(pathname);
      if (noteMatch && method === 'GET') {
        const target = notesById.get(noteMatch[1]);
        await route.fulfill({ status: target ? 200 : 404, json: target ? { ...target } : {} });
        return;
      }
      if (noteMatch && method === 'PUT') {
        const target = notesById.get(noteMatch[1]);
        const body = request.postDataJSON();
        putRequests.push(body);
        const staleRev = body.body_revision && body.body_revision !== target.body_revision;
        const staleBase = body.base_updated_at && body.base_updated_at !== target.updated_at;
        if (staleRev || staleBase) {
          await route.fulfill({
            status: 409,
            json: { detail: { message: 'Note changed elsewhere', note: { ...target } } },
          });
          return;
        }
        rev += 1;
        if (typeof body.title === 'string') target.title = body.title;
        if (typeof body.content === 'string') target.content = body.content;
        if (typeof body.note_type === 'string') target.note_type = body.note_type;
        target.body_revision = `rev-${rev}`;
        target.updated_at = `2026-12-31T10:${String(rev).padStart(2, '0')}:00Z`;
        await route.fulfill({ json: { ...target } });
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

    const openCard = async (id = 'n1', bodySel = '.note-form-content') => {
      const title = page.locator(`.note-card[data-note-id="${id}"] .note-card-title`);
      if (mobile) await title.tap();
      else await title.click();
      await page.locator(`.note-form.note-form-new ${bodySel}`).first().waitFor();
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

    // 4. Stale draft stays available across typing & saving until explicitly discarded.
    await openCard('n1');
    await textarea.fill('My precious stale draft');
    await textarea.press('Escape');
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    rev += 1;
    serverNote.content = 'Server moved on again';
    serverNote.body_revision = `rev-${rev}`;
    serverNote.updated_at = `2026-12-31T10:${String(rev).padStart(2, '0')}:00Z`;

    await openCard('n1');
    await page.locator('.note-form.note-form-new .note-form-draft-notice').waitFor();
    await textarea.fill('Fresh saved edit');
    await page.locator('.note-form.note-form-new .note-form-save').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    assert.equal(serverNote.content, 'Fresh saved edit');

    await openCard('n1');
    await page.locator('.note-form.note-form-new .note-form-draft-notice').waitFor();
    await page.locator('.note-form.note-form-new .note-form-draft-discard').click();
    await page.locator('.note-form.note-form-new .note-form-draft-notice').waitFor({ state: 'detached' });
    await page.locator('.note-form.note-form-new .note-form-cancel').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });

    // 5. Checklist: Note -> Todo keeps headings, and removing a2 keeps b1 under Tuesday.
    await openCard('c1', '.note-todo-row');
    await page.locator('.note-form.note-form-new .note-form-type-pill[data-type="note"]').click();
    assert.equal(await textarea.inputValue(), '## Monday\n- [ ] a1\n- [ ] a2\n## Tuesday\n- [ ] b1');
    await page.locator('.note-form.note-form-new .note-form-type-pill[data-type="todo"]').click();
    await page.locator('.note-form.note-form-new .note-todo-row').nth(1).locator('.note-todo-remove').click();
    await page.locator('.note-form.note-form-new .note-form-save').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    assert.equal(notesById.get('c1').content, '## Monday\n- [ ] a1\n## Tuesday\n- [ ] b1');

    // 6. Checklist with plain text and no task lines does not duplicate on title edit.
    await openCard('c2', '.note-todo-row');
    await page.locator('.note-form.note-form-new .note-form-title').fill('Groceries');
    await page.locator('.note-form.note-form-new .note-form-save').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    assert.equal(notesById.get('c2').content, '- [ ] milk\n- [ ] eggs');

    // 7. New note left with Escape -> reopen -> Save -> next new note is empty (no duplicate).
    await page.evaluate(() => window.testNotes.newNote());
    await textarea.waitFor();
    await textarea.fill('Buy bread');
    await page.waitForTimeout(350);
    await textarea.press('Escape');
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    await page.evaluate(() => window.testNotes.newNote());
    await textarea.waitFor();
    assert.equal(await textarea.inputValue(), 'Buy bread');
    await page.locator('.note-form.note-form-new .note-form-save').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });
    await page.evaluate(() => window.testNotes.newNote());
    await textarea.waitFor();
    assert.equal(await textarea.inputValue(), '');
    await page.locator('.note-form.note-form-new .note-form-cancel').click();
    await page.locator('.note-form.note-form-new').waitFor({ state: 'detached' });

    assert.deepEqual(errors, [], `unexpected page errors on ${device}`);
    await context.close();
    console.log(JSON.stringify({ device, ok: true, puts: putRequests.length }));
  }
} finally {
  await browser.close();
}
