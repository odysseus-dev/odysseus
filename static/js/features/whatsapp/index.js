/** WhatsApp composition. The page passes in what it already has: dialogs and window dragging. */
import { createWhatsAppSession } from './application/session.js';
import { createWhatsAppApi } from './infrastructure/http.js';
import { createPanel } from './ui/panel.js';

export function createWhatsApp({ origin, request, confirm, makeDraggable, sendsWithEnter }) {
  const api = createWhatsAppApi({ origin, request });
  let panel = null;
  let opener = null;
  const session = createWhatsAppSession({
    api,
    schedule: (task, delay) => setTimeout(task, delay),
    cancel: (timer) => clearTimeout(timer),
    onChange: (state) => panel?.update(state),
  });

  function close() {
    if (!panel) return;
    session.stop();
    panel.root.remove();
    panel = null;
    opener?.focus?.();
  }

  function open() {
    if (panel) return;
    opener = document.activeElement;
    panel = createPanel({ session, api, confirm, makeDraggable, sendsWithEnter, now: () => Date.now(), onClose: close });
    panel.mount();
    void session.start();
  }

  return { open, close, toggle: () => (panel ? close() : open()) };
}
