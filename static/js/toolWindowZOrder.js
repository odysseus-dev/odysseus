export const TOOL_WINDOW_SELECTOR = 'body > .modal:not(#styled-confirm-overlay), body > .research-overlay, body > .notes-pane-backdrop, .doc-editor-pane';

export function topToolWindowZ(options = {}) {
  const {
    exclude = null,
    root = globalThis.document,
    getStyle = globalThis.getComputedStyle,
    floor = 250,
  } = options;
  let top = floor;
  if (!root || typeof root.querySelectorAll !== 'function' || typeof getStyle !== 'function') return top;
  root.querySelectorAll(TOOL_WINDOW_SELECTOR).forEach(el => {
    if (!el || el === exclude) return;
    if (el.classList?.contains('hidden') || el.classList?.contains('modal-minimized')) return;
    const cs = getStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return;
    const z = parseInt(cs.zIndex, 10);
    if (Number.isFinite(z)) top = Math.max(top, z);
  });
  return top;
}

export function nextToolWindowZ(options = {}) {
  const { current = null } = options;
  const top = topToolWindowZ(options);
  const currentZ = parseInt(current, 10);
  if (Number.isFinite(currentZ) && currentZ > top) return currentZ;
  return top + 1;
}

// Dock chips pinned by the minimized-dock drag interactions reach z 10030
// (free-drag) / 10020 (mobile rest) — see modalManager.js. A body-portaled
// dropdown has to clear those too, not just the open tool-window stack, so this
// floor keeps it above a chip even when no modal is currently raised.
const DOCK_OVERLAY_FLOOR = 10030;

// The z a body-portaled dropdown/menu needs so it always sits just above every
// open tool window (and the dock chips) right now. Tool modals get a
// monotonically increasing z from the bring-to-front counter (modalManager),
// which climbs unbounded over a long session — so the hardcoded `z-index: 10001`
// these dropdowns historically used eventually rendered them BEHIND their own
// modal (#4720). Derive the value from the live stack instead, sharing the same
// single source of truth as nextToolWindowZ().
export function topPortalZ(options = {}) {
  const { root = globalThis.document } = options;
  const lift = parseInt(root?.documentElement?.style?.getPropertyValue?.('--ge-lift'), 10) || 0;
  return Math.max(topToolWindowZ(options), DOCK_OVERLAY_FLOOR + lift) + 1;
}

// The image editor's floating panels and menus live on <body> with fixed
// layers between 9999 and 10030. --ge-lift moves that whole band above the
// editor window whenever the window itself has been raised past it.
export function followEditorWindowZ(modal) {
  const root = document.documentElement;
  const sync = () => {
    const z = parseInt(getComputedStyle(modal).zIndex, 10) || 0;
    root.style.setProperty('--ge-lift', String(Math.max(0, z - 9998)));
  };
  const observer = new MutationObserver(sync);
  observer.observe(modal, { attributes: true, attributeFilter: ['style', 'class'] });
  sync();
  return () => {
    observer.disconnect();
    root.style.removeProperty('--ge-lift');
  };
}
