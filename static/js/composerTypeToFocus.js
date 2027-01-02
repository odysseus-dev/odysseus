/**
 * Type-to-focus for the chat composer (#message): starting to type a printable
 * character outside editable fields and open overlays focuses the composer so
 * the browser inserts the keystroke natively without clicking the input first.
 */

const EDITABLE_SELECTOR = [
  'input',
  'textarea',
  'select',
  '[contenteditable]:not([contenteditable="false"])',
  '[role="textbox"]',
  '[role="searchbox"]',
  '[role="combobox"]',
  '[role="spinbutton"]',
  '[role="menu"]',
  '[role="listbox"]',
  '.xterm',
  '.CodeMirror',
  '.cm-editor',
].join(', ');

const OVERLAY_SELECTOR = [
  '.modal',
  '[role="dialog"]',
  '[aria-modal="true"]',
  '#search-overlay',
  '#styled-confirm-overlay',
  '#scoreboard-overlay',
  '#compare-model-overlay',
  '#research-overlay',
  '#model-picker-menu.open',
  '#export-menu.open',
].join(', ');

const HIDDEN_ANCESTOR_SELECTOR = '.hidden, [hidden], .modal-minimized, .minimized';

function _getComputedStyle(el, doc) {
  const view = doc?.defaultView || (typeof getComputedStyle === 'function' ? { getComputedStyle } : null);
  if (!view || typeof view.getComputedStyle !== 'function') return null;
  try {
    return view.getComputedStyle(el);
  } catch (_) {
    return null;
  }
}

function _isVisible(el, doc) {
  if (!el) return false;
  if (
    el.classList?.contains('hidden') ||
    el.classList?.contains('modal-minimized') ||
    el.classList?.contains('minimized')
  ) {
    return false;
  }
  if (el.hasAttribute?.('hidden')) return false;
  if (el.closest?.(HIDDEN_ANCESTOR_SELECTOR)) return false;
  const cs = _getComputedStyle(el, doc);
  if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
  return true;
}

function _isEditableElement(el) {
  if (!el) return false;
  const tag = String(el.tagName || '').toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (el.isContentEditable) return true;
  const ce = el.getAttribute?.('contenteditable');
  if (ce === '' || ce === 'true' || ce === 'plaintext-only') return true;
  if (el.closest?.(EDITABLE_SELECTOR)) return true;
  return false;
}

function _hasBlockingOverlay(doc) {
  if (!doc || typeof doc.querySelectorAll !== 'function') return false;
  const candidates = doc.querySelectorAll(OVERLAY_SELECTOR);
  for (const node of candidates) {
    if (_isVisible(node, doc)) return true;
  }
  return false;
}

/**
 * Determine whether a keydown event should focus the composer.
 *
 * @param {KeyboardEvent} e
 * @param {HTMLTextAreaElement} composer
 * @param {Document} [doc=document]
 * @returns {boolean}
 */
export function shouldTypeToFocus(e, composer, doc = document) {
  if (!e || !composer || !doc) return false;
  if (e.defaultPrevented) return false;
  if (e.isComposing || e.keyCode === 229) return false;
  if (e.ctrlKey || e.metaKey || e.altKey) return false;
  if (typeof e.key !== 'string' || e.key.length !== 1 || e.key === ' ') return false;

  if (doc.activeElement === composer) return false;
  if (composer.disabled || composer.readOnly) return false;
  if (!_isVisible(composer, doc)) return false;

  if (_isEditableElement(e.target) || _isEditableElement(doc.activeElement)) return false;
  if (_hasBlockingOverlay(doc)) return false;

  return true;
}

/**
 * Wire document-level type-to-focus onto the chat composer.
 *
 * @param {HTMLTextAreaElement} composer
 * @param {{ doc?: Document }} [options]
 * @returns {boolean} true when wired (or already wired)
 */
export function wireTypeToFocus(composer, options = {}) {
  const doc = options.doc || (typeof document !== 'undefined' ? document : null);
  if (!composer || !doc || typeof doc.addEventListener !== 'function') return false;
  if (composer._typeToFocusWired) return true;
  composer._typeToFocusWired = true;

  doc.addEventListener('keydown', (e) => {
    if (!shouldTypeToFocus(e, composer, doc)) return;
    composer.focus();
  });

  return true;
}
