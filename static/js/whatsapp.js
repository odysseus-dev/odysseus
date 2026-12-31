/** Page entry of the WhatsApp feature, loaded when the window is opened first. */
import { createWhatsApp } from './features/whatsapp/index.js';
import { styledConfirm } from './ui.js?v=20261231release104';
import { makeWindowDraggable } from './windowDrag.js';

export default createWhatsApp({
  origin: window.location.origin,
  request: (...args) => fetch(...args),
  confirm: styledConfirm,
  makeDraggable: makeWindowDraggable,
  // On a phone Enter starts a new line, as in the chat.
  sendsWithEnter: () => !window.matchMedia('(max-width: 768px)').matches,
});
