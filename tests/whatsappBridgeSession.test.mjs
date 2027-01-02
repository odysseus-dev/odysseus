// The bridge session against a stand-in for Baileys. Nothing contacts WhatsApp.
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { Readable } from 'node:stream';
import test from 'node:test';

import { createSession } from '../whatsapp_bridge/session.js';

const PHONE = '15550100002@s.whatsapp.net';
const DisconnectReason = {
  loggedOut: 401, forbidden: 403, multideviceMismatch: 411, connectionReplaced: 440, restartRequired: 515,
};

function start(options = {}) {
  const emitted = [];
  const sent = [];
  let config;
  const socket = {
    ev: new EventEmitter(),
    connect: async () => {},
    end() {},
    logout: async () => {},
    groupFetchAllParticipating: async () => ({}),
    async sendMessage(to, content) {
      sent.push({ to, content });
      return { key: { id: 'SENT', remoteJid: to, fromMe: true }, message: { conversation: content.text ?? '' } };
    },
  };
  const baileys = {
    BufferJSON: { replacer: null, reviver: null },
    DisconnectReason,
    initAuthCreds: () => ({ fresh: true }),
    proto: { Message: { AppStateSyncKeyData: { fromObject: (value) => ({ rebuilt: value }) } } },
    makeWASocket: (value) => { config = value; return socket; },
    normalizeMessageContent: (content) => content,
    getContentType: (content) => Object.keys(content)[0],
    downloadMediaMessage: async () => Readable.from([Buffer.alloc(6), Buffer.alloc(6)]),
  };
  const session = createSession({ baileys, emit: (message) => emitted.push(message) });
  const ready = session.handle({ id: 1, command: 'start', keys: [], ...options });
  const of = (event) => emitted.filter((message) => message.event === event);
  return { session, socket, emitted, sent, of, ready, get config() { return config; } };
}

const open = (bridge) => bridge.socket.ev.emit('connection.update', { connection: 'open' });
const reply = (bridge, id) => bridge.emitted.find((message) => message.reply === id);

test('keys count as saved only after Odysseus confirms', async () => {
  const bridge = start();
  let saved = false;
  const pending = bridge.config.auth.keys.set({ session: { one: { a: 1 }, two: null } }).then(() => { saved = true; });
  await new Promise(setImmediate);
  assert.equal(saved, false);
  const [change] = bridge.of('auth');
  assert.deepEqual(change.keys, [['session', 'one', '{"a":1}'], ['session', 'two', null]]);

  await bridge.session.handle({ ack: change.seq, ok: true });
  await pending;
  assert.deepEqual(await bridge.config.auth.keys.get('session', ['one', 'two']), { one: { a: 1 } });
});

test('a failed save reaches the library as an error', async () => {
  const bridge = start();
  const pending = bridge.config.auth.keys.set({ session: { one: 1 } });
  await bridge.session.handle({ ack: bridge.of('auth')[0].seq, ok: false });
  await assert.rejects(pending);
});

test('a saved login is restored, with sync keys rebuilt', async () => {
  const bridge = start({ creds: '{"me":{"id":"1"}}', keys: [['app-state-sync-key', 'k', '{"x":1}']] });
  assert.deepEqual(bridge.config.auth.creds, { me: { id: '1' } });
  assert.deepEqual(await bridge.config.auth.keys.get('app-state-sync-key', ['k']), { k: { rebuilt: { x: 1 } } });
});

test('each way of closing has its own state', () => {
  const closed = (creds, statusCode) => {
    const bridge = start({ creds });
    bridge.socket.ev.emit('connection.update', {
      connection: 'close', lastDisconnect: { error: { output: { statusCode } } },
    });
    return bridge.of('state').at(-1).state;
  };
  const linked = '{"me":{"id":"1"}}';
  assert.equal(closed(linked, 401), 'logged_out');
  assert.equal(closed(linked, 440), 'replaced');
  assert.equal(closed(linked, 428), 'reconnecting');
  assert.equal(closed(null, 515), 'connecting');
  assert.equal(closed(null, 408), 'qr_expired');
});

test('nothing is sent before the connection is open, and links are not fetched', async () => {
  const bridge = start();
  await bridge.session.handle({ id: 2, command: 'send_text', to: PHONE, text: 'hi' });
  assert.deepEqual(reply(bridge, 2), { reply: 2, ok: false, error: 'not_connected' });

  open(bridge);
  await bridge.session.handle({ id: 3, command: 'send_text', to: PHONE, text: 'https://example.com' });
  assert.deepEqual(bridge.sent, [{ to: PHONE, content: { text: 'https://example.com', linkPreview: null } }]);
  assert.equal(reply(bridge, 3).result.message.id, 'SENT');
});

test('an oversized download stops', async () => {
  const bridge = start();
  open(bridge);
  await bridge.session.handle({ id: 4, command: 'download', raw: '{}', limit: 10 });
  assert.equal(reply(bridge, 4).error, 'too_large');
  await bridge.session.handle({ id: 5, command: 'download', raw: '{}', limit: 12 });
  assert.equal(Buffer.from(reply(bridge, 5).result.data, 'base64').length, 12);
});

test('library errors leave only as a code', async () => {
  const bridge = start();
  open(bridge);
  bridge.socket.sendMessage = async () => { throw new Error(`secret for ${PHONE}`); };
  await bridge.session.handle({ id: 6, command: 'send_text', to: PHONE, text: 'hi' });
  assert.deepEqual(reply(bridge, 6), { reply: 6, ok: false, error: 'send_text_failed' });
  await bridge.session.handle({ id: 7, command: 'constructor' });
  assert.equal(reply(bridge, 7).error, 'unknown_command');
});

test('view once content, status updates and empty messages stay out', () => {
  const bridge = start();
  bridge.socket.ev.emit('messages.upsert', { messages: [
    { key: { id: '1', remoteJid: PHONE }, message: { viewOnceMessage: { message: { conversation: 'hidden' } } } },
    { key: { id: '2', remoteJid: 'status@broadcast' }, message: { conversation: 'status' } },
    { key: { id: '3', remoteJid: PHONE }, message: { reactionMessage: {} } },
    { key: { id: '4', remoteJid: PHONE }, message: { conversation: 'hello' }, messageTimestamp: 5 },
  ] });
  const [first, second, ...rest] = bridge.of('messages')[0].messages;
  assert.equal(first.view_once, true);
  assert.equal(first.text, '');
  assert.equal(second.text, 'hello');
  assert.deepEqual(rest, []);
});

test('edits and deletions carry who made them', () => {
  const bridge = start();
  const key = { id: '1', remoteJid: '1@g.us', participant: PHONE, fromMe: false };
  bridge.socket.ev.emit('messages.update', [
    { key, update: { message: { editedMessage: { message: { conversation: 'new' } } } } },
    { key, update: { message: null } },
    { key, update: { status: 3 } },
  ]);
  const base = { event: 'message_changed', chat: '1@g.us', id: '1', sender: PHONE, from_me: false };
  assert.deepEqual(bridge.of('message_changed'), [{ ...base, text: 'new' }, { ...base, deleted: true }]);
});
