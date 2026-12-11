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
const code = renderer.slice(start, end).replaceAll('export function', 'function');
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
      (0, eval)(markAnswered + '\n' + code + '\n;window.__card = { renderAskUserCard, removeAskUserCards };');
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
