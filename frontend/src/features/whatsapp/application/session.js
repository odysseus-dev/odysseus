/** State of the open WhatsApp window. It asks the server again while it is open. */
import { describeStatus } from '../domain/status.js';

const POLL_MS = 3000;

export function createWhatsAppSession({ api, schedule, cancel, onChange }) {
  const state = {
    status: null, chats: [], found: [], query: '', chat: null, messages: [], hasOlder: false, drafts: [], error: '',
  };
  let timer = null;
  let open = false;
  let pollError = '';
  // Answers can overtake each other. Only the newest request for a chat or a
  // search may change what is on screen.
  let chatTurn = 0;
  let searchTurn = 0;
  // Closing and reopening the window during a request must not leave two loops.
  let pollTurn = 0;

  const changed = () => { if (open) onChange(state); };

  async function guard(action) {
    try {
      state.error = '';
      return await action();
    } catch (error) {
      state.error = error.message;
      return null;
    } finally {
      changed();
    }
  }

  async function loadChats() {
    searchTurn += 1;
    const turn = searchTurn;
    const query = state.query;
    const [{ chats }, { messages }] = await Promise.all([
      api.chats(query), query.trim() ? api.search(query) : { messages: [] },
    ]);
    if (turn === searchTurn) Object.assign(state, { chats, found: messages });
  }

  async function loadChat() {
    const id = state.chat?.id;
    if (!id) return;
    const turn = chatTurn;
    const [{ chat, messages }, { drafts }] = await Promise.all([api.messages(id), api.drafts(id)]);
    if (turn !== chatTurn) return;
    // Keep the older pages that the person already loaded.
    const first = state.messages.findIndex((message) => message.id === messages[0]?.id);
    if (first <= 0) state.hasOlder = messages.length === 50;
    state.messages = first > 0 ? [...state.messages.slice(0, first), ...messages] : messages;
    Object.assign(state, { chat, drafts });
  }

  async function refresh() {
    state.status = await api.status();
    if (describeStatus(state.status).view !== 'chats') return;
    await Promise.all([loadChats(), loadChat()]);
  }

  async function poll() {
    const turn = pollTurn;
    try {
      await refresh();
      if (turn !== pollTurn) return;
      if (state.error === pollError) state.error = '';
      pollError = '';
    } catch (error) {
      if (turn !== pollTurn) return;
      pollError = error.message;
      state.error = pollError;
    }
    changed();
    timer = schedule(poll, POLL_MS);
  }

  return {
    state,
    start() {
      open = true;
      pollTurn += 1;
      cancel(timer);
      return poll();
    },
    stop() {
      open = false;
      pollTurn += 1;
      chatTurn += 1;
      cancel(timer);
      Object.assign(state, { chat: null, messages: [], drafts: [], query: '', found: [], error: '' });
    },
    connect: () => guard(async () => { await api.connect(); state.status = await api.status(); }),
    disconnect: () => guard(async () => {
      await api.disconnect();
      chatTurn += 1;
      Object.assign(state, { chat: null, messages: [], drafts: [], chats: [], found: [] });
      state.status = await api.status();
    }),
    search: (query) => { state.query = query; return guard(loadChats); },
    openChat: (id) => guard(async () => {
      chatTurn += 1;
      Object.assign(state, { chat: state.chats.find((chat) => chat.id === id) || { id }, messages: [], drafts: [] });
      await loadChat();
      await api.markRead(id);
      await loadChats();
    }),
    closeChat() {
      chatTurn += 1;
      Object.assign(state, { chat: null, messages: [], drafts: [] });
      changed();
    },
    loadOlder: () => guard(async () => {
      const turn = chatTurn;
      const { messages } = await api.messages(state.chat.id, state.messages[0].id);
      if (turn !== chatTurn) return;
      state.messages = [...messages, ...state.messages];
      state.hasOlder = messages.length === 50;
    }),
    /** Resolves to true only when WhatsApp accepted the message. */
    send: ({ text, file, draftId }) => guard(async () => {
      const { id } = state.chat;
      if (file) await api.sendFile(id, file, text);
      else await api.sendText(id, text);
      if (draftId) await api.deleteDraft(draftId).catch(() => {});
      await loadChat();
      return true;
    }),
    saveDraft: (text) => guard(async () => {
      await api.saveDraft(state.chat.id, text);
      await loadChat();
      return true;
    }),
    deleteDraft: (id) => guard(async () => { await api.deleteDraft(id); await loadChat(); }),
  };
}
