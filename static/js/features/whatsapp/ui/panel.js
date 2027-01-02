/** The WhatsApp window: chats on the left, one conversation on the right. */
import { describeStatus } from '../domain/status.js';
import { renderChatList } from './chatList.js';
import { renderConnect } from './connectView.js';
import { createComposer, renderDrafts, renderMessages } from './conversation.js';
import { button, el } from './dom.js';

export const WINDOW_ID = 'whatsapp-modal';

/** Replace the content only when it differs, and keep the keyboard focus. */
function createRegion(node) {
  let shown = null;
  return (data, render) => {
    const next = JSON.stringify(data);
    if (next === shown) return false;
    shown = next;
    const key = node.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    node.replaceChildren(...[render()].flat());
    if (key) node.querySelector(`[data-key="${key}"]`)?.focus();
    return true;
  };
}

export function createPanel({ session, api, confirm, makeDraggable, now, sendsWithEnter, onClose }) {
  const search = el('input', {
    type: 'search', className: 'memory-search-input', placeholder: 'Search chats and messages',
    'aria-label': 'Search chats and messages', on: { input: () => session.search(search.value) },
  });
  const chats = el('div', { className: 'wa-chats' });
  const messages = el('div', { className: 'wa-messages', role: 'list', 'aria-label': 'Messages', tabindex: 0 });
  const drafts = el('div');
  const composer = createComposer({ session, sendsWithEnter });
  const title = el('strong', { className: 'wa-chat-name' });
  const back = button('Back', () => { session.closeChat(); search.focus(); }, { className: 'confirm-btn confirm-btn-secondary wa-back' });
  const conversation = el('section', { className: 'wa-conversation', 'aria-label': 'Conversation' },
    el('div', { className: 'wa-title' }, back, title), messages, drafts, composer.node);
  const empty = el('p', { className: 'muted wa-empty', text: 'Choose a chat.' });
  const list = el('section', { className: 'wa-list', 'aria-label': 'Chats' }, search, chats);
  const main = el('div', { className: 'wa-main' }, list, conversation, empty);
  const connect = el('div');
  const banner = el('div', { className: 'wa-banner', role: 'status' });
  const error = el('div', { className: 'wa-banner wa-error', role: 'alert' });
  const account = el('span', { className: 'memory-count' });
  const disconnect = button('Disconnect', async () => {
    const agreed = await confirm(
      'Odysseus is removed from the linked devices of your phone. Your chats, drafts and downloads on this server are deleted. Your phone keeps its messages.',
      { title: 'Disconnect WhatsApp?', confirmText: 'Disconnect', danger: true },
    );
    if (agreed) await session.disconnect();
  });
  const close = el('button', {
    type: 'button', className: 'close-btn', text: '✖', 'aria-label': 'Close', on: { click: () => onClose() },
  });
  const header = el('div', { className: 'modal-header' }, el('h4', { text: 'WhatsApp' }), account,
    el('span', { className: 'grow' }), disconnect, close);
  const content = el('div', {
    className: 'modal-content whatsapp-modal-content', role: 'dialog', 'aria-label': 'WhatsApp',
  }, header, error, banner, connect, main);
  const root = el('div', { className: 'modal', id: WINDOW_ID }, content);

  const showChats = createRegion(chats);
  const showMessages = createRegion(messages);
  const showDrafts = createRegion(drafts);
  const showConnect = createRegion(connect);
  const showBanner = createRegion(banner);
  let chatOnScreen = null;

  function update(state) {
    const view = describeStatus(state.status);
    const connected = view.view === 'chats';
    const chat = state.chat?.id ?? null;
    error.textContent = state.error;
    error.hidden = !state.error;
    main.hidden = !connected;
    connect.hidden = connected || !state.status;
    disconnect.hidden = !state.status?.account?.number;
    account.textContent = state.status?.account?.number || '';
    banner.hidden = !connected || view.canSend;
    showBanner([view.title, view.canConnect], () => [
      el('span', { text: view.title }),
      ...(view.canConnect ? [button('Connect again', () => session.connect(), { 'data-key': 'connect' })] : []),
    ]);
    if (!connected) {
      if (state.status) showConnect(state.status, () => renderConnect({ status: state.status, view, session }));
      return;
    }
    main.classList.toggle('wa-has-chat', chat !== null);
    conversation.hidden = chat === null;
    empty.hidden = chat !== null;
    showChats([state.chats, state.found, state.query, chat], () => renderChatList({ state, session, now: now() }));
    composer.update({ chat, sending: view.canSend });
    if (chat === null) { chatOnScreen = null; return; }
    title.textContent = [state.chat.name, state.chat.number !== state.chat.name && state.chat.number]
      .filter(Boolean).join(', ');
    const atEnd = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 40;
    const height = messages.scrollHeight;
    const top = messages.scrollTop;
    const newest = messages.dataset.newest;
    messages.dataset.newest = state.messages.at(-1)?.id ?? '';
    if (showMessages([state.messages, state.hasOlder, chat], () => renderMessages({ state, session, api, now: now() }))) {
      // Follow new messages, and hold the place when older ones are added above.
      if (chatOnScreen !== chat || atEnd) messages.scrollTop = messages.scrollHeight;
      else if (newest === messages.dataset.newest) messages.scrollTop = top + messages.scrollHeight - height;
      else messages.scrollTop = top;
    }
    if (state.messages.length) chatOnScreen = chat;
    showDrafts(state.drafts, () => renderDrafts({ state, session, onUse: composer.use }));
  }

  const onKey = (event) => {
    if (event.key !== 'Escape' || event.defaultPrevented) return;
    event.preventDefault();
    onClose();
  };
  root.addEventListener('keydown', onKey);
  root.addEventListener('mousedown', (event) => { if (event.target === root) onClose(); });
  return {
    root,
    update,
    mount() {
      document.body.append(root);
      makeDraggable(root, { content, header });
      update(session.state);
      close.focus();
    },
  };
}
