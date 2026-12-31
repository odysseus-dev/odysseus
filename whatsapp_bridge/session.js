import { messageUpdate, normalizeChat, normalizeContact, normalizeMessage } from './normalize.js';

const HISTORY_BATCH = 200;
const silent = { level: 'silent', child: () => silent };
for (const level of ['trace', 'debug', 'info', 'warn', 'error', 'fatal']) silent[level] = () => {};

class BridgeError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

function batches(rows) {
  const result = [];
  for (let at = 0; at < rows.length; at += HISTORY_BATCH) result.push(rows.slice(at, at + HISTORY_BATCH));
  return result;
}

export function createSession({ baileys, emit }) {
  const { BufferJSON, DisconnectReason, initAuthCreds, proto } = baileys;
  const makeSocket = baileys.makeWASocket ?? baileys.default;
  const stored = new Map();
  const acknowledgements = new Map();
  let sequence = 0;
  let socket = null;
  let creds = null;
  let connected = false;

  const encode = (value) => JSON.stringify(value, BufferJSON.replacer);
  const decode = (value) => JSON.parse(value, BufferJSON.reviver);

  // Baileys may only go on once Odysseus has saved the keys: losing one breaks
  // the encrypted session with that contact.
  function persist(change) {
    sequence += 1;
    const seq = sequence;
    return new Promise((resolve, reject) => {
      acknowledgements.set(seq, { resolve, reject });
      emit({ event: 'auth', seq, ...change });
    });
  }

  const keys = {
    async get(type, ids) {
      const found = {};
      for (const id of ids) {
        const raw = stored.get(type)?.get(id);
        if (raw === undefined) continue;
        const value = decode(raw);
        found[id] = type === 'app-state-sync-key'
          ? proto.Message.AppStateSyncKeyData.fromObject(value)
          : value;
      }
      return found;
    },
    async set(data) {
      const changes = [];
      for (const [type, entries] of Object.entries(data)) {
        if (!stored.has(type)) stored.set(type, new Map());
        for (const [id, value] of Object.entries(entries ?? {})) {
          const raw = value === null || value === undefined ? null : encode(value);
          if (raw === null) stored.get(type).delete(id);
          else stored.get(type).set(id, raw);
          changes.push([type, id, raw]);
        }
      }
      if (changes.length) await persist({ keys: changes });
    },
    async listIds(type) {
      return [...(stored.get(type)?.keys() ?? [])];
    },
  };

  function onConnection({ connection, lastDisconnect, qr }) {
    if (qr) emit({ event: 'qr', qr });
    if (connection === 'connecting') emit({ event: 'state', state: 'connecting' });
    if (connection === 'open') {
      connected = true;
      const user = socket.user ?? {};
      emit({ event: 'state', state: 'connected', me: { id: user.id ?? null, lid: user.lid ?? null, name: user.name ?? null } });
      void loadGroups();
    }
    if (connection === 'close') {
      connected = false;
      const code = lastDisconnect?.error?.output?.statusCode;
      emit({ event: 'state', state: closedState(code), code: code ?? null });
    }
  }

  function closedState(code) {
    if ([DisconnectReason.loggedOut, DisconnectReason.forbidden, DisconnectReason.multideviceMismatch].includes(code)) {
      return creds.me ? 'logged_out' : 'disconnected';
    }
    if (code === DisconnectReason.restartRequired) return 'connecting';
    if (code === DisconnectReason.connectionReplaced) return 'replaced';
    return creds.me ? 'reconnecting' : 'qr_expired';
  }

  async function loadGroups() {
    try {
      const groups = Object.values(await socket.groupFetchAllParticipating());
      emit({ event: 'chats', chats: groups.map(({ id, subject }) => ({ id, name: subject ?? null })) });
    } catch {
      // Names also arrive with later group events.
    }
  }

  function emitMessages(messages, history) {
    const rows = messages.map((message) => normalizeMessage(message, baileys, encode)).filter(Boolean);
    for (const batch of batches(rows)) emit({ event: 'messages', messages: batch, history });
  }

  function emitContacts(contacts) {
    const rows = contacts.map(normalizeContact).filter(Boolean);
    for (const batch of batches(rows)) emit({ event: 'contacts', contacts: batch });
  }

  function emitChats(chats) {
    const rows = chats.map(normalizeChat).filter(Boolean);
    for (const batch of batches(rows)) emit({ event: 'chats', chats: batch });
  }

  function listen() {
    const on = (name, listener) => socket.ev.on(name, listener);
    on('connection.update', onConnection);
    on('creds.update', () => { persist({ creds: encode(creds) }).catch(() => {}); });
    on('messages.upsert', ({ messages }) => emitMessages(messages, false));
    on('messages.update', (updates) => {
      for (const update of updates) {
        const change = messageUpdate(update, baileys);
        if (change) emit({ event: 'message_changed', ...change });
      }
    });
    on('messages.delete', (deleted) => {
      for (const key of deleted.keys ?? []) {
        const change = messageUpdate({ key, update: { message: null } }, baileys);
        if (change) emit({ event: 'message_changed', ...change });
      }
    });
    on('messaging-history.set', ({ chats, contacts, messages, lidPnMappings }) => {
      if (lidPnMappings?.length) emit({ event: 'aliases', aliases: lidPnMappings.map(({ lid, pn }) => ({ lid, pn })) });
      emitContacts(contacts ?? []);
      emitChats(chats ?? []);
      emitMessages(messages ?? [], true);
    });
    on('lid-mapping.update', ({ lid, pn }) => emit({ event: 'aliases', aliases: [{ lid, pn }] }));
    on('chats.upsert', emitChats);
    on('chats.update', emitChats);
    on('contacts.upsert', emitContacts);
    on('contacts.update', emitContacts);
    on('groups.upsert', (groups) => emitChats(groups.map(({ id, subject }) => ({ id, name: subject }))));
    on('groups.update', (groups) => emitChats(groups.map(({ id, subject }) => ({ id, name: subject }))));
  }

  function requireConnection() {
    if (!socket || !connected) throw new BridgeError('not_connected');
  }

  function sentResult(sent) {
    if (!sent?.key?.id) throw new BridgeError('send_failed');
    return { message: normalizeMessage(sent, baileys, encode) ?? { id: sent.key.id } };
  }

  const commands = {
    start({ creds: savedCreds, keys: savedKeys }) {
      if (socket) throw new BridgeError('already_started');
      creds = savedCreds ? decode(savedCreds) : initAuthCreds();
      for (const [type, id, raw] of savedKeys ?? []) {
        if (!stored.has(type)) stored.set(type, new Map());
        stored.get(type).set(id, raw);
      }
      socket = makeSocket({
        auth: { creds, keys },
        autoConnect: false,
        logger: silent,
        markOnlineOnConnect: false,
        syncFullHistory: false,
        generateHighQualityLinkPreview: false,
        getMessage: async () => undefined,
      });
      listen();
      socket.connect().catch(() => {});
      return {};
    },
    async send_text({ to, text }) {
      requireConnection();
      // Without `linkPreview: null` the library may fetch links in the text.
      return sentResult(await socket.sendMessage(to, { text, linkPreview: null }));
    },
    async send_media({ to, kind, mimetype, filename, caption, data }) {
      requireConnection();
      const file = Buffer.from(data, 'base64');
      const text = caption || undefined;
      const content = {
        image: { image: file, mimetype, caption: text },
        video: { video: file, mimetype, caption: text },
        audio: { audio: file, mimetype },
      }[kind] ?? { document: file, mimetype, fileName: filename, caption: text };
      return sentResult(await socket.sendMessage(to, content));
    },
    async download({ raw, limit }) {
      requireConnection();
      const stream = await baileys.downloadMediaMessage(decode(raw), 'stream', {}, {
        logger: silent,
        reuploadRequest: socket.updateMediaMessage,
      });
      const chunks = [];
      let size = 0;
      for await (const chunk of stream) {
        size += chunk.length;
        if (size > limit) {
          stream.destroy();
          throw new BridgeError('too_large');
        }
        chunks.push(chunk);
      }
      return { data: Buffer.concat(chunks).toString('base64') };
    },
    async logout() {
      if (socket && creds?.me) await socket.logout();
      return {};
    },
  };

  async function handle({ id, command, ack, ok, ...input }) {
    if (ack !== undefined) {
      const waiting = acknowledgements.get(ack);
      acknowledgements.delete(ack);
      if (ok) waiting?.resolve();
      else waiting?.reject(new BridgeError('not_saved'));
      return;
    }
    if (!Object.hasOwn(commands, command)) {
      emit({ reply: id, ok: false, error: 'unknown_command' });
      return;
    }
    try {
      emit({ reply: id, ok: true, result: await commands[command](input) });
    } catch (error) {
      // Library messages can quote addresses and keys, so only a code leaves.
      emit({ reply: id, ok: false, error: error instanceof BridgeError ? error.code : `${command}_failed` });
    }
  }

  function stop() {
    try {
      socket?.end(undefined);
    } catch {
      // The process exits next.
    }
  }

  return { handle, stop };
}
