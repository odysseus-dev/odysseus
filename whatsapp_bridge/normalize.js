const MEDIA_KINDS = {
  imageMessage: 'image',
  videoMessage: 'video',
  audioMessage: 'audio',
  documentMessage: 'document',
  stickerMessage: 'sticker',
};
const CHAT_ADDRESS = /@(?:s\.whatsapp\.net|lid|g\.us)$/;

const isChat = (id) => typeof id === 'string' && CHAT_ADDRESS.test(id);

function textOf(content) {
  return content.conversation
    || content.extendedTextMessage?.text
    || content.imageMessage?.caption
    || content.videoMessage?.caption
    || content.documentMessage?.caption
    || content.buttonsResponseMessage?.selectedDisplayText
    || content.listResponseMessage?.title
    || content.templateButtonReplyMessage?.selectedDisplayText
    || '';
}

function isViewOnce(message) {
  return Boolean(message?.key?.isViewOnce
    || message?.message?.viewOnceMessage
    || message?.message?.viewOnceMessageV2
    || message?.message?.viewOnceMessageV2Extension
    || message?.message?.imageMessage?.viewOnce
    || message?.message?.videoMessage?.viewOnce
    || message?.message?.audioMessage?.viewOnce);
}

export function normalizeMessage(message, baileys, encode) {
  const key = message?.key;
  if (!key?.id || !isChat(key.remoteJid)) return null;
  const row = {
    id: key.id,
    chat: key.remoteJid,
    chat_alt: key.remoteJidAlt ?? null,
    sender: key.participant ?? null,
    sender_alt: key.participantAlt ?? null,
    from_me: Boolean(key.fromMe),
    name: key.fromMe ? null : message.pushName ?? null,
    timestamp: Number(message.messageTimestamp ?? 0),
    text: '',
    media: null,
  };
  // The sender chose that this can be seen once, on the phone.
  if (isViewOnce(message)) return { ...row, view_once: true };
  const content = baileys.normalizeMessageContent(message.message) ?? {};
  row.text = textOf(content);
  const type = baileys.getContentType(content);
  const media = MEDIA_KINDS[type] ? content[type] : null;
  if (media) {
    row.media = {
      kind: MEDIA_KINDS[type],
      mimetype: media.mimetype ?? null,
      filename: media.fileName ?? null,
      size: Number(media.fileLength ?? 0),
      raw: encode({ key, message: message.message }),
    };
  }
  return row.text || row.media ? row : null;
}

export function messageUpdate({ key, update }, baileys) {
  if (!key?.id || !isChat(key.remoteJid)) return null;
  // The sender goes along so nobody can edit or delete another member's message.
  const change = {
    chat: key.remoteJid,
    id: key.id,
    sender: key.participant ?? null,
    from_me: Boolean(key.fromMe),
  };
  if (update?.message === null) return { ...change, deleted: true };
  const edited = update?.message?.editedMessage?.message;
  if (!edited) return null;
  const text = textOf(baileys.normalizeMessageContent(edited) ?? {});
  return text ? { ...change, text } : null;
}

export function normalizeContact(contact) {
  if (!isChat(contact?.id)) return null;
  return {
    id: contact.id,
    lid: contact.lid ?? null,
    phone: contact.phoneNumber ?? null,
    name: contact.name ?? null,
    notify: contact.verifiedName ?? contact.notify ?? null,
  };
}

export function normalizeChat(chat) {
  if (!isChat(chat?.id)) return null;
  return {
    id: chat.id,
    name: chat.name ?? chat.subject ?? null,
    unread: typeof chat.unreadCount === 'number' ? Math.max(0, chat.unreadCount) : null,
  };
}
