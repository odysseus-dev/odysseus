/** WhatsApp HTTP port. */
export function createWhatsAppApi({ origin, request }) {
  async function call(method, path, body) {
    const form = body instanceof FormData;
    const response = await request(`${origin}/api${path}`, {
      method,
      credentials: 'same-origin',
      headers: body && !form ? { 'Content-Type': 'application/json' } : {},
      body: body && !form ? JSON.stringify(body) : body,
    });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      const detail = typeof data?.detail === 'string' ? data.detail : '';
      throw new Error(detail || `The request failed (${response.status}).`);
    }
    return data;
  }
  const chat = (id, rest) => `/whatsapp/chats/${id}/${rest}`;
  return {
    status: () => call('GET', '/whatsapp/status'),
    connect: () => call('POST', '/whatsapp/connect'),
    disconnect: () => call('POST', '/whatsapp/disconnect'),
    chats: (query) => call('GET', `/whatsapp/chats?q=${encodeURIComponent(query)}`),
    search: (query) => call('GET', `/whatsapp/search?q=${encodeURIComponent(query)}`),
    messages: (id, before) => call('GET', chat(id, `messages${before ? `?before=${before}` : ''}`)),
    markRead: (id) => call('POST', chat(id, 'read')),
    sendText: (id, text) => call('POST', chat(id, 'messages'), { text }),
    async sendFile(id, file, caption) {
      const form = new FormData();
      form.append('files', file, file.name);
      const { files } = await call('POST', '/upload', form);
      return call('POST', chat(id, 'files'), { upload_id: files[0].id, caption });
    },
    drafts: (id) => call('GET', `/whatsapp/drafts?chat_id=${id}`),
    saveDraft: (id, text) => call('POST', chat(id, 'drafts'), { text }),
    deleteDraft: (id) => call('DELETE', `/whatsapp/drafts/${id}`),
    fileUrl: (messageId) => `${origin}/api/whatsapp/messages/${messageId}/file`,
  };
}
