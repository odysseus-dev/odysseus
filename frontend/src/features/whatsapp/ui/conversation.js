import { formatSize, formatTime } from '../domain/status.js';
import { button, el } from './dom.js';

const IMAGES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);

function attachment(message, api) {
  const { media } = message;
  const url = api.fileUrl(message.id);
  if (IMAGES.has(media.mimetype)) {
    return el('img', { className: 'wa-image', src: url, alt: media.filename || 'Image', loading: 'lazy' });
  }
  if (media.kind === 'audio' || media.kind === 'video') {
    return el(media.kind, { className: 'wa-image', src: url, controls: true, preload: 'none' });
  }
  const label = [media.filename || 'File', formatSize(media.size)].filter(Boolean).join(', ');
  return el('a', { className: 'accent-link', href: url, download: media.filename || '', text: label });
}

export function renderMessages({ state, session, api, now }) {
  const nodes = state.messages.map((message) => el('div', {
    className: message.from_me ? 'wa-message wa-own' : 'wa-message', role: 'listitem',
  },
  state.chat.group && !message.from_me ? el('strong', { text: message.sender || 'Unknown contact' }) : null,
  message.media ? attachment(message, api) : null,
  message.deleted ? el('em', { className: 'muted', text: 'This message was deleted.' }) : null,
  message.text ? el('div', { className: 'wa-text', text: message.text }) : null,
  el('span', { className: 'memory-count', text: formatTime(message.at, now) })));
  if (state.hasOlder) nodes.unshift(button('Show older messages', () => session.loadOlder(), { 'data-key': 'older' }));
  return nodes;
}

export function renderDrafts({ state, session, onUse }) {
  return state.drafts.map((draft) => el('div', { className: 'wa-draft' },
    el('div', { className: 'wa-text' },
      el('span', { className: 'memory-count', text: draft.by_agent ? 'Draft by the assistant: ' : 'Draft: ' }),
      draft.text),
    button('Edit', () => onUse(draft), { 'data-key': `use-${draft.id}` }),
    button('Delete', () => session.deleteDraft(draft.id), { 'data-key': `delete-${draft.id}` })));
}

/** The composer keeps its text while the messages around it change. */
export function createComposer({ session, sendsWithEnter }) {
  let draftId = null;
  let chatId = null;
  let busy = false;
  let canSend = false;
  const input = el('textarea', { rows: 2, placeholder: 'Write a message', 'aria-label': 'Message' });
  const picker = el('input', { type: 'file', hidden: true, 'aria-label': 'File to send' });
  const file = el('span', { className: 'memory-count wa-file' });
  const removeFile = button('Remove file', () => { picker.value = ''; sync(); }, { hidden: true });
  const attach = button('Attach', () => picker.click());
  const save = button('Save draft', () => run(() => session.saveDraft(input.value)));
  const send = button('Send', () => run(() => session.send({
    text: input.value, file: picker.files[0], draftId,
  })), { className: 'confirm-btn confirm-btn-primary' });

  function sync() {
    const chosen = picker.files[0];
    file.textContent = chosen ? chosen.name : '';
    removeFile.hidden = !chosen;
    send.disabled = busy || !canSend || !(input.value.trim() || chosen);
    save.disabled = busy || !input.value.trim() || Boolean(chosen);
    attach.disabled = busy;
    input.readOnly = busy;
  }

  function clear() {
    input.value = '';
    picker.value = '';
    draftId = null;
    sync();
  }

  async function run(action) {
    if (busy) return;
    const startedIn = chatId;
    busy = true;
    sync();
    const done = await action();
    busy = false;
    // A failed send keeps the text, and another chat keeps its own.
    if (done && chatId === startedIn) clear();
    sync();
    input.focus();
  }

  input.addEventListener('input', sync);
  picker.addEventListener('change', sync);
  input.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || !sendsWithEnter()) return;
    event.preventDefault();
    if (!send.disabled) send.click();
  });
  return {
    node: el('div', { className: 'wa-composer' }, input, picker,
      el('div', { className: 'wa-actions' }, attach, file, removeFile, save, send)),
    use(draft) {
      input.value = draft.text;
      draftId = draft.id;
      sync();
      input.focus();
    },
    update({ chat, sending }) {
      if (chat !== chatId) {
        chatId = chat;
        clear();
      }
      canSend = sending;
      sync();
    },
  };
}
