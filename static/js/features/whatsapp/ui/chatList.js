import { formatTime } from '../domain/status.js';
import { el } from './dom.js';

function row({ key, title, detail, time, unread, current, onOpen }) {
  return el('button', {
    type: 'button', className: 'wa-chat', 'data-key': key, 'aria-current': current ? 'true' : null,
    on: { click: onOpen },
  },
  el('span', { className: 'wa-chat-name', text: title }),
  el('span', { className: 'memory-count', text: time }),
  el('span', { className: 'wa-chat-preview', text: detail }),
  unread ? el('span', { className: 'wa-unread', text: unread, 'aria-label': `${unread} unread` }) : null);
}

export function renderChatList({ state, session, now }) {
  const chats = state.chats.map((chat) => row({
    key: `chat-${chat.id}`, title: chat.name, detail: chat.preview, time: formatTime(chat.last_at, now),
    unread: chat.unread, current: chat.id === state.chat?.id, onOpen: () => session.openChat(chat.id),
  }));
  const found = state.found.map((message) => row({
    key: `found-${message.id}`, title: message.chat, detail: message.text || message.media?.filename,
    time: formatTime(message.at, now), onOpen: () => session.openChat(message.chat_id),
  }));
  const nodes = [...chats];
  if (found.length) nodes.push(el('h4', { text: 'Messages' }), ...found);
  if (!nodes.length) {
    nodes.push(el('p', {
      className: 'muted', text: state.query ? 'Nothing found.' : 'No chats yet. New messages appear here.',
    }));
  }
  return nodes;
}
