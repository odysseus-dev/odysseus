/**
 * The user's own image editor settings: tool keys, how far undo reaches and what
 * the View menu shows. Kept in this browser and used for every picture.
 */
import { TOOL_SHORTCUTS } from './tool-shortcuts.js';

export const PREFERENCES_KEY = 'ge-preferences';
export const PREFERENCES_EVENT = 'ge-preferences-changed';
export const UNDO_STEPS = [30, 60, 120];
export const VIEW_KEYS = ['rulersVisible', 'gridVisible', 'snapEnabled', 'snapToGrid', 'gridSize'];

// Keys the editor uses for something other than picking a tool.
const RESERVED_KEYS = { Q: 'Quick Mask', X: 'Swap colours', D: 'Black and white', '[': 'Smaller brush', ']': 'Larger brush', '?': 'Shortcut list' };

function storageOf(storage) {
  if (storage) return storage;
  try { return globalThis.localStorage || null; } catch { return null; }
}

export function loadPreferences(storage) {
  let saved = null;
  try { saved = JSON.parse(storageOf(storage)?.getItem(PREFERENCES_KEY) || 'null'); } catch { /* unreadable: use the defaults */ }
  const value = saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {};
  const keys = value.keys && typeof value.keys === 'object' ? value.keys : {};
  const view = {};
  for (const name of VIEW_KEYS) {
    const item = value.view?.[name];
    if (name === 'gridSize') {
      if (Number.isFinite(item)) view.gridSize = Math.max(2, Math.min(1000, Math.round(item)));
    } else if (typeof item === 'boolean') view[name] = item;
  }
  return {
    keys: Object.fromEntries(Object.entries(keys).filter(([, key]) => key === '' || isToolKey(key))),
    undoSteps: UNDO_STEPS.includes(value.undoSteps) ? value.undoSteps : UNDO_STEPS[0],
    view,
  };
}

export function savePreferences(change, storage) {
  const next = { ...loadPreferences(storage), ...change };
  try { storageOf(storage)?.setItem(PREFERENCES_KEY, JSON.stringify(next)); } catch { /* storage may be full or blocked */ }
  if (typeof document !== 'undefined') document.dispatchEvent(new CustomEvent(PREFERENCES_EVENT));
  return next;
}

export function resetPreferences(storage) {
  return savePreferences({ keys: {}, undoSteps: UNDO_STEPS[0], view: {} }, storage);
}

/** A tool key is one letter that the editor does not already use. */
export function isToolKey(key) {
  return typeof key === 'string' && /^[A-Z]$/.test(key) && !(key in RESERVED_KEYS);
}

/** Why `key` cannot be a tool key, or '' when it can. */
export function toolKeyProblem(key) {
  const upper = String(key || '').toUpperCase();
  if (RESERVED_KEYS[upper]) return `${upper} is used for ${RESERVED_KEYS[upper]}. Pick another letter.`;
  return isToolKey(upper) ? '' : 'Press a single letter.';
}

/** Tool id -> key, with the user's choices over the defaults ('' means none). */
export function toolKeys(preferences = loadPreferences()) {
  const result = { ...TOOL_SHORTCUTS, ...preferences.keys };
  for (const id of Object.keys(result)) if (!result[id]) delete result[id];
  return result;
}

/** Give `toolId` a key ('' removes it). A tool that had that key loses it. */
export function setToolKey(toolId, key, storage) {
  const upper = String(key || '').toUpperCase();
  if (upper && !isToolKey(upper)) return { error: toolKeyProblem(upper) };
  const preferences = loadPreferences(storage);
  const current = toolKeys(preferences);
  const previousOwner = upper ? Object.keys(current).find(id => id !== toolId && current[id] === upper) || null : null;
  const keys = { ...preferences.keys, [toolId]: upper };
  if (previousOwner) keys[previousOwner] = '';
  for (const id of Object.keys(keys)) if (keys[id] === (TOOL_SHORTCUTS[id] || '')) delete keys[id];
  savePreferences({ keys }, storage);
  return { previousOwner };
}

/** Undo limits for history-budget.js: more steps also get more memory. */
export function undoLimits(preferences = loadPreferences()) {
  return { entries: preferences.undoSteps, bytes: (preferences.undoSteps / UNDO_STEPS[0]) * 192 * 1024 * 1024 };
}

/** Remember the current View menu choices for the next picture. */
export function rememberView(state, storage) {
  return savePreferences({ view: Object.fromEntries(VIEW_KEYS.map(name => [name, state[name]])) }, storage);
}
