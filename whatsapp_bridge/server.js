import http from 'node:http';
import {
  createReadStream,
  existsSync,
  mkdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { basename, extname, join, resolve } from 'node:path';
import { randomBytes, timingSafeEqual } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import QRCode from 'qrcode';
import makeWASocket, {
  Browsers,
  DisconnectReason,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  getContentType,
  isJidGroup,
  jidNormalizedUser,
  useMultiFileAuthState,
} from '@whiskeysockets/baileys';

const HOST = process.env.WHATSAPP_HOST || '127.0.0.1';
const PORT = Number(process.env.WHATSAPP_PORT || 8790);
const DATA_DIR = resolve(process.env.WHATSAPP_DATA_DIR || join(process.cwd(), 'data'));
const ROOT_DIR = join(DATA_DIR, 'whatsapp');
const AUTH_DIR = process.env.WHATSAPP_AUTH_DIR || join(ROOT_DIR, 'auth');
const MEDIA_DIR = join(ROOT_DIR, 'media');
const DB_PATH = process.env.WHATSAPP_DB || join(ROOT_DIR, 'store.db');
const TOKEN_PATH = process.env.WHATSAPP_TOKEN_FILE || join(ROOT_DIR, 'bridge-token');
const AUTO_CONNECT = process.env.WHATSAPP_AUTO_CONNECT !== '0';
const MAX_BODY = 30 * 1024 * 1024;
const MAX_MEDIA = 40 * 1024 * 1024;

mkdirSync(ROOT_DIR, { recursive: true, mode: 0o700 });
mkdirSync(MEDIA_DIR, { recursive: true, mode: 0o700 });

function loadToken() {
  if (existsSync(TOKEN_PATH)) {
    const existing = readFileSync(TOKEN_PATH, 'utf8').trim();
    if (existing) return existing;
  }
  const token = randomBytes(32).toString('hex');
  writeFileSync(TOKEN_PATH, token + '\n', { mode: 0o600 });
  return token;
}

const TOKEN = loadToken();

const db = new DatabaseSync(DB_PATH);
db.exec(`
  PRAGMA journal_mode = WAL;
  PRAGMA synchronous = NORMAL;
  CREATE TABLE IF NOT EXISTS chats (
    jid TEXT PRIMARY KEY,
    name TEXT,
    is_group INTEGER NOT NULL DEFAULT 0,
    unread INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    last_message_at INTEGER,
    last_message_text TEXT,
    last_message_from_me INTEGER
  );
  CREATE TABLE IF NOT EXISTS contacts (
    jid TEXT PRIMARY KEY,
    name TEXT
  );
  CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    chat_jid TEXT NOT NULL,
    sender_jid TEXT,
    from_me INTEGER NOT NULL DEFAULT 0,
    timestamp INTEGER NOT NULL,
    type TEXT,
    text TEXT,
    media_type TEXT,
    media_mimetype TEXT,
    media_filename TEXT,
    media_size INTEGER,
    media_path TEXT,
    status TEXT,
    raw_json TEXT
  );
  CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_jid, timestamp DESC);
  CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(timestamp DESC);
  CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY,
    chat_jid TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
  );
  CREATE INDEX IF NOT EXISTS idx_drafts_chat ON drafts(chat_jid, updated_at DESC);
`);

let sock = null;
let connection = 'disconnected';
let qrDataUrl = null;
let qrRaw = null;
let lastError = null;
let connectedAt = null;
let me = null;
let reconnectTimer = null;
let manualLogout = false;

const getChatStmt = db.prepare('SELECT * FROM chats WHERE jid = ?');
const insertChatStmt = db.prepare(`
  INSERT INTO chats (jid, name, is_group, unread, archived, last_message_at, last_message_text, last_message_from_me)
  VALUES (?, ?, ?, 0, 0, ?, ?, ?)
  ON CONFLICT(jid) DO UPDATE SET
    name = COALESCE(excluded.name, chats.name),
    is_group = excluded.is_group,
    last_message_at = CASE
      WHEN excluded.last_message_at IS NOT NULL
        AND (chats.last_message_at IS NULL OR excluded.last_message_at >= chats.last_message_at)
      THEN excluded.last_message_at ELSE chats.last_message_at END,
    last_message_text = CASE
      WHEN excluded.last_message_at IS NOT NULL
        AND (chats.last_message_at IS NULL OR excluded.last_message_at >= chats.last_message_at)
      THEN excluded.last_message_text ELSE chats.last_message_text END,
    last_message_from_me = CASE
      WHEN excluded.last_message_at IS NOT NULL
        AND (chats.last_message_at IS NULL OR excluded.last_message_at >= chats.last_message_at)
      THEN excluded.last_message_from_me ELSE chats.last_message_from_me END
`);
const touchChatStmt = db.prepare(`
  UPDATE chats SET
    last_message_at = CASE WHEN ? >= COALESCE(last_message_at, 0) THEN ? ELSE last_message_at END,
    last_message_text = CASE WHEN ? >= COALESCE(last_message_at, 0) THEN ? ELSE last_message_text END,
    last_message_from_me = CASE WHEN ? >= COALESCE(last_message_at, 0) THEN ? ELSE last_message_from_me END
  WHERE jid = ?
`);
const insertMessageStmt = db.prepare(`
  INSERT INTO messages (
    id, chat_jid, sender_jid, from_me, timestamp, type, text,
    media_type, media_mimetype, media_filename, media_size, media_path, status, raw_json
  ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
  ON CONFLICT(id) DO UPDATE SET
    text = COALESCE(excluded.text, messages.text),
    type = COALESCE(excluded.type, messages.type),
    media_type = COALESCE(excluded.media_type, messages.media_type),
    media_mimetype = COALESCE(excluded.media_mimetype, messages.media_mimetype),
    media_filename = COALESCE(excluded.media_filename, messages.media_filename),
    media_size = COALESCE(excluded.media_size, messages.media_size),
    status = COALESCE(excluded.status, messages.status)
`);
const getMessageStmt = db.prepare('SELECT * FROM messages WHERE id = ?');
const upsertContactStmt = db.prepare(`
  INSERT INTO contacts (jid, name) VALUES (?, ?)
  ON CONFLICT(jid) DO UPDATE SET name = COALESCE(NULLIF(excluded.name, ''), contacts.name)
`);
const setMediaPathStmt = db.prepare('UPDATE messages SET media_path = ? WHERE id = ?');

function cleanStoredJunkTexts() {
  try {
    const rows = db.prepare('SELECT id, text FROM messages WHERE text IS NOT NULL AND length(text) >= 200').all();
    const clearMessage = db.prepare('UPDATE messages SET text = NULL WHERE id = ?');
    for (const row of rows) if (looksLikeJunkText(row.text)) clearMessage.run(row.id);
    const chats = db.prepare("SELECT jid, last_message_text FROM chats WHERE last_message_text IS NOT NULL AND length(last_message_text) >= 200").all();
    const clearChat = db.prepare("UPDATE chats SET last_message_text = '' WHERE jid = ?");
    for (const row of chats) if (looksLikeJunkText(row.last_message_text)) clearChat.run(row.jid);
  } catch {}
}
cleanStoredJunkTexts();

function json(res, status, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': Buffer.byteLength(body),
    'cache-control': 'no-store',
  });
  res.end(body);
}

function fail(res, status, message) {
  json(res, status, { ok: false, error: String(message || 'Request failed') });
}

function readBody(req) {
  return new Promise((resolveBody, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > MAX_BODY) {
        reject(new Error('Request body too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const text = Buffer.concat(chunks).toString('utf8').trim();
      if (!text) return resolveBody({});
      try {
        resolveBody(JSON.parse(text));
      } catch {
        reject(new Error('Invalid JSON body'));
      }
    });
    req.on('error', reject);
  });
}

function authorized(req) {
  const header = String(req.headers.authorization || '');
  const supplied = header.startsWith('Bearer ') ? header.slice(7).trim() : '';
  if (!supplied || supplied.length !== TOKEN.length) return false;
  try {
    return timingSafeEqual(Buffer.from(supplied), Buffer.from(TOKEN));
  } catch {
    return false;
  }
}

function unwrapMessage(message) {
  let value = message;
  for (let i = 0; i < 4 && value; i += 1) {
    if (value.ephemeralMessage?.message) {
      value = value.ephemeralMessage.message;
    } else if (value.viewOnceMessage?.message) {
      value = value.viewOnceMessage.message;
    } else if (value.viewOnceMessageV2?.message) {
      value = value.viewOnceMessageV2.message;
    } else if (value.documentWithCaptionMessage?.message) {
      value = value.documentWithCaptionMessage.message;
    } else {
      break;
    }
  }
  return value || {};
}

function messageText(message) {
  const content = unwrapMessage(message);
  return (
    content.conversation
    || content.extendedTextMessage?.text
    || content.imageMessage?.caption
    || content.videoMessage?.caption
    || content.documentMessage?.caption
    || content.buttonsResponseMessage?.selectedDisplayText
    || content.listResponseMessage?.title
    || content.templateButtonReplyMessage?.selectedDisplayText
    || ''
  );
}

function looksLikeJunkText(value) {
  const text = String(value || '');
  if (text.length < 200) return false;
  if (/\s/.test(text)) return false;
  if (/https?:\/\//i.test(text)) return false;
  return true;
}

function cleanMessageText(value) {
  return looksLikeJunkText(value) ? '' : String(value || '');
}

function mediaInfo(message) {
  const content = unwrapMessage(message);
  const type = getContentType(content);
  const media = content[type] || null;
  if (!media || !['imageMessage', 'videoMessage', 'audioMessage', 'documentMessage', 'stickerMessage'].includes(type)) {
    return { type: type || 'unknown', media: null };
  }
  return {
    type,
    media,
    mediaType: type.replace(/Message$/, ''),
    mimetype: media.mimetype || null,
    filename: media.fileName || null,
    size: Number(media.fileLength || 0) || null,
  };
}

function displayChatName(row) {
  const raw = String(row?.contact_name || row?.name || '').trim();
  const jid = String(row?.jid || '').trim();
  if (raw && !raw.includes('@')) return raw;
  if (jid.endsWith('@g.us')) return 'Group chat';
  if (jid.endsWith('@broadcast')) return 'Broadcast';
  const digits = jid.replace(/@.*$/, '').replace(/\D/g, '');
  if (jid.endsWith('@s.whatsapp.net') && digits) return `+${digits}`;
  if (jid.endsWith('@lid') && digits) return `Contact · ${digits.slice(-4)}`;
  return 'Chat';
}

function chatNameFor(jid, fallback) {
  try {
    const row = getChatStmt.get(jid);
    if (row?.name) return row.name;
  } catch {}
  return fallback || jid;
}

function saveContact(jid, name) {
  const clean = String(name || '').trim();
  if (!jid || !clean || clean === jid) return;
  upsertContactStmt.run(jid, clean);
}

function saveContactAliases(contact, name) {
  if (!contact) return;
  for (const jid of [contact.id, contact.lid, contact.jid]) saveContact(jid, name);
}

function saveChat({ jid, name, isGroup = null }) {
  if (!jid) return;
  const group = isGroup === null ? isJidGroup(jid) : Boolean(isGroup);
  insertChatStmt.run(jid, name || null, group ? 1 : 0, null, null, null);
}

function saveMessage(message) {
  if (!message?.key?.remoteJid || !message?.key?.id) return;
  const chatJid = message.key.remoteJid;
  if (chatJid === 'status@broadcast') return;
  const timestamp = Number(message.messageTimestamp || Date.now() / 1000);
  const content = unwrapMessage(message.message || {});
  const type = getContentType(content) || 'unknown';
  const text = cleanMessageText(messageText(message.message || {}));
  const media = mediaInfo(message.message || {});
  const fromMe = message.key.fromMe ? 1 : 0;
  const sender = message.key.participant || message.key.remoteJid;
  const raw = JSON.stringify({ key: message.key, message: message.message || {} });
  insertMessageStmt.run(
    message.key.id,
    chatJid,
    sender || null,
    fromMe,
    timestamp,
    type,
    text || null,
    media.mediaType || null,
    media.mimetype || null,
    media.filename || null,
    media.size || null,
    null,
    message.status || null,
    raw,
  );
  if (message.pushName) {
    saveContact(chatJid, message.pushName);
    saveContact(sender, message.pushName);
    saveContact(message.key?.senderPn, message.pushName);
    saveContact(message.key?.senderLid, message.pushName);
  }
  const preview = text || (media.media ? `[${media.mediaType || 'media'}]` : '');
  if (!getChatStmt.get(chatJid)) {
    saveChat({ jid: chatJid });
  }
  touchChatStmt.run(timestamp, timestamp, timestamp, preview, timestamp, fromMe, chatJid);
}

function dtoMessage(row) {
  return {
    id: row.id,
    chat_jid: row.chat_jid,
    sender_jid: row.sender_jid,
    from_me: Boolean(row.from_me),
    timestamp: row.timestamp,
    type: row.type,
    text: cleanMessageText(row.text),
    has_media: Boolean(row.media_type),
    media_type: row.media_type || null,
    mimetype: row.media_mimetype || null,
    filename: row.media_filename || null,
    size: row.media_size || null,
    status: row.status || null,
  };
}

function escapeLike(value) {
  return String(value || '').replace(/[\\%_]/g, (char) => `\\${char}`);
}

function stopSocket() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (sock) {
    try {
      sock.end(undefined);
    } catch {}
  }
  sock = null;
}

async function startSocket() {
  if (sock || connection === 'connecting') return;
  manualLogout = false;
  connection = 'connecting';
  lastError = null;
  qrDataUrl = null;
  qrRaw = null;
  try {
    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
    const versionInfo = await fetchLatestBaileysVersion().catch(() => ({ version: undefined }));
    sock = makeWASocket({
      auth: state,
      version: versionInfo.version,
      browser: Browsers.ubuntu('Chrome'),
      printQRInTerminal: false,
      syncFullHistory: false,
      markOnlineOnConnect: false,
      generateHighQualityLinkPreview: false,
      getMessage: async () => undefined,
    });

    sock.ev.on('creds.update', saveCreds);
    sock.ev.on('connection.update', async (update) => {
      const { connection: next, lastDisconnect, qr } = update;
      if (qr) {
        qrRaw = qr;
        qrDataUrl = await QRCode.toDataURL(qr, { margin: 1, width: 320 }).catch(() => null);
        connection = 'waiting_for_qr';
      }
      if (next === 'connecting') {
        connection = 'connecting';
      }
      if (next === 'open') {
        connection = 'connected';
        connectedAt = Date.now();
        qrRaw = null;
        qrDataUrl = null;
        lastError = null;
        me = sock?.user ? {
          id: sock.user.id || null,
          lid: sock.user.lid || null,
          name: sock.user.name || null,
        } : null;
        setTimeout(syncGroupNames, 3000);
      }
      if (next === 'close') {
        const code = lastDisconnect?.error?.output?.statusCode;
        const loggedOut = code === DisconnectReason.loggedOut;
        console.error(`[whatsapp-bridge] connection closed code=${code ?? 'none'} message=${lastDisconnect?.error?.message || 'none'}`);
        connection = 'disconnected';
        connectedAt = null;
        me = null;
        sock = null;
        if (loggedOut || manualLogout) {
          lastError = loggedOut ? 'Logged out' : null;
          if (loggedOut) {
            try { rmSync(AUTH_DIR, { recursive: true, force: true }); } catch {}
          }
        } else {
          lastError = lastDisconnect?.error?.message || 'Connection closed';
          if (!reconnectTimer && !manualLogout) {
            reconnectTimer = setTimeout(() => {
              reconnectTimer = null;
              startSocket().catch((err) => {
                lastError = err.message;
                connection = 'disconnected';
              });
            }, 3000);
          }
        }
      }
    });

    sock.ev.on('messages.upsert', ({ messages }) => {
      for (const message of messages || []) {
        try { saveMessage(message); } catch (err) { lastError = err.message; }
      }
    });
    sock.ev.on('messages.update', (updates) => {
      for (const update of updates || []) {
        if (update.key?.id && update.update?.status !== undefined) {
          db.prepare('UPDATE messages SET status = ? WHERE id = ?')
            .run(String(update.update.status), update.key.id);
        }
      }
    });
    sock.ev.on('chats.upsert', (chats) => {
      for (const chat of chats || []) {
        saveChat({ jid: chat.id, name: chat.name || chat.subject || null, isGroup: chat.id?.endsWith('@g.us') });
      }
    });
    sock.ev.on('chats.update', (chats) => {
      for (const chat of chats || []) {
        if (!chat.id) continue;
        const existing = getChatStmt.get(chat.id);
        insertChatStmt.run(
          chat.id,
          chat.name || chat.subject || existing?.name || null,
          chat.id.endsWith('@g.us') ? 1 : 0,
          existing?.last_message_at ?? null,
          existing?.last_message_text ?? null,
          existing?.last_message_from_me ?? null,
        );
      }
    });
    sock.ev.on('contacts.upsert', (contacts) => {
      for (const contact of contacts || []) {
        const jid = contact.id;
        if (!jid) continue;
        const name = contact.name || contact.notify || contact.verifiedName || null;
        saveChat({ jid, name });
        saveContactAliases(contact, name);
      }
    });
    sock.ev.on('contacts.update', (contacts) => {
      for (const contact of contacts || []) {
        const jid = contact.id;
        if (!jid) continue;
        const name = contact.name || contact.notify || contact.verifiedName;
        if (!name) continue;
        saveContactAliases(contact, name);
        if (getChatStmt.get(jid)) {
          db.prepare('UPDATE chats SET name = ? WHERE jid = ?').run(name, jid);
        }
      }
    });
    sock.ev.on('messaging-history.set', ({ chats, contacts, messages }) => {
      for (const chat of chats || []) {
        saveChat({ jid: chat.id, name: chat.name || chat.subject || null, isGroup: chat.id?.endsWith('@g.us') });
      }
      for (const contact of contacts || []) {
        if (contact.id) {
          const name = contact.name || contact.notify || contact.verifiedName || null;
          saveChat({ jid: contact.id, name });
          saveContactAliases(contact, name);
        }
      }
      for (const message of messages || []) {
        try { saveMessage(message); } catch (err) { lastError = err.message; }
      }
    });
  } catch (err) {
    connection = 'disconnected';
    lastError = err.message;
    sock = null;
  }
}

function statusPayload() {
  const chats = db.prepare('SELECT COUNT(*) AS count FROM chats').get();
  const messages = db.prepare('SELECT COUNT(*) AS count FROM messages').get();
  return {
    ok: true,
    connection,
    connected: connection === 'connected',
    waiting_for_qr: Boolean(qrDataUrl),
    qr: qrDataUrl,
    me,
    last_error: lastError,
    connected_at: connectedAt,
    chats: Number(chats?.count || 0),
    messages: Number(messages?.count || 0),
  };
}

const nameBackfillAttempted = new Set();

async function syncGroupNames() {
  if (!sock || connection !== 'connected') return;
  try {
    const groups = await sock.groupFetchAllParticipating();
    for (const [jid, meta] of Object.entries(groups || {})) {
      const subject = String(meta?.subject || '').trim();
      if (!jid || !subject) continue;
      saveChat({ jid, name: subject, isGroup: true });
      saveContact(jid, subject);
      for (const person of meta?.participants || []) {
        const name = String(person?.name || person?.notify || person?.verifiedName || '').trim();
        if (!name) continue;
        saveContact(person?.id, name);
        saveContact(person?.lid, name);
        saveContact(person?.phoneNumber, name);
      }
    }
  } catch {}
}

function backfillChatName(row) {
  if (!sock || connection !== 'connected' || !row?.jid) return;
  if (nameBackfillAttempted.has(row.jid)) return;
  nameBackfillAttempted.add(row.jid);
  if (row.jid.endsWith('@g.us')) {
    sock.groupMetadata(row.jid)
      .then((meta) => {
        if (meta?.subject) {
          saveChat({ jid: row.jid, name: meta.subject, isGroup: true });
          saveContact(row.jid, meta.subject);
        }
      })
      .catch(() => nameBackfillAttempted.delete(row.jid));
    return;
  }
  // No message-history request for 1:1 chats. Baileys history requests make
  // the phone show repeated "finishing sync" notifications, and the stored
  // messages carry no pushName to recover anyway.
}

function listChats(url) {
  const limit = Math.min(Math.max(Number(url.searchParams.get('limit') || 50), 1), 200);
  const offset = Math.max(Number(url.searchParams.get('offset') || 0), 0);
  const search = String(url.searchParams.get('search') || '').trim();
  let rows;
  if (search) {
    const like = `%${escapeLike(search)}%`;
    rows = db.prepare(`
      SELECT chats.*, contacts.name AS contact_name FROM chats
      LEFT JOIN contacts ON contacts.jid = chats.jid
      WHERE COALESCE(NULLIF(chats.name, chats.jid), contacts.name, chats.name) LIKE ? ESCAPE '\\'
         OR chats.jid LIKE ? ESCAPE '\\'
      ORDER BY COALESCE(chats.last_message_at, 0) DESC
      LIMIT ? OFFSET ?
    `).all(like, like, limit, offset);
  } else {
    rows = db.prepare(`
      SELECT chats.*, contacts.name AS contact_name FROM chats
      LEFT JOIN contacts ON contacts.jid = chats.jid
      ORDER BY COALESCE(chats.last_message_at, 0) DESC, chats.jid
      LIMIT ? OFFSET ?
    `).all(limit, offset);
  }
  let backfills = 0;
  for (const row of rows) {
    const display = row.contact_name || row.name || '';
    if (!display || display.includes('@')) {
      backfillChatName(row);
      if (++backfills >= 3) break;
    }
  }
  return {
    ok: true,
    chats: rows.map((row) => ({
      jid: row.jid,
      name: displayChatName(row),
      is_group: Boolean(row.is_group),
      unread: Number(row.unread || 0),
      archived: Boolean(row.archived),
      last_message_at: row.last_message_at || null,
      last_message: cleanMessageText(row.last_message_text),
      last_from_me: Boolean(row.last_message_from_me),
    })),
  };
}

function listMessages(url) {
  const chatJid = String(url.searchParams.get('chat_jid') || '').trim();
  if (!chatJid) throw new Error('chat_jid is required');
  const limit = Math.min(Math.max(Number(url.searchParams.get('limit') || 100), 1), 300);
  const before = Number(url.searchParams.get('before') || 0);
  const rows = before > 0
    ? db.prepare(`
        SELECT * FROM messages WHERE chat_jid = ? AND timestamp < ?
        ORDER BY timestamp DESC, id DESC LIMIT ?
      `).all(chatJid, before, limit)
    : db.prepare(`
        SELECT * FROM messages WHERE chat_jid = ?
        ORDER BY timestamp DESC, id DESC LIMIT ?
      `).all(chatJid, limit);
  rows.reverse();
  return { ok: true, chat_jid: chatJid, messages: rows.map(dtoMessage) };
}

function searchMessages(url) {
  const query = String(url.searchParams.get('q') || '').trim();
  if (!query) throw new Error('q is required');
  const limit = Math.min(Math.max(Number(url.searchParams.get('limit') || 50), 1), 200);
  const offset = Math.max(Number(url.searchParams.get('offset') || 0), 0);
  const chatJid = String(url.searchParams.get('chat_jid') || '').trim();
  const like = `%${escapeLike(query)}%`;
  const params = [like, like, like];
  let sql = `
    SELECT m.*, COALESCE(ct.name, c.name) AS chat_name FROM messages m
    LEFT JOIN chats c ON c.jid = m.chat_jid
    LEFT JOIN contacts ct ON ct.jid = m.chat_jid
    WHERE (m.text LIKE ? ESCAPE '\\' OR m.media_filename LIKE ? ESCAPE '\\' OR COALESCE(ct.name, c.name) LIKE ? ESCAPE '\\')
  `;
  if (chatJid) {
    sql += ' AND m.chat_jid = ?';
    params.push(chatJid);
  }
  sql += ' ORDER BY m.timestamp DESC, m.id DESC LIMIT ? OFFSET ?';
  params.push(limit, offset);
  const rows = db.prepare(sql).all(...params);
  return {
    ok: true,
    query,
    messages: rows.map((row) => ({ ...dtoMessage(row), chat_name: row.chat_name || row.chat_jid })),
  };
}

async function sendText(payload) {
  if (!sock || connection !== 'connected') throw new Error('WhatsApp is not connected');
  const chatJid = String(payload.chat_jid || '').trim();
  const text = String(payload.text || '');
  if (!chatJid) throw new Error('chat_jid is required');
  if (!text.trim()) throw new Error('text is required');
  const sent = await sock.sendMessage(chatJid, { text });
  return { ok: true, id: sent?.key?.id || null, timestamp: Number(sent?.messageTimestamp || Date.now() / 1000) };
}

function mediaKind(mimetype) {
  const type = String(mimetype || '').toLowerCase();
  if (type.startsWith('image/')) return 'image';
  if (type.startsWith('video/')) return 'video';
  if (type.startsWith('audio/')) return 'audio';
  return 'document';
}

async function sendMedia(payload) {
  if (!sock || connection !== 'connected') throw new Error('WhatsApp is not connected');
  const chatJid = String(payload.chat_jid || '').trim();
  if (!chatJid) throw new Error('chat_jid is required');
  const encoded = String(payload.base64 || '');
  if (!encoded) throw new Error('base64 is required');
  const buffer = Buffer.from(encoded, 'base64');
  if (!buffer.length) throw new Error('attachment is empty');
  if (buffer.length > MAX_MEDIA) throw new Error('attachment is too large');
  const mimetype = String(payload.mimetype || 'application/octet-stream');
  const filename = basename(String(payload.filename || `attachment${extname(payload.filename || '')}`));
  const caption = String(payload.caption || '');
  const kind = mediaKind(mimetype);
  const content = kind === 'image'
    ? { image: buffer, mimetype, caption: caption || undefined }
    : kind === 'video'
      ? { video: buffer, mimetype, caption: caption || undefined }
      : kind === 'audio'
        ? { audio: buffer, mimetype, ptt: Boolean(payload.ptt) }
        : { document: buffer, mimetype, fileName: filename, caption: caption || undefined };
  const sent = await sock.sendMessage(chatJid, content);
  return { ok: true, id: sent?.key?.id || null, timestamp: Number(sent?.messageTimestamp || Date.now() / 1000) };
}

async function serveMedia(res, url) {
  const id = String(url.searchParams.get('message_id') || '').trim();
  if (!id) return fail(res, 400, 'message_id is required');
  const row = getMessageStmt.get(id);
  if (!row || !row.media_type) return fail(res, 404, 'Media not found');
  if (row.media_path && existsSync(row.media_path)) {
    return streamFile(res, row.media_path, row.media_mimetype, row.media_filename);
  }
  let raw;
  try {
    raw = JSON.parse(row.raw_json || '{}');
  } catch {
    return fail(res, 404, 'Media payload unavailable');
  }
  let buffer;
  try {
    buffer = await downloadMediaMessage(raw, 'buffer', {});
  } catch (err) {
    return fail(res, 502, err.message || 'Could not download media');
  }
  if (!buffer?.length) return fail(res, 404, 'Media unavailable');
  const mimetype = row.media_mimetype || 'application/octet-stream';
  const extension = (String(row.media_filename || '').match(/\.[a-z0-9]{1,8}$/i)?.[0])
    || (mimetype.startsWith('image/') ? `.${mimetype.split('/')[1].replace('jpeg', 'jpg')}` : '.bin');
  const filename = basename(`${id}${extension}`);
  const path = join(MEDIA_DIR, filename);
  writeFileSync(path, buffer, { mode: 0o600 });
  setMediaPathStmt.run(path, id);
  return streamFile(res, path, mimetype, row.media_filename || filename);
}

function streamFile(res, path, mimetype, filename) {
  const stats = statSync(path);
  const type = mimetype || 'application/octet-stream';
  const safeName = basename(String(filename || 'attachment')).replace(/["\r\n]/g, '_');
  res.writeHead(200, {
    'content-type': type,
    'content-length': stats.size,
    'content-disposition': `attachment; filename="${safeName}"`,
    'cache-control': 'private, max-age=3600',
  });
  createReadStream(path).pipe(res);
}

function drafts(url) {
  const chatJid = String(url.searchParams.get('chat_jid') || '').trim();
  const rows = chatJid
    ? db.prepare('SELECT * FROM drafts WHERE chat_jid = ? ORDER BY updated_at DESC').all(chatJid)
    : db.prepare('SELECT * FROM drafts ORDER BY updated_at DESC LIMIT 200').all();
  return {
    ok: true,
    drafts: rows.map((row) => ({
      id: row.id,
      chat_jid: row.chat_jid,
      text: row.text,
      created_at: row.created_at,
      updated_at: row.updated_at,
    })),
  };
}

function saveDraft(payload) {
  const id = String(payload.id || randomBytes(12).toString('hex'));
  const chatJid = String(payload.chat_jid || '').trim();
  const text = String(payload.text || '');
  if (!chatJid) throw new Error('chat_jid is required');
  if (!text.trim()) throw new Error('text is required');
  const now = Date.now();
  const existing = db.prepare('SELECT created_at FROM drafts WHERE id = ?').get(id);
  db.prepare(`
    INSERT INTO drafts (id, chat_jid, text, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET text = excluded.text, chat_jid = excluded.chat_jid, updated_at = excluded.updated_at
  `).run(id, chatJid, text, existing?.created_at || now, now);
  return { ok: true, draft: { id, chat_jid: chatJid, text, created_at: existing?.created_at || now, updated_at: now } };
}

function removeDraft(id) {
  const result = db.prepare('DELETE FROM drafts WHERE id = ?').run(String(id || ''));
  return { ok: true, deleted: Number(result.changes || 0) > 0 };
}

async function connect() {
  if (connection === 'connected' || connection === 'connecting' || connection === 'waiting_for_qr') {
    return statusPayload();
  }
  manualLogout = false;
  startSocket().catch((err) => {
    lastError = err.message;
    connection = 'disconnected';
  });
  return statusPayload();
}

async function logout() {
  manualLogout = true;
  stopSocket();
  connection = 'disconnected';
  connectedAt = null;
  me = null;
  qrRaw = null;
  qrDataUrl = null;
  try { rmSync(AUTH_DIR, { recursive: true, force: true }); } catch {}
  return statusPayload();
}

function route(req, res, url) {
  if (!authorized(req)) return fail(res, 401, 'Unauthorized');
  if (req.method === 'GET' && url.pathname === '/health') {
    return json(res, 200, statusPayload());
  }
  if (req.method === 'GET' && url.pathname === '/status') {
    return json(res, 200, statusPayload());
  }
  if (req.method === 'POST' && url.pathname === '/connect') {
    return connect().then((payload) => json(res, 200, payload)).catch((err) => fail(res, 500, err.message));
  }
  if (req.method === 'POST' && url.pathname === '/logout') {
    return logout().then((payload) => json(res, 200, payload)).catch((err) => fail(res, 500, err.message));
  }
  if (req.method === 'GET' && url.pathname === '/chats') {
    try { return json(res, 200, listChats(url)); } catch (err) { return fail(res, 400, err.message); }
  }
  if (req.method === 'GET' && url.pathname === '/messages') {
    try { return json(res, 200, listMessages(url)); } catch (err) { return fail(res, 400, err.message); }
  }
  if (req.method === 'GET' && url.pathname === '/search') {
    try { return json(res, 200, searchMessages(url)); } catch (err) { return fail(res, 400, err.message); }
  }
  if (req.method === 'GET' && url.pathname === '/media') {
    return serveMedia(res, url).catch((err) => fail(res, 500, err.message));
  }
  if (req.method === 'GET' && url.pathname === '/drafts') {
    try { return json(res, 200, drafts(url)); } catch (err) { return fail(res, 400, err.message); }
  }
  if (req.method === 'POST' && url.pathname === '/drafts') {
    return readBody(req)
      .then((payload) => json(res, 200, saveDraft(payload)))
      .catch((err) => fail(res, 400, err.message));
  }
  if (req.method === 'DELETE' && url.pathname.startsWith('/drafts/')) {
    return json(res, 200, removeDraft(decodeURIComponent(url.pathname.slice('/drafts/'.length))));
  }
  if (req.method === 'POST' && url.pathname === '/send') {
    return readBody(req)
      .then((payload) => sendText(payload))
      .then((payload) => json(res, 200, payload))
      .catch((err) => fail(res, 400, err.message));
  }
  if (req.method === 'POST' && url.pathname === '/send-media') {
    return readBody(req)
      .then((payload) => sendMedia(payload))
      .then((payload) => json(res, 200, payload))
      .catch((err) => fail(res, 400, err.message));
  }
  return fail(res, 404, 'Not found');
}

const server = http.createServer((req, res) => {
  let url;
  try {
    url = new URL(req.url || '/', `http://${HOST}:${PORT}`);
  } catch {
    return fail(res, 400, 'Invalid URL');
  }
  try {
    route(req, res, url);
  } catch (err) {
    fail(res, 500, err.message);
  }
});

server.on('error', (err) => {
  console.error(`[whatsapp-bridge] ${err.message}`);
  process.exit(1);
});

server.listen(PORT, HOST, () => {
  console.log(`[whatsapp-bridge] listening on ${HOST}:${PORT}`);
  if (AUTO_CONNECT) {
    connect().catch((err) => {
      lastError = err.message;
    });
  }
});

function shutdown() {
  stopSocket();
  try { db.close(); } catch {}
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 1500).unref();
}

process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
