import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { chromium } from 'playwright';

// The production approval-card renderer, sliced out of chatRenderer.js and run in a real browser
// with the same small adapters the other renderer tests use. The payload is the card a real gated
// compact run emits (pinned by tests/test_hv2_g03_approval_card_contract.py).
const renderer = await readFile(new URL('../static/js/chatRenderer.js', import.meta.url), 'utf8');
const fixture = JSON.parse(await readFile(new URL('./fixtures/hv2_tool_approval_card.json', import.meta.url), 'utf8'));
const start = renderer.indexOf('export function removeAskUserCards(');
const end = renderer.indexOf('\n/**\n * Add a message to the chat history.');
assert.ok(start > 0 && end > start, 'the approval card renderer is where this test expects it');
const email = await readFile(new URL('../static/js/emailApproval.js', import.meta.url), 'utf8');
const skills = await readFile(new URL('../static/js/skills.js', import.meta.url), 'utf8');
const skillLog = skills.slice(skills.indexOf('function _renderTestLog('), skills.indexOf('async function _testSkill('));
const code = [email, skillLog, renderer.slice(start, end)].join('\n').replaceAll('export function', 'function');
const markAnswered = renderer.slice(renderer.indexOf('function _markAskUserAnswered('), start);

let browser;
before(async () => { browser = await chromium.launch({ headless: true }); });
after(async () => { await browser?.close(); });

const payload = (extra = {}) => ({ ...structuredClone(fixture), approval_id: 'approval-123', session_id: 'chat-1', ...extra });

async function page_(action, data) {
  const page = await browser.newPage();
  try {
    await page.setContent('<main id="chat-history"></main><textarea id="message"></textarea><button class="send-btn">Send</button>');
    await page.evaluate(({ code, markAnswered }) => {
      const esc = value => { const node = document.createElement('div'); node.textContent = String(value ?? ''); return node.innerHTML; };
      window.uiModule = { esc, el: id => document.getElementById(id) };
      window.svgifyEmoji = text => text;
      window.approvals = [];
      document.addEventListener('odysseus:tool-approval', event => window.approvals.push(structuredClone(event.detail)));
      window.sent = 0;
      document.querySelector('.send-btn').addEventListener('click', () => { window.sent += 1; });
      (0, eval)(markAnswered + '\n' + code + '\n;window.__card = { renderAskUserCard, removeAskUserCards, toolPresentation, _renderTestLog };');
    }, { code, markAnswered });
    return await page.evaluate(action, data);
  } finally { await page.close(); }
}

test('the card shows the sealed call, its effect and its fingerprint, and offers no free-text answer', async () => {
  const result = await page_(p => {
    const card = window.__card.renderAskUserCard(p);
    return {
      kind: card.dataset.askUserKind,
      question: card.querySelector('.ask-user-question').textContent,
      action: card.querySelector('.ask-user-option-desc').textContent,
      labels: [...card.querySelectorAll('.ask-user-option-label')].map(n => n.textContent),
      other: !!card.querySelector('.ask-user-other, .ask-user-other-input'),
      live: document.querySelectorAll('.ask-user-card').length,
    };
  }, payload());
  assert.equal(result.kind, 'tool_approval');
  assert.equal(result.question, 'Allow this task to continue?');
  assert.equal(result.action, [
    'manage_notes',
    '{"action": "add", "title": "Hello", "content": "hello"}',
    'Effects: write_private',
    'Approval fingerprint: fc21a7bcafa9271c',
  ].join('\n'));
  assert.deepEqual(result.labels, ['Allow for this task', 'Allow for this chat session', 'Deny']);
  assert.equal(result.other, false, 'consent cannot be given by typing');
  assert.equal(result.live, 1);
});

test('each choice sends exactly its own id and decision once, then the card is answered', async () => {
  for (const [index, decision] of [[0, 'approve_task'], [1, 'approve'], [2, 'deny']]) {
    const outcome = await page_(({ p, i }) => {
      const card = window.__card.renderAskUserCard(p);
      const buttons = [...card.querySelectorAll('.ask-user-option')];
      buttons[i].click();
      const after = {
        approvals: window.approvals, answered: card.classList.contains('ask-user-answered'),
        remaining: card.querySelectorAll('.ask-user-option').length,
        answer: card.querySelector('.ask-user-answer-value')?.textContent, sent: window.sent,
      };
      buttons.forEach(b => b.click());
      return { ...after, again: window.approvals.length };
    }, { p: payload(), i: index });
    assert.deepEqual(outcome.approvals, [{
      approval_id: 'approval-123', decision, label: fixture.options[index].label, document_id: '',
    }]);
    assert.equal(outcome.answered, true);
    assert.equal(outcome.remaining, 0);
    assert.equal(outcome.answer, fixture.options[index].label);
    assert.equal(outcome.sent, 0, 'an approval is never sent as chat text');
    assert.equal(outcome.again, 1, 'a decided card cannot decide again');
  }
});

test('a stray digit key never answers an approval card, but still answers an ordinary question', async () => {
  const approval = await page_(async p => {
    window.__card.renderAskUserCard(p);
    for (const key of ['1', '2', '3']) document.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
    return { approvals: window.approvals.length, answered: !!document.querySelector('.ask-user-answered') };
  }, payload());
  assert.deepEqual(approval, { approvals: 0, answered: false });

  const question = await page_(async () => {
    window.__card.renderAskUserCard({ question: 'Which?', options: [{ label: 'One' }, { label: 'Two' }] });
    document.dispatchEvent(new KeyboardEvent('keydown', { key: '1', bubbles: true }));
    return { answered: document.querySelector('.ask-user-answer-value')?.textContent };
  });
  assert.deepEqual(question, { answered: 'One' });
});

test('markup in any field of the card is inert text', async () => {
  const hostile = '<img src=x onerror="window.__pwned=1"><script>window.__pwned=2</script><b>bold</b>';
  const result = await page_(async p => {
    const card = window.__card.renderAskUserCard(p);
    await new Promise(resolve => setTimeout(resolve, 150));
    return {
      pwned: window.__pwned ?? null,
      injected: card.querySelectorAll('img, script, b').length,
      action: card.querySelector('.ask-user-option-desc').textContent,
    };
  }, payload({
    question: hostile,
    options: fixture.options.map(o => ({ ...o, label: o.label + hostile, description: hostile })),
    action: { ...fixture.action, tool: hostile, content: hostile, digest: hostile, workspace: hostile },
  }));
  assert.equal(result.pwned, null);
  assert.equal(result.injected, 0);
  assert.ok(result.action.includes(hostile), 'the action text is shown literally, not interpreted');
});

test('a resolved card renders nothing, and a card without an id is an ordinary question that cannot approve', async () => {
  const result = await page_(async ({ resolved, anonymous }) => {
    const none = window.__card.renderAskUserCard(resolved);
    const card = window.__card.renderAskUserCard(anonymous);
    card.querySelector('.ask-user-option').click();
    return {
      none, kind: card.dataset.askUserKind, approvals: window.approvals.length,
      sentAsText: window.sent, answer: card.querySelector('.ask-user-answer-value')?.textContent,
    };
  }, { resolved: payload({ resolved: 'approved' }), anonymous: payload({ approval_id: '' }) });
  assert.equal(result.none, null);
  assert.equal(result.kind, 'question');
  assert.equal(result.approvals, 0, 'no tool-approval event without a server approval id');
  assert.equal(result.sentAsText, 1, 'it only behaves as a chat answer');
});

test('a newer approval card replaces an undecided one, and a decided card is kept', async () => {
  const result = await page_(async p => {
    window.__card.renderAskUserCard({ ...p, approval_id: 'first' });
    window.__card.renderAskUserCard({ ...p, approval_id: 'second' });
    const live = [...document.querySelectorAll('.ask-user-card')].length;
    document.querySelector('.ask-user-option').click();
    window.__card.renderAskUserCard({ ...p, approval_id: 'third' });
    return { live, cards: document.querySelectorAll('.ask-user-card').length,
             answered: document.querySelectorAll('.ask-user-answered').length, decided: window.approvals.map(a => a.approval_id) };
  }, payload());
  assert.deepEqual(result, { live: 1, cards: 2, answered: 1, decided: ['second'] });
});

test('a refused submission leaves the card open so the user can try again', async () => {
  const result = await page_(async p => {
    let calls = 0;
    const card = window.__card.renderAskUserCard(p, { onSubmit: detail => { calls += 1; return calls > 1; } });
    card.querySelector('.ask-user-option').click();
    const afterFirst = card.classList.contains('ask-user-answered');
    card.querySelector('.ask-user-option').click();
    return { afterFirst, afterSecond: card.classList.contains('ask-user-answered'), calls, events: window.approvals.length };
  }, payload());
  assert.deepEqual(result, { afterFirst: false, afterSecond: true, calls: 2, events: 0 });
});

test('approval and uncertainty never inherit a green status from the transport', async () => {
  const rows = await page_(card => [
    { ask_user: card, exit_code: 0 },
    { ask_user: { ...card, resolved: 'deny' }, exit_code: null },
    { ask_user: { ...card, resolved: 'approve_task' }, exit_code: 0 },
    { deferred: true, execution_attempted: false },
    { execution_attempted: false, exit_code: 0 },
    { operation_succeeded: false, exit_code: 0 },
    { operation_settlement: 'unverified', operation_succeeded: true },
    { effect_uncertain: true, exit_code: 0 },
    { approved: true, execution_attempted: true, operation_succeeded: true },
    { exit_code: 0 },
    { exit_code: 1 },
  ].map(window.__card.toolPresentation), payload());
  assert.deepEqual(rows.map(row => row.label), [
    'approval requested', 'approval requested', 'approval requested', 'deferred',
    'failed', 'failed', 'unverified', 'unverified', 'done', 'done', 'failed',
  ]);
  assert.deepEqual(rows.map(row => row.icon), ['?', '?', '?', '…', '✗', '✗', '✗', '✗', '✓', '✓', '✗']);
});

test('history keeps sealed details and only a live proposal offers choices', async () => {
  const result = await page_(p => {
    const cards = [{ resolved: 'approve_task', available: true }, { resolved: 'deny' },
      { available: false }, {}, { available: true }].map((state, index) =>
      window.__card.renderAskUserCard({ ...p, approval_id: String(index), ...state }, { history: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: '1' }));
    return {
      answers: cards.map(card => card.querySelector('.ask-user-answer-value')?.textContent || null),
      controls: cards.map(card => card.querySelectorAll('button, input').length),
      fingerprints: cards.every(card => card.innerText.includes(p.action.digest)),
      sent: window.approvals.length,
    };
  }, payload());
  assert.deepEqual(result.answers, [fixture.options[0].label, 'Deny', 'No longer available', 'No longer available', null]);
  assert.deepEqual(result.controls, [0, 0, 0, 0, fixture.options.length]);
  assert.equal(result.fingerprints, true);
  assert.equal(result.sent, 0);
});

test('policy requires a session and a fresh scoped grant on every opening', async () => {
  const policy = await readFile(new URL('../static/js/executionPolicy.js', import.meta.url), 'utf8');
  const html = await readFile(new URL('../static/index.html', import.meta.url), 'utf8');
  const css = await readFile(new URL('../static/css/01-agent-chat.css', import.meta.url), 'utf8');
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  try {
    const bar = html.slice(html.indexOf('<div id="execution-policy"'), html.indexOf('<!-- Model picker (inside chatbox'));
    await page.setContent(`<style>${css}</style><div class="chat-context-popup">${bar}</div>`);
    await page.evaluate(async code => {
      window.chat = '';
      window.calls = [];
      window.errors = [];
      window.getCurrentSessionId = () => window.chat;
      window.getWorkspace = () => 'workspace';
      window.uiModule = { showToast: msg => window.errors.push(msg) };
      window.loadAuthStatus = async () => ({ auth_enabled: true, authenticated: true, is_admin: true });
      window.fetch = async (url, opts) => {
        window.calls.push([url, opts.method]);
        if (opts.body) window.sent = JSON.parse(opts.body);
        if (url.includes('/slow/')) {
          await new Promise(resolve => { window.release = resolve; });
          return new Response(JSON.stringify({ mode: 'plan' }));
        }
        return new Response(JSON.stringify({ mode: 'ask', grant: null }), { status: opts.method === 'GET' ? 200 : 409 });
      };
      await import('data:text/javascript;charset=utf-8,' + encodeURIComponent(code.replace(/^import .*$/gm, '')));
    }, policy);
    const select = page.locator('#execution-policy-select');
    const change = id => page.evaluate(sid => {
      window.chat = sid;
      window.dispatchEvent(new Event('odysseus:session-changed'));
    }, id);
    const close = () => page.evaluate(() => window.dispatchEvent(new Event('odysseus:chat-settings-closed')));
    const ready = mode => page.waitForFunction(value => {
      const box = document.getElementById('execution-policy-select');
      return !box.disabled && box.value === value;
    }, mode);
    assert.ok(await select.isDisabled());
    await change('one');
    await ready('ask');
    await select.selectOption('yolo');
    const dimensions = await page.locator('.chat-context-popup').evaluate(bar => ({
      fits: bar.scrollWidth <= bar.clientWidth && bar.getBoundingClientRect().right <= innerWidth,
      checked: [...bar.querySelectorAll('[name="ep-perm"]:checked')].map(e => e.value),
      lines: new Set([...bar.querySelectorAll('[name="ep-perm"]')].map(el => el.offsetTop)).size,
    }));
    assert.deepEqual(dimensions, { fits: true, checked: ['workspace', 'personal'], lines: 4 });
    await page.fill('#execution-policy-objective', 'private task');
    await page.selectOption('#execution-policy-lifetime', '240');
    await page.check('[name="ep-perm"][value="external"]');
    await change('two');
    await page.waitForSelector('#execution-policy-form', { state: 'hidden' });
    await ready('ask');
    await select.selectOption('yolo');
    assert.equal(await page.inputValue('#execution-policy-objective'), '');
    assert.equal(await page.inputValue('#execution-policy-lifetime'), '60');
    assert.ok(!await page.isChecked('[name="ep-perm"][value="external"]'));
    await close();
    assert.ok(await page.isHidden('#execution-policy-form'));
    assert.equal(await select.inputValue(), 'ask');
    await select.selectOption('auto');
    await page.click('#execution-policy-confirm');
    await page.waitForFunction(() => window.errors.length === 1);
    assert.deepEqual(await page.evaluate(() => window.calls), [
      ['/api/sessions/one/execution-policy', 'GET'],
      ['/api/sessions/two/execution-policy', 'GET'],
      ['/api/sessions/two/execution-policy', 'PUT'],
      ['/api/sessions/two/execution-policy', 'GET'],
    ]);
    await ready('ask');
    assert.deepEqual((await page.evaluate(() => window.sent)).permissions, ['workspace']);
    await change('slow');
    await change('three');
    await page.evaluate(() => window.release());
    await ready('ask');
    await select.selectOption('yolo');
    await page.evaluate(() => { window.getWorkspace = () => 'different'; });
    await page.click('#execution-policy-confirm');
    assert.equal(await page.evaluate(() => window.calls.filter(c => c[1] === 'PUT').length), 1);
    await change('');
    assert.ok(await select.isDisabled());
  } finally { await page.close(); }
});

test('a WhatsApp send shows the recipient, the whole text and the file, as text', async () => {
  const text = `<img src=x onerror=alert(1)>\n${'long '.repeat(400)}end`;
  const show = send => page_(p => {
    const action = window.__card.renderAskUserCard(p).querySelector('.ask-user-option-desc > div');
    return { rows: [...action.children].map(row => row.textContent), markup: !!action.querySelector('img') };
  }, payload({ question: 'Send this WhatsApp message?', action: { ...fixture.action, send } }));
  const file = { name: 'notes.txt', type: 'text/plain', size: 12, sha256: 'ab' };

  const known = await show({ recipient: 'Test contact', number: '+15550100', group: false, text, file });
  assert.deepEqual(known.rows, [
    'To Test contact', 'Number +15550100', 'File notes.txt, text/plain, 12 bytes', 'Caption ', text,
  ]);
  assert.equal(known.markup, false);

  const hidden = await show({ recipient: 'Mum, +15550100', number: null, group: false, name_by_contact: true, text: 'Hi' });
  assert.deepEqual(hidden.rows, [
    'To Mum, +15550100', 'Number Unknown. WhatsApp hides it.',
    'Check who this is. The contact chose this name. It is not in your contacts.', 'Message ', 'Hi',
  ]);
});

test('email approval shows the scoped targets, expands in order and keeps the sealed arguments', async () => {
  const messages = [
    { uid: '1', sender: '<img src=x>', subject: '<b>Invoice</b>' }, { uid: '2' },
    { uid: '3', sender: 'Books', subject: 'List' }, { uid: '4', sender: 'News', subject: 'Roundup' },
  ];
  const action = { tool: 'bulk_email', content: '{"action":"junk","uids":["1","2","3","4"]}', digest: 'abc',
    email: { action: 'junk', account: 'Work', folder: 'INBOX', messages } };
  const result = await page_(p => {
    const card = window.__card.renderAskUserCard(p, { history: true });
    const before = card.innerText;
    card.querySelectorAll('summary').forEach(node => node.click());
    return { before, after: card.innerText, markup: !!card.querySelector('img,b'), approvals: window.approvals };
  }, payload({ action, available: true }));
  assert.match(result.before, /Move to Junk 4 emails.*Work.*INBOX.*<img src=x>.*<b>Invoice<\/b>.*UID 2 Email could not be identified.*Books/s);
  assert.doesNotMatch(result.before, /Roundup/);
  assert.match(result.after, /Roundup.*Approval fingerprint: abc/s);
  assert.ok(result.after.includes(action.content));
  assert.equal(result.markup, false);
  assert.deepEqual(result.approvals, []);
});

test('email approvals spell out the entire unread scope and outgoing recipients', async () => {
  const render = email => page_(p => window.__card.renderAskUserCard(p).innerText, payload({ action: { email } }));
  const unread = await render({ action: 'mark_read', account: 'Work', folder: 'Updates', all_unread: true });
  assert.match(unread, /Work.*Updates.*Every unread email in this folder and account/s);
  const send = await render({ action: 'send', to: ['one', 'two'], cc: ['three'], bcc: ['four'], subject: 'News' });
  assert.match(send, /To one, two.*Cc three.*Bcc four.*Subject News/s);
  assert.match(send, /Account Sending account selected at send time/);
  const named = await render({ action: 'send', account: 'Work', to: ['one'], subject: 'News' });
  assert.match(named, /Account Work/);
  assert.doesNotMatch(named, /selected at send time/);
  assert.match(await render({ action: 'delete', folder: 'INBOX', messages: [{ uid: '7' }] }), /Account Not identified/);
});

test('skill test approvals show the same message and exact input', async () => {
  const result = await page_(approval => {
    const log = document.getElementById('chat-history');
    window.__card._renderTestLog(log, null, { status: 'awaiting_approval', approval });
    log.querySelector('summary').click();
    return log.innerText;
  }, payload({ action: { tool: 'archive_email', content: '{"uid":"7"}', email: {
    action: 'archive', account: 'Work', folder: 'INBOX',
    messages: [{ uid: '7', sender: 'Books', subject: 'List' }],
  } } }));
  assert.match(result, /Work.*INBOX.*Books.*Subject List.*"uid":"7".*Deny.*Allow once/s);
});
