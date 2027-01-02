/** What the person sees and can do in each connection state. */
const STATES = {
  connecting: { view: 'wait', title: 'Connecting to WhatsApp' },
  qr: { view: 'qr', title: 'Scan the code with your phone' },
  connected: { view: 'chats', title: 'Connected' },
  reconnecting: { view: 'chats', title: 'Connection lost. Trying again.' },
  replaced: { view: 'connect', title: 'Another session took over this connection' },
  logged_out: { view: 'connect', title: 'Logged out from the phone' },
  qr_expired: { view: 'connect', title: 'The code expired' },
  failed: { view: 'connect', title: 'The connection stopped' },
  disconnected: { view: 'connect', title: 'Not connected' },
};

export function describeStatus(status) {
  const known = STATES[status?.state] || STATES.disconnected;
  if (status?.problem) return { ...known, view: 'problem', title: 'WhatsApp is not available', canSend: false };
  // A linked account keeps its chats readable while the connection is down.
  if (known.view === 'connect' && status?.linked) return { ...known, view: 'chats', canSend: false, canConnect: true };
  if (known.view === 'wait' && status?.linked) return { ...known, view: 'chats', canSend: false };
  return { ...known, canSend: status?.state === 'connected' };
}

export function formatTime(seconds, now) {
  if (!seconds) return '';
  const date = new Date(seconds * 1000);
  return date.toDateString() === new Date(now).toDateString()
    ? date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleDateString([], { month: 'short', day: 'numeric' });
}

export function formatSize(bytes) {
  if (!bytes) return '';
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
