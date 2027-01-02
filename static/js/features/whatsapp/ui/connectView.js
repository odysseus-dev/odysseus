import { button, el } from './dom.js';

const STEPS = [
  'Open WhatsApp on your phone.',
  'Open Settings, then Linked devices.',
  'Choose Link a device and scan this code.',
];

/** Everything before the first chat: the warning, the code and what went wrong. */
export function renderConnect({ status, view, session }) {
  const box = el('div', { className: 'wa-connect' }, el('h4', { text: view.title, role: 'status' }));
  if (view.view === 'problem') {
    box.append(el('p', { text: status.problem }));
    return box;
  }
  if (view.view === 'wait') return box;
  if (view.view === 'qr') {
    box.append(
      el('img', { className: 'wa-qr', src: status.qr, alt: 'WhatsApp link code' }),
      el('ol', {}, ...STEPS.map((text) => el('li', { text }))),
    );
    return box;
  }
  box.append(
    el('p', { text: 'Odysseus connects through an unofficial library. This breaks the WhatsApp terms of service, and WhatsApp can restrict or ban your account.' }),
    el('p', { text: 'Your messages are stored on this Odysseus server. The assistant can read them and write drafts. It sends a message only after you confirm it.' }),
    button('I understand, connect', () => session.connect(), {
      className: 'confirm-btn confirm-btn-primary', 'data-key': 'connect',
    }),
  );
  return box;
}
