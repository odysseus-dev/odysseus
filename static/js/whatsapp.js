import uiModule from './ui.js?v=20261221mobileautoscroll1';
import { makeWindowDraggable } from './windowDrag.js';

const API = '/api/whatsapp';

const state = {
  status: null,
  chats: [],
  activeChat: null,
  messages: [],
  draftId: null,
  pollTimer: null,
  loadingChats: false,
  searchMode: 'chats',
};

let root = null;
let windowEl = null;
let els = {};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = String(text);
  return node;
}

function apiError(data, fallback) {
  return new Error((data && (data.detail || data.error)) || fallback);
}

async function request(path, options = {}) {
  const res = await fetch(API + path, {
    credentials: 'same-origin',
    ...options,
    headers: { ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(options.headers || {}) },
  });
  let data = null;
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) throw apiError(data, `Request failed (${res.status})`);
  return data;
}

function fmtTime(value) {
  if (!value) return '';
  const ms = Number(value) > 100000000000 ? Number(value) : Number(value) * 1000;
  if (!Number.isFinite(ms)) return '';
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return '';
  const now = new Date();
  if (date.toDateString() === now.toDateString()) {
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
  return date.toLocaleDateString([], { month: 'short', day: 'numeric' });
}

function isConnected(status) {
  return !!(status && status.connected);
}

function syncSidebarVisibility(status) {
  const section = document.getElementById('whatsapp-section');
  if (!section) return;
  section.style.display = isConnected(status) ? '' : 'none';
}

async function syncSidebarFromStatus() {
  try {
    syncSidebarVisibility(await request('/status'));
  } catch (_) {
    syncSidebarVisibility(null);
  }
}

function setStatus(text, kind = '') {
  if (!els.status) return;
  els.status.textContent = text || '';
  els.status.dataset.kind = kind;
}

function setBusy(busy) {
  if (!root) return;
  root.classList.toggle('wa-busy', !!busy);
}

function showConnect(show) {
  if (els.connectView) els.connectView.hidden = !show;
  if (els.toolbar) els.toolbar.hidden = !!show;
  if (els.chatList) els.chatList.hidden = !!show;
}

function showQr(qr) {
  if (!els.qrBox) return;
  els.qrBox.hidden = !qr;
  if (qr && els.qrImg.getAttribute('src') !== qr) els.qrImg.src = qr;
  if (!qr) els.qrImg.removeAttribute('src');
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

async function refreshStatus({ quiet = false } = {}) {
  if (!quiet) setStatus('Checking WhatsApp…');
  try {
    const status = await request('/status');
    state.status = status;
    syncSidebarVisibility(status);
    if (isConnected(status)) {
      stopPolling();
      showQr('');
      showConnect(false);
      setStatus('Connected', 'ok');
      return status;
    }
    showConnect(true);
    if (status.waiting_for_qr && status.qr) {
      showQr(status.qr);
      setStatus('Scan the QR code with WhatsApp', 'warn');
    } else if (status.starting) {
      showQr('');
      setStatus('Starting WhatsApp…');
    } else {
      showQr('');
      setStatus(status.last_error ? 'Connection failed' : 'Not connected', status.last_error ? 'err' : '');
    }
    return status;
  } catch (err) {
    syncSidebarVisibility(null);
    showConnect(true);
    setStatus(err.message || 'WhatsApp unavailable', 'err');
    return null;
  }
}

async function connect() {
  if (!els.connectBtn) return;
  els.connectBtn.disabled = true;
  setBusy(true);
  setStatus('Opening WhatsApp…');
  try {
    await request('/connect', { method: 'POST' });
    await refreshStatus();
    stopPolling();
    state.pollTimer = setInterval(async () => {
      const status = await refreshStatus({ quiet: true });
      if (isConnected(status)) {
        stopPolling();
        await loadChats('');
      }
    }, 2000);
  } catch (err) {
    setStatus(err.message || 'Could not connect', 'err');
  } finally {
    els.connectBtn.disabled = false;
    setBusy(false);
  }
}

function chatName(chat) {
  return chat.name || chat.chat_name || chat.jid || chat.chat_jid || 'Unknown';
}

function chatJid(chat) {
  return chat.jid || chat.chat_jid || '';
}

function makeChatCard(chat, { result = false } = {}) {
  const card = el('div', 'doclib-card memory-item wa-chat-card' + (result ? ' wa-result-card' : ''));
  card.dataset.jid = chatJid(chat);
  const head = el('div', 'wa-chat-card-head');

  const avatar = el('div', 'wa-avatar', chatName(chat).trim().charAt(0).toUpperCase() || '?');
  if (chat.is_group) avatar.classList.add('wa-avatar-group');

  const content = el('div', 'wa-chat-card-content');
  const titleRow = el('div', 'wa-chat-card-titlerow');
  titleRow.appendChild(el('span', 'memory-item-title wa-chat-name', chatName(chat)));
  const chevron = el('span', 'doclib-card-chevron');
  chevron.setAttribute('aria-hidden', 'true');
  chevron.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';
  titleRow.appendChild(chevron);
  content.appendChild(titleRow);

  const meta = el('div', 'memory-item-meta wa-chat-card-meta');
  const snippet = el('span', 'wa-chat-snippet', result ? (chat.text || chat.media_filename || '(attachment)') : (chat.last_message || ''));
  meta.appendChild(snippet);
  meta.appendChild(el('span', 'wa-chat-time', fmtTime(result ? chat.timestamp : chat.last_message_at)));
  content.appendChild(meta);

  head.append(avatar, content);
  if (chat.unread) head.appendChild(el('span', 'wa-unread', String(chat.unread)));
  card.appendChild(head);
  head.addEventListener('click', () => {
    if (card.classList.contains('doclib-card-expanded')) {
      collapseChat();
      return;
    }
    openChat(chat, card);
  });
  return card;
}

function dateBucket(value) {
  const ms = Number(value) > 100000000000 ? Number(value) : Number(value) * 1000;
  if (!Number.isFinite(ms) || !ms) return 'Earlier';
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return 'Earlier';
  const today = new Date();
  const start = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  const day = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  if (day === start) return 'Today';
  if (day === start - 86400000) return 'Yesterday';
  if (day > start - 6 * 86400000) return date.toLocaleDateString([], { weekday: 'long' });
  return date.toLocaleDateString([], { month: 'short', day: 'numeric' });
}

function renderChats() {
  if (!els.chatList) return;
  els.chatList.textContent = '';
  if (!state.chats.length) {
    els.chatList.appendChild(el('div', 'wa-muted', state.loadingChats ? 'Loading chats…' : 'No chats'));
    return;
  }
  let bucket = null;
  for (const chat of state.chats) {
    const next = dateBucket(chat.last_message_at);
    if (next !== bucket) {
      bucket = next;
      els.chatList.appendChild(el('div', 'date-section-header', next));
    }
    els.chatList.appendChild(makeChatCard(chat));
  }
}

async function loadChats(search = '') {
  collapseChat();
  const previousScroll = els.chatList?.scrollTop || 0;
  const hadChats = state.chats.length > 0;
  state.loadingChats = true;
  state.searchMode = 'chats';
  if (!hadChats) renderChats();
  try {
    const data = await request('/chats?limit=100' + (search ? '&search=' + encodeURIComponent(search) : ''));
    state.chats = Array.isArray(data.chats) ? data.chats : [];
  } catch (err) {
    state.chats = [];
    setStatus(err.message || 'Could not load chats', 'err');
  } finally {
    state.loadingChats = false;
    renderChats();
    if (hadChats && !search && els.chatList) {
      requestAnimationFrame(() => { els.chatList.scrollTop = previousScroll; });
    }
  }
}

async function searchMessages(query) {
  if (!query) { await loadChats(els.chatSearch?.value || ''); return; }
  collapseChat();
  state.searchMode = 'messages';
  state.loadingChats = true;
  els.chatList.textContent = '';
  els.chatList.appendChild(el('div', 'wa-muted', 'Searching messages…'));
  try {
    const data = await request('/search?q=' + encodeURIComponent(query) + '&limit=100');
    const rows = Array.isArray(data.messages) ? data.messages : [];
    els.chatList.textContent = '';
    if (!rows.length) {
      els.chatList.appendChild(el('div', 'wa-muted', 'No messages found'));
      return;
    }
    for (const msg of rows) els.chatList.appendChild(makeChatCard(msg, { result: true }));
  } catch (err) {
    els.chatList.textContent = '';
    els.chatList.appendChild(el('div', 'wa-muted', err.message || 'Search failed'));
  } finally {
    state.loadingChats = false;
  }
}

function mediaUrl(id, download = false) {
  return API + '/media/' + encodeURIComponent(id) + (download ? '?download=true' : '');
}

function renderMessage(msg) {
  const row = el('div', 'wa-msg ' + (msg.from_me ? 'wa-msg-me' : 'wa-msg-them'));
  const bubble = el('div', 'wa-bubble');
  if (msg.text) {
    const text = el('div', 'wa-text');
    text.textContent = msg.text;
    bubble.appendChild(text);
  }
  if (msg.has_media) {
    const type = String(msg.media_type || '').toLowerCase();
    const id = msg.id;
    if (type === 'image' || String(msg.mimetype || '').startsWith('image/')) {
      const link = el('a', 'wa-media-link');
      link.href = mediaUrl(id, true);
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      const img = el('img', 'wa-media');
      img.src = mediaUrl(id);
      img.loading = 'lazy';
      img.alt = msg.filename || 'Image attachment';
      link.appendChild(img);
      bubble.appendChild(link);
    } else if (type === 'audio' || String(msg.mimetype || '').startsWith('audio/')) {
      const audio = el('audio', 'wa-audio');
      audio.controls = true;
      audio.preload = 'none';
      audio.src = mediaUrl(id);
      bubble.appendChild(audio);
    } else if (type === 'video' || String(msg.mimetype || '').startsWith('video/')) {
      const video = el('video', 'wa-video');
      video.controls = true;
      video.preload = 'none';
      video.src = mediaUrl(id);
      bubble.appendChild(video);
    }
    const isPreviewable = ['image', 'audio', 'video'].some(
      (kind) => type === kind || String(msg.mimetype || '').startsWith(kind + '/'),
    );
    if (!isPreviewable) {
      const file = el('a', 'wa-file');
      file.href = mediaUrl(id, true);
      file.target = '_blank';
      file.rel = 'noopener noreferrer';
      file.textContent = msg.filename || msg.media_filename || 'Download attachment';
      bubble.appendChild(file);
    }
  }
  bubble.appendChild(el('div', 'wa-msg-meta', fmtTime(msg.timestamp)));
  row.appendChild(bubble);
  return row;
}

function renderMessages() {
  if (!els.messages) return;
  els.messages.textContent = '';
  for (const msg of state.messages) {
    if (!msg.text && !msg.has_media) continue;
    els.messages.appendChild(renderMessage(msg));
  }
  requestAnimationFrame(() => { els.messages.scrollTop = els.messages.scrollHeight; });
}

async function loadDraft() {
  state.draftId = null;
  if (!state.activeChat || !els.compose) return;
  els.compose.value = '';
  try {
    const data = await request('/drafts?chat_jid=' + encodeURIComponent(state.activeChat.jid));
    const drafts = Array.isArray(data.drafts) ? data.drafts : [];
    if (drafts.length) {
      state.draftId = drafts[0].id || null;
      els.compose.value = drafts[0].text || '';
    }
  } catch (_) {}
}

function collapseChat() {
  root?.querySelectorAll('.wa-chat-card.doclib-card-expanded').forEach((card) => {
    card.classList.remove('doclib-card-expanded');
    card.querySelector('.wa-reader')?.remove();
  });
  state.activeChat = null;
  state.messages = [];
  els.messages = null;
  els.compose = null;
  els.sendBtn = null;
  els.attachBtn = null;
  els.fileInput = null;
  els.chatTitle = null;
}

function readerButton(className, id, title, svg) {
  const btn = el('button', className);
  btn.type = 'button';
  btn.id = id;
  btn.title = title;
  btn.setAttribute('aria-label', title);
  btn.innerHTML = svg;
  return btn;
}

function buildReader(chat) {
  const reader = el('div', 'wa-reader');
  const head = el('div', 'wa-chat-head');
  const back = readerButton('wa-icon-btn wa-back', 'wa-back', 'Back',
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m15 18-6-6 6-6"/></svg>');
  const title = el('div', 'wa-chat-title', chatName(chat));
  head.append(back, title);

  const messages = el('div', 'wa-messages');
  const composer = el('div', 'wa-composer');
  const textarea = el('textarea');
  textarea.id = 'wa-compose';
  textarea.rows = 1;
  textarea.placeholder = 'Write a message';
  const actions = el('div', 'wa-compose-actions');
  const attach = readerButton('wa-icon-btn', 'wa-attach', 'Attach file',
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m21.44 11.05-9.19 9.19a6 6 0 0 1-8.49-8.49l8.57-8.57A4 4 0 1 1 18 8.84l-8.59 8.57a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>');
  const file = el('input');
  file.type = 'file';
  file.id = 'wa-file';
  file.hidden = true;
  const save = el('button', 'wa-secondary', 'Save draft');
  save.type = 'button';
  save.id = 'wa-save-draft';
  const send = el('button', 'wa-primary', 'Send');
  send.type = 'button';
  send.id = 'wa-send';
  actions.append(attach, file, save, send);
  composer.append(textarea, actions);
  reader.append(head, messages, composer);

  back.addEventListener('click', collapseChat);
  send.addEventListener('click', sendMessage);
  save.addEventListener('click', saveDraft);
  attach.addEventListener('click', () => file.click());
  file.addEventListener('change', () => {
    const picked = file.files?.[0];
    if (picked) sendMedia(picked);
  });
  textarea.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      sendMessage();
    }
  });

  els.messages = messages;
  els.compose = textarea;
  els.sendBtn = send;
  els.attachBtn = attach;
  els.fileInput = file;
  els.chatTitle = title;
  return reader;
}

async function loadMessages() {
  if (!state.activeChat) return;
  setStatus('Loading messages…');
  try {
    const data = await request('/messages?chat_jid=' + encodeURIComponent(state.activeChat.jid) + '&limit=100');
    state.messages = Array.isArray(data.messages) ? data.messages : [];
    renderMessages();
    setStatus(isConnected(state.status) ? 'Connected' : 'Not connected', isConnected(state.status) ? 'ok' : '');
    await loadDraft();
  } catch (err) {
    setStatus(err.message || 'Could not load messages', 'err');
  }
}

async function openChat(chat, card) {
  if (!chat) return;
  const jid = chatJid(chat);
  if (!jid) return;
  collapseChat();
  state.activeChat = { jid, name: chatName(chat) };
  card.classList.add('doclib-card-expanded');
  card.appendChild(buildReader(state.activeChat));
  // The list handles its own scrolling; scrollIntoView also drags the
  // fixed window on iOS, so scroll the list directly.
  requestAnimationFrame(() => {
    const list = els.chatList;
    if (!list) return;
    const top = card.offsetTop - 4;
    list.scrollTop = Math.max(0, top);
  });
  await loadMessages();
}

async function sendMessage() {
  const text = String(els.compose?.value || '').trim();
  if (!text || !state.activeChat) return;
  if (els.sendBtn) els.sendBtn.disabled = true;
  try {
    await request('/send', { method: 'POST', body: JSON.stringify({ chat_jid: state.activeChat.jid, text }) });
    els.compose.value = '';
    if (state.draftId) {
      try { await request('/drafts/' + encodeURIComponent(state.draftId), { method: 'DELETE' }); } catch (_) {}
      state.draftId = null;
    }
    await loadMessages();
    uiModule.showToast?.('Message sent');
  } catch (err) {
    setStatus(err.message || 'Send failed', 'err');
    uiModule.showToast?.('WhatsApp send failed');
  } finally {
    if (els.sendBtn) els.sendBtn.disabled = false;
  }
}

async function saveDraft() {
  if (!state.activeChat) return;
  const text = String(els.compose?.value || '');
  try {
    if (!text.trim()) {
      if (state.draftId) {
        await request('/drafts/' + encodeURIComponent(state.draftId), { method: 'DELETE' });
        state.draftId = null;
      }
      uiModule.showToast?.('Draft cleared');
      return;
    }
    const data = await request('/drafts', {
      method: 'POST',
      body: JSON.stringify({ id: state.draftId || undefined, chat_jid: state.activeChat.jid, text }),
    });
    state.draftId = data.id || data.draft?.id || state.draftId;
    uiModule.showToast?.('Draft saved');
  } catch (err) {
    setStatus(err.message || 'Could not save draft', 'err');
  }
}

async function sendMedia(file) {
  if (!file || !state.activeChat) return;
  if (file.size > 25 * 1024 * 1024) {
    uiModule.showToast?.('Attachment is too large (max 25MB)');
    return;
  }
  const form = new FormData();
  form.append('chat_jid', state.activeChat.jid);
  form.append('caption', String(els.compose?.value || ''));
  form.append('file', file, file.name);
  if (els.attachBtn) els.attachBtn.disabled = true;
  setStatus('Uploading attachment…');
  try {
    const res = await fetch(API + '/send-media', { method: 'POST', credentials: 'same-origin', body: form });
    let data = null;
    try { data = await res.json(); } catch (_) {}
    if (!res.ok) throw apiError(data, `Upload failed (${res.status})`);
    els.compose.value = '';
    await loadMessages();
    uiModule.showToast?.('Attachment sent');
  } catch (err) {
    setStatus(err.message || 'Attachment failed', 'err');
    uiModule.showToast?.('WhatsApp attachment failed');
  } finally {
    if (els.attachBtn) els.attachBtn.disabled = false;
    if (els.fileInput) els.fileInput.value = '';
  }
}

function buildModal() {
  root = el('div', 'modal wa-overlay');
  root.id = 'whatsapp-modal';
  root.hidden = true;
  root.innerHTML = `
    <div class="modal-content doclib-modal-content wa-window" role="dialog" aria-modal="true" aria-label="WhatsApp">
      <div class="modal-header">
        <h4>
          <span class="wa-logo" aria-hidden="true">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>
          </span>
          <span>WhatsApp</span>
          <span class="wa-status" id="wa-status"></span>
        </h4>
        <div class="wa-head-actions">
          <button type="button" class="wa-icon-btn" id="wa-refresh" title="Refresh" aria-label="Refresh">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>
          </button>
          <button type="button" class="close-btn" id="wa-close" aria-label="Close">✖</button>
        </div>
      </div>
      <div class="modal-body" style="display:flex;flex-direction:column;gap:10px;overflow:hidden;">
        <div class="admin-card" style="flex:1;flex-direction:column;display:flex;overflow:hidden;min-height:0;">
          <div class="wa-connect" id="wa-connect-view" hidden>
            <div class="wa-connect-copy">
              <h3>Connect WhatsApp</h3>
              <p>Link your personal WhatsApp by scanning the QR code. Messages stay on this device.</p>
            </div>
            <div class="wa-qr-box" id="wa-qr-box" hidden><img id="wa-qr-img" alt="WhatsApp QR code"></div>
            <button type="button" class="wa-primary" id="wa-connect-btn">Show QR code</button>
          </div>
          <div class="memory-toolbar wa-toolbar" id="wa-toolbar" hidden style="margin-bottom:6px;">
            <div class="email-search-wrap" style="position:relative;flex:1;min-width:140px;">
              <div class="email-lib-chip-bar memory-search-input" style="width:100%;padding-left:26px;display:flex;align-items:center;min-height:30px;position:relative;">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="position:absolute;left:8px;top:50%;transform:translateY(-50%);pointer-events:none;color:var(--accent, var(--red));"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.35-4.35"/></svg>
                <input type="search" id="wa-chat-search" placeholder="Search chats — Enter for messages" autocomplete="off" style="flex:1;min-width:0;border:0;outline:none;background:transparent;color:inherit;font:inherit;padding:0;">
              </div>
            </div>
          </div>
          <div class="doclib-grid wa-chat-list" id="wa-chat-list" hidden></div>
        </div>
      </div>
    </div>`;
  document.body.appendChild(root);
  windowEl = root.querySelector('.wa-window');
  try {
    makeWindowDraggable(root, {
      content: windowEl,
      header: root.querySelector('.modal-header'),
      skipSelector: '.close-btn, .wa-icon-btn, input',
    });
  } catch (_) {}
  els = {
    status: root.querySelector('#wa-status'),
    connectView: root.querySelector('#wa-connect-view'),
    connectBtn: root.querySelector('#wa-connect-btn'),
    qrBox: root.querySelector('#wa-qr-box'),
    qrImg: root.querySelector('#wa-qr-img'),
    toolbar: root.querySelector('#wa-toolbar'),
    chatSearch: root.querySelector('#wa-chat-search'),
    chatList: root.querySelector('#wa-chat-list'),
    messages: null,
    compose: null,
    sendBtn: null,
    attachBtn: null,
    fileInput: null,
    chatTitle: null,
  };
  root.querySelector('#wa-close')?.addEventListener('click', close);
  root.querySelector('#wa-refresh')?.addEventListener('click', () => refreshAll());
  els.connectBtn?.addEventListener('click', connect);
  els.chatSearch?.addEventListener('input', () => {
    clearTimeout(buildModal._chatTimer);
    buildModal._chatTimer = setTimeout(() => loadChats(els.chatSearch.value.trim()), 250);
  });
  els.chatSearch?.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter') return;
    event.preventDefault();
    clearTimeout(buildModal._chatTimer);
    const query = els.chatSearch.value.trim();
    if (query) searchMessages(query);
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && root && !root.hidden) close();
  });
}

async function refreshAll() {
  setBusy(true);
  try {
    const status = await refreshStatus();
    if (isConnected(status)) await loadChats(els.chatSearch?.value || '');
  } finally {
    setBusy(false);
  }
}

function open() {
  if (!root) buildModal();
  root.hidden = false;
  document.body.classList.add('wa-open');
  refreshAll();
}

function close() {
  if (!root) return;
  stopPolling();
  collapseChat();
  root.hidden = true;
  document.body.classList.remove('wa-open');
}

function init() {
  const btn = document.getElementById('tool-whatsapp-btn');
  if (btn) {
    btn.addEventListener('click', open);
    btn.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      open();
    });
  }
  window.addEventListener('whatsapp-status-changed', (event) => {
    syncSidebarVisibility(event.detail);
  });
  syncSidebarFromStatus();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init, { once: true });
} else {
  init();
}

export { open as openWhatsApp, close as closeWhatsApp };
