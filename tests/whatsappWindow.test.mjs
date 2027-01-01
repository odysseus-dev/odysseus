import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createWhatsAppSession } from '../frontend/src/features/whatsapp/application/session.js';
import { describeStatus } from '../frontend/src/features/whatsapp/domain/status.js';

const CHAT = { id: 'c1', name: 'Test contact' };
const OTHER = { id: 'c2', name: 'Other contact' };

function setup(overrides = {}) {
  const calls = [];
  const record = (name, value) => async (...args) => { calls.push([name, ...args]); return value; };
  const api = {
    status: record('status', { state: 'connected', linked: true }),
    connect: record('connect'), disconnect: record('disconnect'),
    chats: record('chats', { chats: [CHAT, OTHER] }),
    search: record('search', { messages: [] }),
    messages: async (id) => ({ chat: { id }, messages: [{ id: `${id}-m`, text: id }] }),
    drafts: record('drafts', { drafts: [] }),
    markRead: record('markRead'), sendText: record('sendText'), sendFile: record('sendFile'),
    saveDraft: record('saveDraft'), deleteDraft: record('deleteDraft'),
    ...overrides,
  };
  let next = null;
  const session = createWhatsAppSession({
    api, schedule: (callback) => { next = callback; return 1; }, cancel: () => { next = null; }, onChange: () => {},
  });
  return { session, calls, poll: () => next(), scheduled: () => next !== null };
}

test('each connection state has its own view', () => {
  const view = (status) => { const { view, title, canSend } = describeStatus(status); return { view, title, canSend }; };
  assert.deepEqual(view(null), { view: 'connect', title: 'Not connected', canSend: false });
  assert.equal(view({ state: 'connecting' }).view, 'wait');
  assert.equal(view({ state: 'qr' }).view, 'qr');
  assert.deepEqual(view({ state: 'connected', linked: true }), { view: 'chats', title: 'Connected', canSend: true });
  assert.deepEqual(view({ state: 'reconnecting', linked: true }),
    { view: 'chats', title: 'Connection lost. Trying again.', canSend: false });
  assert.deepEqual(view({ state: 'logged_out' }), { view: 'connect', title: 'Logged out from the phone', canSend: false });
  assert.equal(view({ state: 'disconnected', problem: 'Node.js is missing' }).view, 'problem');
});

test('polling stops when the window closes', async () => {
  const { session, scheduled } = setup();
  await session.start();
  assert.ok(scheduled());
  session.stop();
  assert.ok(!scheduled());
});

test('reopening the window during a request leaves one loop', async () => {
  let release;
  let pending = 0;
  const slow = new Promise((resolve) => { release = resolve; });
  const api = { status: async () => { await slow; return { state: 'disconnected' }; } };
  const session = createWhatsAppSession({
    api, schedule: () => { pending += 1; return pending; }, cancel: () => {}, onChange: () => {},
  });
  const first = session.start();
  session.stop();
  const second = session.start();
  release();
  await Promise.all([first, second]);
  assert.equal(pending, 1);
});

test('a slow answer for one chat never replaces the chat opened after it', async () => {
  let release;
  const slow = new Promise((resolve) => { release = resolve; });
  const { session } = setup({
    messages: async (id) => {
      if (id === 'c1') await slow;
      return { chat: { id }, messages: [{ id: `${id}-m`, text: id }] };
    },
  });
  await session.start();
  const first = session.openChat('c1');
  await session.openChat('c2');
  release();
  await first;
  assert.equal(session.state.chat.id, 'c2');
  assert.equal(session.state.messages[0].text, 'c2');
});

test('a refused send is reported, keeps the draft and is not repeated', async () => {
  let attempts = 0;
  const { session, calls } = setup({ sendText: async () => { attempts += 1; throw new Error('WhatsApp is not connected.'); } });
  await session.start();
  await session.openChat('c1');
  assert.equal(await session.send({ text: 'Hello', draftId: 'd1' }), null);
  assert.equal(session.state.error, 'WhatsApp is not connected.');
  assert.equal(attempts, 1);
  assert.ok(!calls.some(([name]) => name === 'deleteDraft'));
});

test('a sent draft is removed', async () => {
  const { session, calls } = setup();
  await session.start();
  await session.openChat('c1');
  assert.equal(await session.send({ text: 'Hello', draftId: 'd1' }), true);
  assert.deepEqual(calls.filter(([name]) => name === 'sendText' || name === 'deleteDraft'),
    [['sendText', 'c1', 'Hello'], ['deleteDraft', 'd1']]);
});

test('a failed poll shows its error until the next good one', async () => {
  let down = true;
  const { session, poll } = setup({
    status: async () => { if (down) throw new Error('No answer'); return { state: 'connected', linked: true }; },
  });
  await session.start();
  assert.equal(session.state.error, 'No answer');
  down = false;
  await poll();
  assert.equal(session.state.error, '');
});
