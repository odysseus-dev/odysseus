// static/js/markdown.js

/**
 * Markdown rendering and content processing utilities
 */

import uiModule from './ui.js?v=20261221smoothscroll1';
import { splitTableRow } from './markdown/tableRow.js';
import { replaceEmojiShortcodes, hasEmojiShortcode } from './emojiShortcodes.js';
import { escapeHtmlText } from './shared/domain/html.js';
import { compactUrlSchemeValue } from './shared/domain/urlSchemes.js';
import DOMPurify from '../lib/dompurify/purify.es.mjs';

var escapeHtml = uiModule.esc;

// Mermaid and KaTeX are vendored under /static/lib and fetched on first use.
// Loading them from <head> cost every session ~985 KB on the wire even though
// most chats never contain a diagram or a formula. Both loaders memoise the
// *promise* rather than the resolved library, so concurrent callers share one
// fetch and a double trigger cannot start two loads. A failed load clears the
// memo so the next diagram/formula retries instead of being poisoned forever.
const MERMAID_SRC = '/static/lib/mermaid.min.js';
const KATEX_SRC = '/static/lib/katex/katex.min.js';
const KATEX_CSS = '/static/lib/katex/katex.min.css';
// Marks math emitted before KaTeX finished loading; renderMath() swaps these
// for typeset output. The source stays as readable text inside the span, so a
// load that never completes degrades to plain text rather than to nothing.
const MATH_PENDING_CLASS = 'ody-math-pending';

// KaTeX has no entity syntax: it reads a bare "&" as an alignment marker and
// errors out on anything that is not a valid column break, so "a &lt; b" comes
// back as a red .katex-error instead of a formula. mdToHtml escapes the whole
// string before the math pass, which leaves two spellings of the same
// character at the delimiters — a typed "<" arrives as "&lt;", while a typed
// "&lt;" arrives as "&amp;lt;" — and both have to reach KaTeX as "<".
//
// One alternation, longest form first, so nothing this writes is scanned
// again. Chained .replace() calls cannot do it: unescaping "&amp;" first lets
// the next pass eat the "&lt;" it just produced (the double-unescape CodeQL
// flags), and unescaping it last leaves the entity spelling intact and breaks
// the render. The code-block pass upstream keeps its chained order on purpose
// — Markdown does not decode entities inside code, so "&lt;" there is meant to
// stay visible.
const MATH_SOURCE_ENTITY_RE = /&amp;(?:lt|gt|amp|quot|#39);|&lt;|&gt;|&amp;/g;
const MATH_SOURCE_ENTITIES = {
  '&amp;lt;': '<',
  '&amp;gt;': '>',
  '&amp;amp;': '&',
  '&amp;quot;': '"',
  '&amp;#39;': "'",
  '&lt;': '<',
  '&gt;': '>',
  '&amp;': '&',
};

function decodeMathSource(text) {
  return String(text).replace(MATH_SOURCE_ENTITY_RE, (entity) => MATH_SOURCE_ENTITIES[entity]);
}

let _mermaidPromise = null;
let _katexPromise = null;
let _mathFlushScheduled = false;

function _loadScript(src) {
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = src;
    script.addEventListener('load', () => resolve(), { once: true });
    script.addEventListener('error', () => reject(new Error('Failed to load ' + src)), { once: true });
    document.head.appendChild(script);
  });
}

function _loadStylesheet(href) {
  // Resolves either way: without the stylesheet KaTeX still produces correct
  // markup, just unstyled, which beats failing the whole math render.
  return new Promise((resolve) => {
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = href;
    link.addEventListener('load', () => resolve(), { once: true });
    link.addEventListener('error', () => resolve(), { once: true });
    document.head.appendChild(link);
  });
}

// Text from outside can ask the model for an image whose address holds what the
// chat knows, and showing it would send that address without a click. While this
// is on, images from other sites are links and diagrams are code.
// Documents (`shortcodes: false`) and notes follow their own rules.
let _imagesAsLinks = false;

/** On for the rest of the open chat; the first message of the next one turns it off. */
export function setImagesAsLinks(on) {
  _imagesAsLinks = !!on;
}

/** Run one synchronous render with its own setting. */
export function withImagesAsLinks(on, render) {
  const before = _imagesAsLinks;
  _imagesAsLinks = !!on;
  try { return render(); } finally { _imagesAsLinks = before; }
}

// A Run button sends its code to the server, so only the ones written below
// count. HTML from an email, an answer or a note can copy the class, but it
// cannot know this page's key.
const RUN_KEY = _randomSlotToken();
export const isOwnRunButton = (button) => button.dataset.runKey === RUN_KEY;

/**
 * Load Mermaid on first use and initialize it once.
 */
export function ensureMermaid() {
  return (_mermaidPromise ??= _loadScript(MERMAID_SRC)
    .then(() => {
      if (!window.mermaid) throw new Error('mermaid global missing after load');
      window.mermaid.initialize({ startOnLoad: false, theme: 'dark', securityLevel: 'strict' });
      return window.mermaid;
    })
    .catch((err) => {
      _mermaidPromise = null;
      throw err;
    }));
}

/**
 * Load KaTeX (script + stylesheet) on first use.
 */
export function ensureKatex() {
  return (_katexPromise ??= Promise.all([_loadScript(KATEX_SRC), _loadStylesheet(KATEX_CSS)])
    .then(() => {
      if (!window.katex) throw new Error('katex global missing after load');
      return window.katex;
    })
    .catch((err) => {
      _katexPromise = null;
      throw err;
    }));
}

// mdToHtml() is synchronous and its callers insert the returned string into the
// DOM themselves, so the placeholders are usually not attached yet when this
// fires. Loading first and scanning afterwards covers that gap: by the time
// KaTeX is in, the caller's innerHTML assignment has long since happened.
//
// setTimeout, not requestAnimationFrame: this has nothing to do with paint, and
// rAF is throttled to a stop in a background tab (and never fires at all in a
// headless browser), which would leave math untypeset until the tab is focused.
function _scheduleMathFlush() {
  if (_mathFlushScheduled) return;
  _mathFlushScheduled = true;
  setTimeout(() => {
    _mathFlushScheduled = false;
    ensureKatex()
      .then(() => renderMath(document))
      .catch((e) => console.warn('KaTeX load error:', e));
  }, 0);
}

function safeLinkUrl(rawUrl) {
  const url = String(rawUrl || '').trim();
  if (url.startsWith('#')) {
    return /^#[A-Za-z0-9_.~%:@-]*$/.test(url) ? url : '';
  }
  try {
    const parsed = new URL(url, window.location.origin);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href;
    }
  } catch (_) {
    return '';
  }
  return '';
}

// A note keeps what its author wrote in a link: a "title", a mailto: or tel:
// target, a path on this site. Chat and documents keep http(s) and anchors
// only, as before.
const NOTE_LINK_TITLE_RE = /^(\S+)\s+"([^"]*)"\s*$/;
function noteLinkTarget(rawUrl) {
  let url = String(rawUrl || '').trim();
  let title = '';
  const titled = NOTE_LINK_TITLE_RE.exec(url);
  if (titled) [, url, title] = titled;
  if (/^(?:mailto|tel):[^\s]+$/i.test(url)) return { url, title };
  if (/^\/(?!\/)/.test(url)) {
    try {
      if (new URL(url, window.location.origin).origin === window.location.origin) return { url, title };
    } catch (_) {
      return { url: '', title };
    }
  }
  return { url: safeLinkUrl(url), title };
}

// `stamp` (the note editor only, see mdToHtml's `sourceMap`) is extra
// attributes carrying the link's markdown as written, so an edit writes back
// every scheme and title. A target the renderer refuses still becomes an <a>,
// with no href: inert, but the editor can show and edit it.
function linkHtml(text, url, notes = false, stamp = '') {
  const target = notes ? noteLinkTarget(url) : { url: safeLinkUrl(url), title: '' };
  const safeUrl = target.url;
  const safeText = escapeHtml(text);
  if (!safeUrl) return stamp ? `<a${stamp}>${safeText}</a>` : safeText;
  const title = target.title ? ` title="${escapeHtml(target.title)}"` : '';
  if (safeUrl.startsWith('#')) {
    return `<a href="${safeUrl}" class="chat-link"${title}${stamp}>${safeText}</a>`;
  }
  return `<a href="${escapeHtml(safeUrl)}"${title} target="_blank" rel="noopener noreferrer"${stamp}>${safeText}</a>`;
}

function linkifyPlainEmailUidLines(src) {
  return String(src || '').split('\n').map((line) => {
    if (!/\bUID:?\s*\d+\b/i.test(line)) return line;
    if (line.includes('#email-') || /\]\s*\(/.test(line) || line.includes('|')) return line;
    const match = line.match(/^(\s*(?:[-*]\s+|\d+[.)]\s+)?)(.{3,220}?)(\s+(?:--|—|-)\s+(?=(?:[Ff]rom\b|[A-Z][a-z]{2}\s+\d|20\d{2}|\b[Uu][Ii][Dd]\b|[A-Z][A-Za-z]+ [A-Z][A-Za-z]+[, ])).{0,320}?\b[Uu][Ii][Dd]:?\s*(\d+)\b.*)$/);
    if (!match) return line;
    const [, prefix, rawLabel, rest, uid] = match;
    const label = rawLabel.trim().replace(/^\*\*([\s\S]+)\*\*$/, '$1');
    if (!label || /\bUID:?\s*\d+\b/i.test(label)) return line;
    return `${prefix}[${label}](#email-${uid})${rest}`;
  }).join('\n');
}

function linkifyRawEmailToolBlocks(src) {
  const lines = String(src || '').split('\n');
  for (let i = 0; i < lines.length; i += 1) {
    const match = lines[i].match(/^(\s*\d+\.\s+)\*\*([^\n*]+?)\*\*\s*$/);
    if (!match || lines[i].includes('#email-') || /\]\s*\(/.test(lines[i])) continue;
    let uid = '';
    for (let j = i + 1; j < Math.min(lines.length, i + 10); j += 1) {
      if (/^\s*\d+\.\s+\*\*/.test(lines[j])) break;
      const uidMatch = lines[j].match(/^\s*UID:\s*(\d+)\b/i);
      if (uidMatch) {
        uid = uidMatch[1];
        break;
      }
    }
    if (!uid) continue;
    const label = match[2].trim();
    if (!label) continue;
    lines[i] = `${match[1]}[${label}](#email-${uid})`;
  }
  return lines.join('\n');
}

// Read-email responses are often rendered as an unnumbered `Email: ...`
// heading followed by UID metadata. Make that heading open the same inbox
// message as list-email rows, including while the response is still live.
function linkifyRawEmailReadBlocks(src) {
  const lines = String(src || '').split('\n');
  for (let i = 0; i < lines.length; i += 1) {
    const match = lines[i].match(/^(\s*Email:\s+)(?!\[)([^\n]+?)\s*$/i);
    if (!match) continue;
    let uid = '';
    for (let j = i + 1; j < Math.min(lines.length, i + 14); j += 1) {
      const uidMatch = lines[j].match(/^\s*(?:\*\*)?UID:?(?:\*\*)?\s*(\d+)\b/i);
      if (uidMatch) {
        uid = uidMatch[1];
        break;
      }
    }
    if (uid) lines[i] = `${match[1]}[${match[2]}](#email-${uid})`;
  }
  return lines.join('\n');
}

function linkifyRawCookbookLists(src) {
  return String(src || '').split('\n').map(line => {
    if (/\]\(#cookbook-/.test(line)) return line;
    const session = line.match(/^(\s*[-*]\s+)([^:\n]{2,160})(:\s+.*?\bsession:\s*)([A-Za-z0-9_.-]+)(\).*)$/i);
    if (session) {
      const [, prefix, label, middle, sessionId, suffix] = session;
      return `${prefix}[${label}](#cookbook-session-${sessionId})${middle}${sessionId}${suffix}`;
    }
    const model = line.match(/^(\s*[-*]\s+)([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)(\s+(?:—|-).*)$/);
    if (model) {
      const repo = model[2].replace('/', '~');
      return `${model[1]}[${model[2]}](#cookbook-model-${repo})${model[3]}`;
    }
    return line;
  }).join('\n');
}

// Older Ajax skill inventories were saved with plain slugs. Make those
// existing chat rows open the same Skills panel as current linked results.
function linkifyPlainSkillLists(src) {
  let inSkills = false;
  return String(src || '').split('\n').map(line => {
    if (/^Skills \(\d+\):\s*$|^Skill matches \(\d+\):\s*$/.test(line)) {
      inSkills = true;
      return line;
    }
    if (!inSkills) return line;
    if (/^\*\*(?:Published|Drafts)\*\*\s*$/.test(line) || !line.trim()) return line;
    if (/^#{1,6}\s|^[A-Za-z][^\n]*:\s*$/.test(line)) {
      inSkills = false;
      return line;
    }
    if (/\]\(#skill-/.test(line)) return line;
    const row = line.match(/^(\s*-\s+)(?:\*\*)?([A-Za-z0-9][A-Za-z0-9._-]*)(?:\*\*)?(?=\s|$)(.*)$/);
    if (!row || row[2] === '...and') return line;
    return `${row[1]}[${row[2]}](#skill-${encodeURIComponent(row[2])})${row[3]}`;
  }).join('\n');
}

function flattenLegacyNoteMoreDetails(src) {
  return String(src || '').replace(
    /<details>\s*<summary>\s*(\.\.\.and\s+\d+\s+more\s+notes?)\s*<\/summary>[\s\S]*?<\/details>/gi,
    (_match, label) => String(label || '').trim(),
  );
}

const _moreListPayloads = new Map();

// Per-page runtime provenance token stamped on mdToHtml-generated .run-code
// buttons so untrusted/injected HTML cannot invoke codeRunner.run().
const _UNTRUSTED_EMAIL_CONTAINER_SELECTOR = '.email-bubble-body, .email-reader-body, .email-bubbles';
const _CODE_RUN_PROVENANCE = (() => {
  try {
    const bytes = new Uint8Array(12);
    globalThis.crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  } catch (_) {
    return Math.random().toString(36).slice(2) + Date.now().toString(36);
  }
})();

export function isTrustedCodeRunButton(btn) {
  if (!btn || btn.tagName !== 'BUTTON' || !btn.classList?.contains('run-code')) return false;
  if (btn.getAttribute('data-code-runner-token') !== _CODE_RUN_PROVENANCE) return false;
  if (btn.closest?.(_UNTRUSTED_EMAIL_CONTAINER_SELECTOR)) return false;
  const pre = btn.closest?.('pre');
  if (!pre || btn.parentElement !== pre) return false;
  return !!pre.querySelector('code');
}

function extractMoreListPayloads(src) {
  let lastByKind = {};
  return String(src || '').replace(
    /<!--\s*ody-more-(notes|skills|memories|events|sessions):([A-Za-z0-9_-]{6,40})\s*\n([\s\S]*?)\n\s*-->/g,
    (_match, kind, id, payload) => {
      _moreListPayloads.set(`${kind}:${id}`, String(payload || '').trim());
      lastByKind[kind] = id;
      return '';
    },
  ).replace(
    /(^|\n)(\.\.\.and\s+\d+\s+more\s+notes?)\b/g,
    (match, prefix, label) => lastByKind.notes ? `${prefix}[${label}](#notes-more-${lastByKind.notes})` : match,
  ).replace(
    /(^|\n)(\.\.\.and\s+\d+\s+more\s+skills?)\b/g,
    (match, prefix, label) => lastByKind.skills ? `${prefix}[${label}](#skills-more-${lastByKind.skills})` : match,
  ).replace(
    /(^|\n)(\.\.\.and\s+\d+\s+more\s+saved\s+memories?)\.?\b/g,
    (match, prefix, label) => lastByKind.memories ? `${prefix}[${label}](#memories-more-${lastByKind.memories})` : match,
  ).replace(
    /(^|\n)(\.\.\.and\s+\d+\s+more\s+events?)\b/g,
    (match, prefix, label) => lastByKind.events ? `${prefix}[${label}](#events-more-${lastByKind.events})` : match,
  ).replace(
    /(^|\n)(\.\.\.and\s+\d+\s+more\s+(?:chats?|sessions?))\b/g,
    (match, prefix, label) => lastByKind.sessions ? `${prefix}[${label}](#sessions-more-${lastByKind.sessions})` : match,
  );
}

function moreListPayloadFromHref(href) {
  const match = String(href || '').match(/^#(notes|skills|memories|events|sessions)-more-([A-Za-z0-9_-]{6,40})$/);
  if (!match) return '';
  return _moreListPayloads.get(`${match[1]}:${match[2]}`) || '';
}

// Assistant markdown images (`![alt](url)`) render inline as a clickable
// thumbnail that opens the full-size image in a new tab. Only https URLs are
// allowed — an http URL (or anything unparseable) is downgraded to its alt
// text rather than rendered as an image. A broken image (the model can
// fabricate a URL) must never leave an empty gap, so each image is paired with
// a hidden fallback caption (alt text + URL) that _bindChatImageFallback()
// reveals when the load fails.
function imageHtml(alt, url, title) {
  const rawUrl = String(url || '').trim();
  let safeUrl = '';
  try {
    const parsed = new URL(rawUrl, window.location.origin);
    if (parsed.protocol === 'https:') safeUrl = parsed.href;
  } catch (_) {
    safeUrl = '';
  }
  if (!safeUrl) return escapeHtml(alt || rawUrl || '');
  const safeAlt = escapeHtml(alt || '');
  const safeTitle = title ? ` title="${escapeHtml(title)}"` : '';
  const displayUrl = escapeHtml(safeUrl);
  const fallbackLabel = escapeHtml(alt || 'Image');
  // The fallback caption shows the URL as readable text, but a bare
  // `https://` in that text would be caught by the later bare-URL autolink
  // pass and wrapped in a nested <a> — which then truncates this outer <a>
  // when it is extracted as an allowed-HTML block. Encode the `//` so it
  // displays as `https://` yet is invisible to the autolink regex.
  const fallbackUrl = displayUrl.replace('://', ':&#47;&#47;');
  return (
    `<a class="chat-image" href="${displayUrl}" target="_blank" rel="noopener noreferrer" title="Open image in a new tab">` +
    `<img class="chat-inline-image" src="${displayUrl}" alt="${safeAlt}"${safeTitle} loading="lazy" decoding="async" referrerpolicy="no-referrer">` +
    `<span class="chat-image-fallback">${fallbackLabel} — ${fallbackUrl}</span>` +
    `</a>`
  );
}

// Reveal the alt-text + link fallback whenever an inline chat image fails to
// load, and hide it again if a late load succeeds. `error`/`load` on <img> do
// not bubble, so this listens in the capture phase (document → target).
function _bindChatImageFallback() {
  if (typeof document === 'undefined' || !document.addEventListener) return;
  const wrapOf = (target) => {
    if (!target || target.tagName !== 'IMG' || !target.classList || !target.classList.contains('chat-inline-image')) return null;
    return target.closest ? target.closest('a.chat-image') : null;
  };
  document.addEventListener('error', (event) => {
    const wrap = wrapOf(event && event.target);
    if (wrap) wrap.classList.add('image-broken');
  }, true);
  document.addEventListener('load', (event) => {
    const wrap = wrapOf(event && event.target);
    if (wrap) wrap.classList.remove('image-broken');
  }, true);
}
_bindChatImageFallback();

function _isModelEndpointUrl(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || ''), window.location.origin);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    const path = parsed.pathname.replace(/\/+$/, '');
    return path === '/v1';
  } catch (_) {
    return false;
  }
}

/**
 * Sanitize the raw-HTML fragments that mdToHtml deliberately preserves from
 * the source text — <details> blocks (collapsible agent output) and <a> tags
 * (emitted by the markdown link pass). Those fragments are later restored
 * verbatim into innerHTML, so without scrubbing them a model — or any content
 * routed through here — could smuggle in an `<img onerror=...>`, an
 * `<a href="javascript:...">`, an `onmouseover=` handler, etc. and execute
 * script in the authenticated page (DOM XSS).
 *
 * Parsing into a <template> is inert: assigning to template.innerHTML neither
 * fetches resources nor runs scripts, so we can walk the resulting tree,
 * drop script-capable elements, and strip event-handler attributes and
 * dangerous URL schemes before the (now safe) fragment is handed back.
 */
const _ALLOWED_HTML_BAD_TAGS = new Set([
  'SCRIPT', 'IFRAME', 'OBJECT', 'EMBED', 'LINK', 'META',
  'STYLE', 'BASE', 'FORM', 'NOSCRIPT', 'TEMPLATE',
  // Foreign-content roots. SVG/MathML have their own parser rules and are a
  // classic mutation-XSS vehicle — e.g. an SVG-namespaced <script>, whose
  // `tagName` is the lower-case 'script' and would slip a name check that
  // assumed HTML's upper-casing. They aren't needed in the <details>/<a>
  // fragments we preserve, so drop the whole subtree.
  'SVG', 'MATH',
]);
const _ALLOWED_HTML_URL_ATTRS = new Set([
  'href', 'src', 'srcset', 'xlink:href', 'action', 'formaction', 'background', 'poster',
]);

function _isDangerousUrl(value) {
  return /^(javascript|vbscript|data):/.test(compactUrlSchemeValue(value));
}

function _isDangerousSrcset(value) {
  return String(value || '').split(',').some(candidate => _isDangerousUrl(candidate));
}

const _ALLOWED_HTML_PURIFY_CONFIG = {
  RETURN_TRUSTED_TYPE: false,
  USE_PROFILES: { html: true },
  FORBID_TAGS: [
    'script', 'iframe', 'object', 'embed', 'link', 'meta',
    'style', 'base', 'form', 'noscript', 'template', 'svg', 'math',
  ],
  FORBID_ATTR: ['srcdoc'],
  ADD_ATTR: ['target', 'referrerpolicy'],
};

const _RENDERED_MARKDOWN_BAD_TAGS = new Set([
  'IMAGE', 'USE', 'FEIMAGE', 'FOREIGNOBJECT',
]);

const _RENDERED_MARKDOWN_PURIFY_CONFIG = {
  RETURN_TRUSTED_TYPE: false,
  USE_PROFILES: { html: true, svg: true, mathMl: true },
  FORBID_TAGS: [
    'script', 'iframe', 'object', 'embed', 'link', 'meta',
    'style', 'base', 'form', 'noscript', 'template',
    'image', 'use', 'feimage', 'foreignobject',
  ],
  FORBID_ATTR: ['srcdoc'],
  ADD_ATTR: ['target', 'referrerpolicy'],
};

let _purifyHooksInstalled = false;
function _ensurePurifyHooks() {
  if (_purifyHooksInstalled || !DOMPurify || typeof DOMPurify.addHook !== 'function') return;
  _purifyHooksInstalled = true;
  DOMPurify.addHook('uponSanitizeAttribute', (node, data) => {
    const attrName = String(data?.attrName || '').toLowerCase();
    if (attrName === 'referrerpolicy') {
      if (String(data.attrValue || '').trim().toLowerCase() !== 'no-referrer') {
        data.keepAttr = false;
      } else {
        data.attrValue = 'no-referrer';
      }
    } else if (attrName === 'target') {
      const tag = String(node?.tagName || '').toUpperCase();
      if (tag !== 'A' || String(data.attrValue || '').trim().toLowerCase() !== '_blank') {
        data.keepAttr = false;
      } else {
        data.attrValue = '_blank';
      }
    }
  });
}

function _randomSlotToken() {
  if (globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID().replace(/-/g, '');
  }
  if (globalThis.crypto?.getRandomValues) {
    const buf = new Uint32Array(4);
    globalThis.crypto.getRandomValues(buf);
    return Array.from(buf, n => n.toString(16).padStart(8, '0')).join('');
  }
  throw new Error('Secure random source unavailable for SVG preview slot generation');
}

function _stripHtmlTags(text) {
  const source = String(text || '');
  let out = '';
  let cursor = 0;
  while (cursor < source.length) {
    const lt = source.indexOf('<', cursor);
    if (lt < 0) {
      out += source.slice(cursor);
      break;
    }
    out += source.slice(cursor, lt);
    const gt = source.indexOf('>', lt + 1);
    if (gt < 0) break;
    cursor = gt + 1;
  }
  return out;
}

// Raw HTML kept in an answer or a note carries no styles and none of the marks
// that the page's own styles and click handlers look for, apart from those that
// this renderer writes on links and images.
const _RENDERER_CLASSES = new Set(['chat-link', 'chat-image', 'chat-inline-image', 'chat-image-fallback']);
function _isPageHook(name, value) {
  return name === 'style' || name === 'id' || name === 'name'
    || (name === 'class' && !_RENDERER_CLASSES.has(value))
    || (name.startsWith('data-') && !name.startsWith('data-md-'));
}

function _enforceSafeElementAttributes(el, note, bare = false) {
  // Never lay foreign content over the rest of the page.
  if (el.style?.position === 'fixed') el.style.removeProperty('position');
  for (const attr of Array.from(el.attributes)) {
    const name = attr.name.toLowerCase();
    if (bare && _isPageHook(name, attr.value)) {
      el.removeAttribute(attr.name);
      continue;
    }
    if (note && ((note.images && _isNoteFetch(name, attr.value))
      || (NOTE_LINK_ATTRS.has(name) && !noteLinkAllowed(attr.value)))) {
      el.removeAttribute(attr.name);
      continue;
    }
    // Drop every inline event handler (onerror, onclick, onmouseover, ...)
    // and srcdoc (a frame-less script vector).
    if (name.startsWith('on') || name === 'srcdoc') {
      el.removeAttribute(attr.name);
      continue;
    }
    if (name === 'referrerpolicy') {
      if (attr.value.trim().toLowerCase() !== 'no-referrer') {
        el.removeAttribute(attr.name);
      } else if (attr.value !== 'no-referrer') {
        el.setAttribute('referrerpolicy', 'no-referrer');
      }
      continue;
    }
    if (name === 'target') {
      if (el.tagName.toUpperCase() !== 'A' || attr.value.trim().toLowerCase() !== '_blank') {
        el.removeAttribute(attr.name);
      } else {
        if (attr.value !== '_blank') el.setAttribute('target', '_blank');
        const relTokens = new Set(String(el.getAttribute('rel') || '').toLowerCase().split(/\s+/).filter(Boolean));
        const hadOpener = relTokens.delete('opener');
        if (hadOpener || !relTokens.has('noopener') || !relTokens.has('noreferrer')) {
          relTokens.add('noopener');
          relTokens.add('noreferrer');
          el.setAttribute('rel', Array.from(relTokens).join(' '));
        }
      }
      continue;
    }
    if (name === 'style') {
      const value = compactUrlSchemeValue(attr.value);
      if (/javascript:|vbscript:|data:|expression\(/.test(value)) {
        el.removeAttribute(attr.name);
      }
      continue;
    }
    // Neutralize javascript:/vbscript:/data: in URL-bearing attributes.
    // Strip control/space chars first so e.g. "java\tscript:" can't slip by.
    if (_ALLOWED_HTML_URL_ATTRS.has(name)) {
      if (name === 'srcset' ? _isDangerousSrcset(attr.value) : _isDangerousUrl(attr.value)) {
        el.removeAttribute(attr.name);
      }
    }
  }
}

function _cleanAllowedHtmlOnce(htmlString, note, bare) {
  if (!DOMPurify || !DOMPurify.isSupported || typeof DOMPurify.sanitize !== 'function' || typeof DOMParser !== 'function') {
    return escapeHtml(String(htmlString || ''));
  }
  _ensurePurifyHooks();
  // DOMPurify owns the untrusted parsing boundary. The project-specific pass
  // below further restricts elements, event handlers, note rules, and URL attributes.
  const purified = DOMPurify.sanitize(String(htmlString || ''), _ALLOWED_HTML_PURIFY_CONFIG);
  const parsed = new DOMParser().parseFromString(purified, 'text/html');
  for (const el of Array.from(parsed.body.querySelectorAll('*'))) {
    // Upper-case the tag for comparison: HTML tagNames are upper-case, but
    // SVG/MathML elements preserve their original (lower/camel) case, so a
    // raw `Set.has(el.tagName)` would miss e.g. a namespaced <script>.
    if (_ALLOWED_HTML_BAD_TAGS.has(el.tagName.toUpperCase())) {
      el.remove();
      continue;
    }
    _enforceSafeElementAttributes(el, note, bare);
  }
  return parsed.body.innerHTML;
}

export function sanitizeAllowedHtml(html) {
  return _sanitizeAllowedHtmlTo(html, null);
}

export function replaceWithSanitizedHtml(element, html) {
  if (typeof DOMParser !== 'function') {
    element.textContent = String(html == null ? '' : html);
    return;
  }
  const parsed = new DOMParser().parseFromString(sanitizeAllowedHtml(html), 'text/html');
  const nodes = Array.from(parsed.body.childNodes, node => document.importNode(node, true));
  element.replaceChildren(...nodes);
}

export function replaceWithRenderedMarkdown(element, renderedHtml) {
  const raw = String(renderedHtml == null ? '' : renderedHtml);
  if (!DOMPurify || !DOMPurify.isSupported || typeof DOMPurify.sanitize !== 'function' || typeof DOMParser !== 'function') {
    element.textContent = raw;
    return;
  }
  _ensurePurifyHooks();
  const purified = DOMPurify.sanitize(raw, _RENDERED_MARKDOWN_PURIFY_CONFIG);
  const parsed = new DOMParser().parseFromString(purified, 'text/html');
  for (const el of Array.from(parsed.body.querySelectorAll('*'))) {
    const tag = el.tagName.toUpperCase();
    if ((_ALLOWED_HTML_BAD_TAGS.has(tag) && tag !== 'SVG' && tag !== 'MATH') || _RENDERED_MARKDOWN_BAD_TAGS.has(tag)) {
      el.remove();
      continue;
    }
    _enforceSafeElementAttributes(el, null);
  }
  const nodes = Array.from(parsed.body.childNodes, node => document.importNode(node, true));
  element.replaceChildren(...nodes);
}

export function replaceWithProcessedMarkdown(element, rawMarkdown) {
  const source = String(rawMarkdown == null ? '' : rawMarkdown);
  if (!DOMPurify || !DOMPurify.isSupported || typeof DOMPurify.sanitize !== 'function' || typeof DOMParser !== 'function') {
    element.textContent = source;
    return;
  }
  const svgVisualSlots = new Map();
  const svgVisualSlotNonce = _randomSlotToken();
  const renderedHtml = processWithThinking(source, {
    _svgVisualSlots: svgVisualSlots,
    _svgVisualSlotNonce: svgVisualSlotNonce,
  });
  replaceWithRenderedMarkdown(element, renderedHtml);
  if (svgVisualSlots.size === 0) return;
  for (const placeholder of Array.from(element.querySelectorAll('[data-svg-visual-slot]'))) {
    if (placeholder.tagName.toUpperCase() !== 'DIV' || placeholder.attributes.length !== 1 || placeholder.childNodes.length !== 0) {
      continue;
    }
    const slotId = placeholder.getAttribute('data-svg-visual-slot');
    if (!slotId || !svgVisualSlots.has(slotId)) continue;
    const svgSource = svgVisualSlots.get(slotId);
    svgVisualSlots.delete(slotId);
    placeholder.replaceWith(_createSvgSandboxFigure(svgSource));
  }
}

// `note` is mdToHtml's notes mode: link targets must pass noteLinkAllowed,
// and with `note.images` nothing may fetch from another origin (see
// _isNoteFetch).
function _sanitizeAllowedHtmlTo(html, note, bare = false) {
  const raw = String(html == null ? '' : html);
  // Non-browser context (e.g. a future SSR/Node import): fail closed by
  // escaping rather than trusting the markup.
  if (typeof document === 'undefined' || typeof DOMParser !== 'function') return escapeHtml(raw);

  // Sanitize to a fixpoint. Re-parsing the serialized output can mutate the
  // tree (the basis of mutation-XSS), so re-clean until it stops changing.
  let out = raw;
  for (let i = 0; i < 4; i++) {
    const next = _cleanAllowedHtmlOnce(out, note, bare);
    if (next === out) break;
    out = next;
  }
  return out;
}

/**
 * Check if text has unclosed think tag
 */
export function hasUnclosedThinkTag(text) {
  text = normalizeThinkingMarkup(text || '');
  const openCount =
    (text.match(/<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>/gi) || []).length
    + (text.match(/<\|channel>thought/gi) || []).length;
  const closeCount =
    (text.match(/<\/(?:think(?:ing)?|thought)>/gi) || []).length
    + (text.match(/<channel\|>/gi) || []).length;
  return openCount > closeCount;
}

export function startsWithReasoningPrefix(text) {
  // Only explicit reasoning/planning markers count here. Conversational
  // answer openers ("I'll …", "I will …", "I can …", "I am going …") are how
  // normal replies often begin; treating them as untagged reasoning hid a
  // complete saved answer (e.g. "I'll open Google Maps …") inside the
  // collapsed thinking drawer.
  return /^\s*(?:thinking(?:\s+process)?\s*:|the user |user wants|we need |i need |i should |let me (?:think|look|see|check|read|review|analyze|parse|figure|draft|write)|they are |the question )/i.test(text || '');
}

export function normalizeThinkingMarkup(text) {
  if (!text) return text;
  let normalized = text;
  // MiniMax M-series can emit namespaced reasoning tags like
  // <mm:think>...</mm:think>. Normalize them into the shared thinking parser.
  normalized = normalized.replace(/<mm:think(\s+[^>]*)?>/gi, (_m, attrs = '') => `<think${attrs || ''}>`);
  normalized = normalized.replace(/<\/mm:think>/gi, '</think>');
  normalized = normalized.replace(/<thought(\s+[^>]*)?>/gi, (_m, attrs = '') => `<think${attrs || ''}>`);
  normalized = normalized.replace(/<\/thought>/gi, '</think>');
  normalized = normalized.replace(/<\|channel>thought\s*\n?([\s\S]*?)<channel\|>\s*/gi, (_m, content = '') => {
    const thought = String(content || '').trim();
    return thought ? `<think>${thought}</think>\n` : '';
  });
  normalized = normalized.replace(/<\|channel>response\s*\n?([\s\S]*?)<channel\|>/gi, (_m, content = '') => content || '');
  normalized = normalized.replace(/<\|channel>response\s*\n?/gi, '');
  normalized = normalized.replace(/<channel\|>/gi, '');
  return normalized;
}

function normalizePlainThinking(text) {
  if (!text) return text;
  text = normalizeThinkingMarkup(text);
  if (/<think/i.test(text)) return text;

  const trimmed = text.trimStart();
  if (!startsWithReasoningPrefix(trimmed)) return text;

  const replyStarts = [
    'Hey', 'Hi ', 'Hi!', 'Hello', 'Sure', 'Yes', 'No ', 'No,', 'Yo', 'OK',
    'Here', 'Absolutely', 'Of course', 'Great', 'Alright', 'Thanks', 'Welcome',
    'Good ', "I'm happy", "I'd be"
  ];
  const prefixRegex = /^(thinking(?:\s+process)?\s*:)\s*/i;
  const escapedReplyStarts = replyStarts.map((value) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  const boundaryRegex = new RegExp(
    `^([\\s\\S]*?)(\\n\\n(?=${escapedReplyStarts.join('|')}|I |What|Let|This |As ))[\\s\\S]*$`,
    'i'
  );
  const boundaryMatch = boundaryRegex.exec(trimmed);

  if (boundaryMatch) {
    const thinkBlock = boundaryMatch[1].replace(prefixRegex, '').trim();
    const reply = trimmed.slice(boundaryMatch[1].length).trimStart();
    if (thinkBlock && reply) return `<think>${thinkBlock}</think>\n\n${reply}`;
  }

  const lines = trimmed.split('\n');
  for (let index = 1; index < lines.length; index += 1) {
    const line = lines[index].trim();
    if (!line) continue;
    if (replyStarts.some((prefix) => line.startsWith(prefix))) {
      const thinkBlock = lines.slice(0, index).join('\n').replace(prefixRegex, '').trim();
      const reply = lines.slice(index).join('\n').trim();
      if (thinkBlock && reply) return `<think>${thinkBlock}</think>\n${reply}`;
    }
  }

  const withoutPrefix = trimmed.replace(prefixRegex, '');
  for (const prefix of replyStarts) {
    const rx = new RegExp(`[.!?]\\s*(${prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')})`);
    const match = rx.exec(withoutPrefix);
    if (match && match.index > 20) {
      const thinkBlock = withoutPrefix.slice(0, match.index + 1).trim();
      const reply = withoutPrefix.slice(match.index + 1).trim();
      if (thinkBlock && reply) return `<think>${thinkBlock}</think>\n${reply}`;
    }
  }

  if (startsWithReasoningPrefix(trimmed)) {
    const thinkBlock = withoutPrefix.trim();
    if (thinkBlock) return `<think>${thinkBlock}</think>`;
  }

  return text;
}

/**
 * Extract all complete thinking blocks and remaining content
 */
export function extractThinkingBlocks(text) {
  // Handle malformed patterns: <think></think>\n...actual thinking...\n</think>
  // Some models emit an empty <think></think> then put thinking text outside,
  // closed by a second orphaned </think>.
  let normalized = normalizePlainThinking(text);
  // Collapse <think>short</think>...real thinking...</think> into one block
  // Models sometimes emit a trivial first block then continue thinking outside tags
  normalized = normalized.replace(/<think(?:ing)?(?:\s+[^>]*)?>.{0,30}<\/think(?:ing)?>\s*([\s\S]*?)<\/think(?:ing)?>/gi, (m, content) => {
    return '<think>' + content.trim() + '</think>';
  });

  // Merge consecutive <think> blocks (some models split thinking across multiple tags)
  normalized = normalized.replace(/<\/think(?:ing)?>\s*<think(?:ing)?(?:\s+[^>]*)?>/gi, '\n\n');

  // Extract thinking time attribute if present
  const timeMatch = normalized.match(/<think(?:ing)?\s+time="([\d.]+)"/i);
  const thinkingTime = timeMatch ? timeMatch[1] : null;
  // Strip time attribute for content extraction
  normalized = normalized.replace(/<think(?:ing)?\s+time="[\d.]+"/gi, '<think');

  const thinkRegex = /<think(?:ing)?(?:\s+[^>]*)?>([\s\S]*?)<\/think(?:ing)?>/gi;
  const thinkingBlocks = [];
  let match;

  // Extract all complete thinking blocks
  while ((match = thinkRegex.exec(normalized)) !== null) {
    const content = match[1].trim();
    if (content) thinkingBlocks.push(content);
  }

  // Remove all complete <think>/<thinking> blocks
  let cleanContent = normalized.replace(thinkRegex, '');

  // If there's an unclosed tag, decide between two cases:
  // (a) Stray opener at the very start with no real reply before it — typical
  //     of quantized models (MiniMax-AWQ) that emit a literal `<think>` token
  //     at the start of every reply without ever closing it. Strip just the
  //     opener and keep the body as the reply, otherwise the bubble looks
  //     blank on reload (the body was being treated as collapsed thinking).
  // (b) Cut-off mid-generation — there's already real reply text before the
  //     opener. Drop from the tag onward as before (it's truncated thinking).
  if (hasUnclosedThinkTag(normalized)) {
    const gemmaThoughtStart = cleanContent.search(/<\|channel>thought/i);
    if (gemmaThoughtStart >= 0) {
      const leakedThought = cleanContent
        .slice(gemmaThoughtStart)
        .replace(/^<\|channel>thought\s*\n?/i, '')
        .trim();
      if (gemmaThoughtStart === 0 && leakedThought) thinkingBlocks.push(leakedThought);
      cleanContent = cleanContent.slice(0, gemmaThoughtStart);
    } else {
      const strayOpener = cleanContent.match(/^\s*<think(?:ing)?(?:\s+[^>]*)?>([\s\S]*)$/i);
      if (strayOpener) {
        cleanContent = strayOpener[1];
      } else {
        cleanContent = cleanContent.replace(/<think(?:ing)?(?:\s+[^>]*)?>[\s\S]*$/gi, '');
      }
    }
  }

  // Handle orphaned </think> with no opening tag — text before it is leaked thinking
  const orphanMatch = cleanContent.match(/^([\s\S]+?)<\/think(?:ing)?>/i);
  if (orphanMatch && orphanMatch[1].trim()) {
    thinkingBlocks.push(orphanMatch[1].trim());
    cleanContent = cleanContent.slice(orphanMatch[0].length);
  }

  // Strip any remaining orphaned closing tags
  cleanContent = cleanContent.replace(/<\/think(?:ing)?>/gi, '');

  // Merge all thinking blocks into one — no reason to show multiple dropdowns
  const mergedBlocks = thinkingBlocks.length > 1
    ? [thinkingBlocks.join('\n\n')]
    : thinkingBlocks;

  return {
    thinkingBlocks: mergedBlocks,
    content: cleanContent.trim(),
    thinkingTime,
  };
}

/**
 * Create a collapsible thinking section
 */
function createThinkingSection(thinkingContent, index = 0, thinkingTime = null, mdOpts = null) {
  const id = `thinking-${Date.now()}-${index}`;
  const timeHtml = thinkingTime ? `<span style="font-size:11px;opacity:0.4;font-variant-numeric:tabular-nums;">${thinkingTime}s</span>` : '';
  return `
    <div class="thinking-section">
      <div class="thinking-header" data-thinking-id="${id}">
        <div class="thinking-header-left">
          <span>View thinking process</span>
        </div>
        <div style="display:flex;align-items:center;gap:6px;">
          ${timeHtml}
          <span class="thinking-toggle" id="${id}-toggle"></span>
        </div>
      </div>
      <div class="thinking-content" id="${id}">
        <div class="thinking-content-inner">
          ${mdToHtml(thinkingContent, mdOpts)}
        </div>
      </div>
    </div>
  `;
}

function createTaskCompletedMarker() {
  return `
    <div class="task-completed-marker" role="status" aria-label="Task completed">
      <span class="task-completed-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
      </span>
      <span>Task completed</span>
    </div>
  `;
}

/**
 * Process text and render with thinking sections
 */
// ── Emoji → monochrome SVG (OpenMoji-black via same-origin /api/emoji proxy) ──
// Replace colorful system/Twemoji emoji with single-color line icons tinted to
// the surrounding text color (project rule: never colorful emoji). Operates on
// rendered HTML: only touches text outside tags and skips <code>/<pre>.
const _EMOJI_RE = /\p{Extended_Pictographic}/u;
const _emojiSeg = (typeof Intl !== 'undefined' && Intl.Segmenter)
  ? new Intl.Segmenter(undefined, { granularity: 'grapheme' }) : null;

function _emojiCodepoints(emoji) {
  // Twemoji filename rule: strip U+FE0F unless the sequence has a ZWJ (U+200D).
  const s = emoji.indexOf('‍') >= 0 ? emoji : emoji.replace(/️/g, '');
  const cps = [];
  for (const ch of s) { const c = ch.codePointAt(0); if (c) cps.push(c.toString(16)); }
  return cps.join('-');
}
function _emojiImg(emoji) {
  const code = _emojiCodepoints(emoji);
  if (!code) return emoji;
  // Monochrome line icon: the OpenMoji black SVG is used as a CSS mask filled
  // with the surrounding text color (currentColor), so emoji render as a single
  // theme-tinted line glyph — never colorful (project rule). If the proxy can't
  // supply the glyph it returns a transparent SVG, so the mask shows nothing.
  return `<span class="emoji" role="img" aria-label="${emoji}" style="--em:url('/api/emoji/${code}.svg')"></span>`;
}
function _svgifyText(text) {
  if (!_emojiSeg) return text;
  let out = '';
  for (const { segment } of _emojiSeg.segment(text)) {
    out += _EMOJI_RE.test(segment) ? _emojiImg(segment) : segment;
  }
  return out;
}
/** When "Text-only Emojis" is on, keep Unicode in HTML so deEmojify() can strip them. */
function _useSvgEmoji() {
  return typeof document === 'undefined' || !document.body?.classList.contains('text-emojis');
}

// `opts.shortcodes` (default true) controls the issue-#345 `:name:` → emoji
// expansion. Chat passes it through as true; document/email body renderers pass
// false so author-typed `:shortcode:` text stays literal (see mdToHtml callers).
// The Unicode-emoji → monochrome-SVG pass always runs regardless, so a real 😀
// in a document still renders as the themed line icon as it always has.
export function svgifyEmoji(html, opts) {
  if (!_useSvgEmoji() || !html) return html;
  const allowShortcodes = !opts || opts.shortcodes !== false;
  // Two reasons to walk the HTML: real Unicode emoji to turn into SVG icons,
  // or `:shortcode:` text the model emitted instead of an emoji (issue #345).
  const hasUnicode = _EMOJI_RE.test(html);
  const hasShortcode = allowShortcodes && hasEmojiShortcode(html);
  if (!hasUnicode && !hasShortcode) return html;
  const parts = html.split(/(<[^>]*>)/);   // odd indices = tags
  let codeDepth = 0;
  for (let i = 0; i < parts.length; i++) {
    if (i % 2 === 1) {
      const t = parts[i].toLowerCase();
      if (/^<(pre|code)[\s>]/.test(t)) codeDepth++;
      else if (/^<\/(pre|code)\s*>/.test(t)) codeDepth = Math.max(0, codeDepth - 1);
      continue;
    }
    if (codeDepth !== 0) continue;
    let seg = parts[i];
    // Expand shortcodes to Unicode first, then both they and any pre-existing
    // Unicode emoji get rendered as the same monochrome line icons below.
    if (hasShortcode) seg = replaceEmojiShortcodes(seg);
    if (_EMOJI_RE.test(seg)) seg = _svgifyText(seg);
    parts[i] = seg;
  }
  return parts.join('');
}
/**
 * Generic collapsible section that reuses the thinking-dropdown styling and its
 * delegated toggle (any `.thinking-header[data-thinking-id]`). The label drives
 * the "View <label>" / "Hide <label>" text via data-label. Used e.g. for the
 * vision-model image description on a user's photo message.
 */
export function createCollapsible(contentMarkdown, label = 'details', expanded = false) {
  const id = `collapse-${Date.now()}-${Math.floor(Math.random() * 1e6)}`;
  const safeLabel = escapeHtml(label);
  const stateClass = expanded ? ' expanded' : '';
  const stateLabel = expanded ? `Hide ${safeLabel}` : `View ${safeLabel}`;
  return `
    <div class="thinking-section">
      <div class="thinking-header" data-thinking-id="${id}">
        <div class="thinking-header-left"><span data-label="${safeLabel}">${stateLabel}</span></div>
        <div style="display:flex;align-items:center;gap:6px;"><span class="thinking-toggle${stateClass}" id="${id}-toggle"></span></div>
      </div>
      <div class="thinking-content${stateClass}" id="${id}"><div class="thinking-content-inner">${mdToHtml(contentMarkdown)}</div></div>
    </div>`;
}

export function processWithThinking(text, mdOpts = null) {
  const { thinkingBlocks, content, thinkingTime } = extractThinkingBlocks(text);

  let html = '';
  let visibleContent = content || '';
  const doneOnly = /^\s*\[DONE\]\s*$/i.test(visibleContent);
  const hadTrailingDone = !doneOnly && /(?:^|\n)\s*\[DONE\]\s*$/i.test(visibleContent);

  // Add thinking sections (collapsed by default)
  thinkingBlocks.forEach((block, index) => {
    html += createThinkingSection(block, index, thinkingTime, mdOpts);
  });

  // Add the actual content
  if (doneOnly) {
    html += createTaskCompletedMarker();
  } else {
    if (hadTrailingDone) visibleContent = visibleContent.replace(/\n?\s*\[DONE\]\s*$/i, '').trimEnd();
    if (visibleContent) html += mdToHtml(visibleContent, mdOpts);
    if (hadTrailingDone) html += createTaskCompletedMarker();
  }

  return _useSvgEmoji() ? svgifyEmoji(html) : html;
}

/**
 * Convert markdown to HTML
 */
function svgThemeCss() {
  const defaults = {
    '--bg': '#282c34',
    '--panel': '#111111',
    '--fg': '#9cdef2',
    '--border': '#355a66',
    '--accent': '#e06c75',
    '--muted': '#888888',
    '--success': '#4caf50',
    '--warning': '#f0ad4e',
  };
  const sources = {
    '--bg': ['--bg'],
    '--panel': ['--panel'],
    '--fg': ['--fg'],
    '--border': ['--border'],
    '--accent': ['--accent', '--red'],
    '--muted': ['--color-muted', '--color-muted-alt'],
    '--success': ['--color-success', '--green'],
    '--warning': ['--color-warning', '--warn'],
  };
  let computed = null;
  if (typeof document !== 'undefined' && document.documentElement && typeof getComputedStyle === 'function') {
    computed = getComputedStyle(document.documentElement);
  }
  const safeColor = (value, fallback) => {
    const candidate = String(value || '').trim();
    if (!candidate || candidate.length > 120 || /[<>{};"']/.test(candidate)) return fallback;
    if (typeof CSS !== 'undefined' && CSS.supports && !CSS.supports('color', candidate)) return fallback;
    return candidate;
  };
  return Object.entries(sources).map(([target, names]) => {
    const resolved = computed
      ? names.map(name => computed.getPropertyValue(name)).find(value => String(value || '').trim())
      : '';
    return `${target}:${safeColor(resolved, defaults[target])}`;
  }).join(';');
}

function renderSvgSandbox(source) {
  const { ratio, title, srcdoc } = _buildSvgSandboxSpec(source);
  return `<figure class="chat-svg-visual"><iframe class="chat-svg-preview" sandbox="" referrerpolicy="no-referrer" loading="lazy" title="${escapeHtml(title)}" style="aspect-ratio:${ratio}" srcdoc="${escapeHtml(srcdoc)}"></iframe></figure>`;
}

function _buildSvgSandboxSpec(source) {
  const cleaned = String(source || '').trim();
  const viewBox = cleaned.match(/\bviewBox\s*=\s*["']\s*[-+\d.]+\s+[-+\d.]+\s+([-+\d.]+)\s+([-+\d.]+)\s*["']/i);
  const width = viewBox ? Number(viewBox[1]) : 16;
  const height = viewBox ? Number(viewBox[2]) : 9;
  const ratio = Number.isFinite(width / height) && width > 0 && height > 0
    ? Math.max(0.5, Math.min(3, width / height)) : (16 / 9);
  // Extract only a strict text-only SVG title. Do not reparse model output as DOM.
  // Nested or malformed title markup falls back to the generic accessible label.
  const decodeSvgTitleEntities = value => String(value || '').replace(
    /&(?:#([0-9]+)|#x([0-9a-f]+)|(amp|lt|gt|quot|apos));/gi,
    (entity, decimal, hex, named) => {
      if (named) {
        return { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" }[named.toLowerCase()];
      }
      const codePoint = Number.parseInt(decimal || hex, decimal ? 10 : 16);
      if (
        !Number.isInteger(codePoint)
        || codePoint < 0
        || codePoint > 0x10ffff
        || (codePoint >= 0xd800 && codePoint <= 0xdfff)
      ) {
        return '\uFFFD';
      }
      return String.fromCodePoint(codePoint);
    },
  );

  const titleMatch = /<title(?:\s[^<>]*)?>([^<>]*)<\/title\s*>/i.exec(cleaned);
  const extractedTitle = titleMatch
    ? decodeSvgTitleEntities(titleMatch[1]).trim()
    : '';
  const title = extractedTitle || 'Visual explanation';
  const csp = "default-src 'none'; img-src 'none'; media-src 'none'; font-src 'none'; style-src 'unsafe-inline'";
  const srcdoc = `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="${csp}"><style>:root{${svgThemeCss()}}html,body{margin:0;min-height:100%;background:var(--bg);color:var(--fg);overflow:hidden}body{display:grid;place-items:center}svg{display:block;width:100%;height:100%;max-width:100%;background:var(--bg);color:var(--fg)}</style></head><body>${cleaned}</body></html>`;
  return { ratio, title, srcdoc };
}

function _createSvgSandboxFigure(source) {
  const { ratio, title, srcdoc } = _buildSvgSandboxSpec(source);
  const figure = document.createElement('figure');
  figure.className = 'chat-svg-visual';
  const iframe = document.createElement('iframe');
  iframe.className = 'chat-svg-preview';
  iframe.setAttribute('sandbox', '');
  iframe.setAttribute('referrerpolicy', 'no-referrer');
  iframe.setAttribute('loading', 'lazy');
  iframe.title = title;
  iframe.style.aspectRatio = String(ratio);
  iframe.srcdoc = srcdoc;
  figure.appendChild(iframe);
  return figure;
}

function replaceRawSvgBlocks(source, makePlaceholder) {
  const input = String(source || '');
  const lower = input.toLowerCase();
  let cursor = 0;
  let output = '';

  const isTagBoundary = index => index >= lower.length || /[\s/>]/.test(lower[index]);
  while (cursor < input.length) {
    let start = lower.indexOf('<svg', cursor);
    while (start !== -1 && !isTagBoundary(start + 4)) {
      start = lower.indexOf('<svg', start + 4);
    }
    if (start === -1) {
      output += input.slice(cursor);
      break;
    }

    let depth = 1;
    let scan = start + 4;
    let end = -1;
    while (depth > 0) {
      let nextOpen = lower.indexOf('<svg', scan);
      while (nextOpen !== -1 && !isTagBoundary(nextOpen + 4)) {
        nextOpen = lower.indexOf('<svg', nextOpen + 4);
      }
      const nextClose = lower.indexOf('</svg', scan);
      if (nextClose === -1) break;
      if (nextOpen !== -1 && nextOpen < nextClose) {
        depth += 1;
        scan = nextOpen + 4;
        continue;
      }
      const closeBoundary = nextClose + 5;
      if (!isTagBoundary(closeBoundary)) {
        scan = closeBoundary;
        continue;
      }
      const closeEnd = lower.indexOf('>', closeBoundary);
      if (closeEnd === -1) break;
      depth -= 1;
      scan = closeEnd + 1;
      if (depth === 0) end = scan;
    }

    if (end === -1) {
      output += input.slice(cursor, start + 4);
      cursor = start + 4;
      continue;
    }
    output += input.slice(cursor, start);
    output += makePlaceholder(input.slice(start, end));
    cursor = end;
  }
  return output;
}

// Fenced code for documents (opts.commonmark): a line-based scanner. A fence opens on
// a line indented up to three spaces and closes on a line holding only a fence at
// least as long, and an unclosed fence runs to the end. Chat keeps its historical
// ``` regex, which tolerates a fence indented under a list step, inside a quote, or
// followed by text on its closing line.
function replaceFencedBlocks(source, render) {
  const lines = source.split('\n');
  const output = [];
  for (let index = 0; index < lines.length; index++) {
    const opening = lines[index].match(/^[ ]{0,3}(`{3,}|~{3,})([^\n]*)$/);
    if (!opening || (opening[1][0] === '`' && opening[2].includes('`'))) {
      output.push(lines[index]);
      continue;
    }
    const marker = opening[1];
    const code = [];
    while (++index < lines.length) {
      const closing = lines[index].match(/^[ ]{0,3}(`{3,}|~{3,})[ \t]*\r?$/);
      if (closing && closing[1][0] === marker[0] && closing[1].length >= marker.length) break;
      code.push(lines[index]);
    }
    const lang = opening[2].trim().match(/^[a-zA-Z0-9_-]+/)?.[0] || '';
    // The content keeps its final line break when the fence was closed.
    output.push(render(lang, code.join('\n') + (index < lines.length ? '\n' : '')));
  }
  return output.join('\n');
}

// CommonMark backslash escapes and code spans for documents (opts.commonmark).
// Both are resolved in one left-to-right pass so an escaped backtick cannot open a
// span and a backslash inside a span stays literal. An escaped ASCII punctuation
// character becomes an inert token that no later pass treats as syntax; the token
// is replaced by the literal character once rendering is finished. Chat keeps its
// historical behavior, where `\(`, `\[` and `\.` are left for math and plain text.
function extractCodeSpansAndEscapes(source, makeCodeSpan, escapeToken) {
  let out = '';
  let index = 0;
  while (index < source.length) {
    const char = source[index];
    if (char === '\\' && index + 1 < source.length && /[!-\/:-@\[-`{-~]/.test(source[index + 1])) {
      out += escapeToken(source[index + 1]);
      index += 2;
      continue;
    }
    if (char === '`') {
      let run = 1;
      while (source[index + run] === '`') run++;
      let close = -1;
      for (let probe = index + run; probe < source.length;) {
        if (source[probe] !== '`') { probe++; continue; }
        let length = 1;
        while (source[probe + length] === '`') length++;
        if (length === run) { close = probe; break; }
        probe += length;
      }
      const code = close === -1 ? '' : source.slice(index + run, close);
      // A span never crosses a blank line, and an empty one is not a span.
      if (close !== -1 && code !== '' && !/\n[ \t]*\n/.test(code)) {
        out += makeCodeSpan(code);
        index = close + run;
        continue;
      }
      out += source.slice(index, index + run);
      index += run;
      continue;
    }
    out += char;
    index++;
  }
  return out;
}

// Notes render task lines as interactive checkboxes (`opts.tasks ===
// 'interactive'`). Which lines are tasks, and their 0-based index, must match
// core/notes_markdown.py and features/notes/domain/markdownTasks.js exactly:
// the index is what the toggle endpoint flips. So before any other pass, the
// note source is walked with those fence rules, every fenced block becomes a
// code placeholder, and every task line is stamped with its index. Pinned by
// tests/fixtures/notes_task_vectors.json.
const NOTE_TASK_RE = /^([ \t]*)([-*+])[ \t]+\[([ xX])\][ \t]?([^\n]*)$/;
// `[^\n]*`, not `.*`: a lone CR or U+2028 on the opener line must not stop it
// being a fence, or the boxes after it would be numbered differently here.
const NOTE_FENCE_RE = /^[ \t]*(`{3,}|~{3,})([^\n]*)$/;
const NOTE_TASK_TOKEN_RE = /^___MD_TASK_(\d+)_(\d+)___ ?/;
// MAX_INDENT in features/notes/domain/markdownTasks.js. This legacy module is
// loaded on its own by tests and other pages, so it keeps a copy; the shared
// task vectors and notesMarkdownSerializer.test.mjs pin the two together.
const NOTE_MAX_TASK_INDENT = 3;

function _noteTaskIndent(ws) {
  let width = 0;
  for (const ch of ws) width += ch === '\t' ? 2 : 1;
  return Math.min(NOTE_MAX_TASK_INDENT, Math.floor(width / 2));
}

// A fence inside a quote, in the notes dialect: every line of it carries the
// quote's `> ` (a bare `>` is an empty line of code). The code is read
// without it, and the placeholder stays on a quote line. No line of such a
// fence can be a task or a fence for the task walk in core/notes_markdown.py
// or markdownTasks.js (each starts with `>`), so task numbering is unchanged.
const NOTE_QUOTE_PREFIX = '> ';
const quotedLine = raw => (raw === NOTE_QUOTE_PREFIX.trimEnd() ? '' : raw.startsWith(NOTE_QUOTE_PREFIX) ? raw.slice(NOTE_QUOTE_PREFIX.length) : null);

function prepareNoteTasks(src, renderFence, { quotes = false } = {}) {
  const out = [];
  let fence = null;
  let index = 0;
  // `raw`: the fence as written, less the quote prefix of its first line,
  // which stays in front of the placeholder.
  const emit = close => {
    const raw = [fence.open, ...fence.raw, ...(close == null ? [] : [fence.closeRaw])].join('\n');
    out.push(`${fence.quoted ? NOTE_QUOTE_PREFIX : ''}${renderFence(fence.lang, fence.body.join('\n'), { open: fence.open, close, body: fence.body, raw })}`);
    fence = null;
  };
  for (const raw of String(src).replace(/\r\n/g, '\n').split('\n')) {
    if (fence && fence.quoted) {
      const line = quotedLine(raw);
      if (line !== null) {
        const marker = NOTE_FENCE_RE.exec(line);
        if (marker && marker[1][0] === fence.char && marker[1].length >= fence.len) { fence.closeRaw = raw; emit(line); continue; }
        fence.body.push(line);
        fence.raw.push(raw);
        continue;
      }
      // The quote ended before the fence closed.
      emit(null);
    }
    const marker = NOTE_FENCE_RE.exec(raw);
    if (fence) {
      if (marker && marker[1][0] === fence.char && marker[1].length >= fence.len) {
        fence.closeRaw = raw;
        emit(raw);
      } else {
        fence.body.push(raw);
        fence.raw.push(raw);
      }
      continue;
    }
    if (marker) {
      fence = { char: marker[1][0], len: marker[1].length, lang: (/^\s*(\w+)/.exec(marker[2]) || [])[1], body: [], raw: [], open: raw, quoted: false };
      continue;
    }
    const quotedMarker = quotes && raw.startsWith(NOTE_QUOTE_PREFIX) ? NOTE_FENCE_RE.exec(raw.slice(NOTE_QUOTE_PREFIX.length)) : null;
    if (quotedMarker) {
      fence = { char: quotedMarker[1][0], len: quotedMarker[1].length, lang: (/^\s*(\w+)/.exec(quotedMarker[2]) || [])[1], body: [], raw: [], open: raw.slice(NOTE_QUOTE_PREFIX.length), quoted: true };
      continue;
    }
    const task = NOTE_TASK_RE.exec(raw);
    if (task) {
      const text = task[4].trim();
      out.push(`- [${task[3]}] ___MD_TASK_${index++}_${_noteTaskIndent(task[1])}___${text ? ' ' + text : ''}`);
      continue;
    }
    out.push(raw);
  }
  if (fence) emit(null);
  return out.join('\n');
}

// Note images (`opts.images === 'notes'`) load from this origin only: an
// upload, an image data: URL or a same-origin blob:. Anything else renders as
// a plain link, so a note an agent wrote cannot make the page fetch an
// attacker URL just by being displayed. An SVG data: URL is safe here: as an
// <img> it runs no script and loads nothing else. The one exception is an
// external image the renderer itself builds from markdown, for a viewer who
// turned external images on (see noteExternalImageSrc).
export function noteImageSrc(rawUrl) {
  const url = String(rawUrl || '').trim();
  if (/^data:image\/(?:png|jpe?g|gif|webp|svg\+xml);base64,[a-z0-9+/=]+$/i.test(url)) return url;
  try {
    if (/^blob:/i.test(url)) return new URL(url.slice(5)).origin === window.location.origin ? url : '';
    const parsed = new URL(url, window.location.origin);
    if (parsed.origin === window.location.origin
      && (parsed.pathname.startsWith('/api/upload/') || NOTE_MEDIA_PATH_RE.test(parsed.pathname))) {
      return parsed.pathname + parsed.search;
    }
  } catch (_) {
    return '';
  }
  return '';
}

// An upload written with another address of this server in front (the editor
// wrote the page's address until it stored paths, so a note keeps the one it
// was written on): the path is the upload, and it loads from here. The
// original address is never fetched.
const NOTE_UPLOAD_PATH_RE = /^\/api\/upload\/[0-9a-f]{32}(?:\.[a-z0-9]{1,16})?$/i;
function noteUploadElsewhere(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || '').trim());
    if ((parsed.protocol === 'http:' || parsed.protocol === 'https:') && !parsed.search && !parsed.hash
      && NOTE_UPLOAD_PATH_RE.test(parsed.pathname)) return parsed.pathname;
  } catch (_) {}
  return '';
}

// With "Show external images in notes" on (`opts.externalImages`, the
// viewer's own setting), a markdown image from another site renders as an
// image too. Only https: is accepted, which is also all the page CSP allows
// (`img-src ... https:`); anything else keeps the link. Only the markdown
// image pass in mdToHtml builds one, from escaped parts, and it never goes
// through the allowed-HTML sanitizer: raw HTML in a note (an <img> inside a
// <details>, say) still has every src that fails noteImageSrc stripped there,
// whatever the setting.
function noteExternalImageSrc(rawUrl) {
  const url = String(rawUrl || '').trim();
  try {
    return new URL(url).protocol === 'https:' ? url : '';
  } catch (_) {
    return '';
  }
}

// `/api/upload/<id>` is readable by the uploader only. A shared note
// (`opts.mediaNote` = its id) loads each upload through the note instead,
// `/api/notes/<note>/media/<id>`, which anyone who can read the note may
// fetch. Only the rendered src changes; the stored markdown keeps the upload
// path, and the note serializer maps it back.
const NOTE_MEDIA_PATH_RE = /^\/api\/notes\/[^/?#]+\/media\/[0-9a-f]{32}(?:\.[a-z0-9]+)?$/i;
function noteMediaSrc(src, mediaNote) {
  if (!mediaNote) return src;
  const upload = /^\/api\/upload\/([0-9a-f]{32}(?:\.[a-z0-9]+)?)$/i.exec(src);
  return upload ? `/api/notes/${encodeURIComponent(mediaNote)}/media/${upload[1]}` : src;
}

// A note image's title `w=N` is its width in percent of the note, clamped to
// 5..100; full width needs no attribute. Any other title stays a title. The
// bounds are IMAGE_WIDTH_MIN/MAX in features/notes/domain/markdownSerializer.js,
// copied here for the reason given at NOTE_MAX_TASK_INDENT. The width is
// carried by `data-w` alone, never an inline style (notes keep none, see
// _isNoteFetch); static/css/15-notes.css sizes `.md-note-image[data-w]`.
const NOTE_IMAGE_WIDTH_MIN = 5;
const NOTE_IMAGE_WIDTH_MAX = 100;
function noteImageSize(title) {
  const size = /^w=(\d{1,3})$/.exec(String(title || '').trim());
  if (!size) return title ? ` title="${escapeHtml(title)}"` : '';
  const width = Math.max(NOTE_IMAGE_WIDTH_MIN, Math.min(NOTE_IMAGE_WIDTH_MAX, Number(size[1])));
  return width === NOTE_IMAGE_WIDTH_MAX ? '' : ` data-w="${width}"`;
}

// Link schemes a note may carry: the web, mail and phone. Anything else with
// a scheme (javascript:, data:, a custom app scheme) is refused; a scheme-less
// value is a path or an anchor on this site.
const NOTE_LINK_SCHEMES = new Set(['http', 'https', 'mailto', 'tel']);
const NOTE_LINK_ATTRS = new Set(['href', 'xlink:href', 'action', 'formaction']);

/** True when a note may keep `value` as a link target (see NOTE_LINK_SCHEMES). */
export function noteLinkAllowed(value) {
  const scheme = /^([a-z][a-z0-9+.-]*):/.exec(compactUrlSchemeValue(value));
  return !scheme || NOTE_LINK_SCHEMES.has(scheme[1]);
}

// The markdown image pass is not the only way a note can name an image: raw
// <img>, <video poster>, srcset or a CSS url() inside preserved HTML (e.g. a
// <details> block) would survive the script-only checks above. For notes,
// `_sanitizeAllowedHtmlTo(html, { images: true })` strips the fetching
// attributes in the same inert template walk. Inline styles can also load
// resources, so notes keep none.
function _isNoteFetch(name, value) {
  return name === 'srcset' || name === 'poster' || name === 'background' || name === 'ping' || name === 'xlink:href'
    || name === 'style'
    || (name === 'src' && !noteImageSrc(value));
}

// The notes dialect (`opts.dialect === 'notes'`) is what the note editor
// writes back: a backslash escapes a markdown character (so `2 \* 3 \* 4`
// stays text), indented `- ` bullets nest, and an ordered list keeps the
// number it starts at. Code spans and `\[ \]` / `\( \)` math keep their
// backslashes. Chat and documents never pass it, so their output is unchanged.
//
// Inside `\[ \]` math a backslash pair is one unit, so `\\]` (an escaped
// backslash, then `]`) never closes it: the editor writes a typed `\[c\]` as
// `\\\[c\\]`, which reads back as text, not as math around `c\`.
const NOTE_DISPLAY_MATH_RE = /\\\[((?:[^\\]|\\[\s\S])*?)\\\]/g;
const NOTE_ESCAPE_RE = /((?<!`)(`+)(?!`)[\s\S]*?(?<!`)\2(?!`))|(\\\[(?:[^\\]|\\[\s\S])*?\\\]|\\\([^\n]*?\\\))|\\([\\`*~#\-+.>|$<_!\[\]:])/g;
// A code span in a note is any run of backticks closed by a run of the same
// length, so code can hold a backtick (CommonMark). Chat keeps single ticks.
const NOTE_CODE_SPAN_RE = /(?<!`)(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)/g;
// The formatting a note writes as HTML: underline, superscript, subscript,
// highlight. Only a pair opened and closed on one line is formatting.
const NOTE_HTML_MARK_RE = /<(u|sup|sub|mark)>((?:(?!<\/?\1>)[^\n])*?)<\/\1>/gi;
const NOTE_HTML_MARK_TOKEN_RE = /___MD_TAG_(\/?)(u|sup|sub|mark)___/g;
// The note editor's islands: what has no rich form (math, a diagram, a
// <details>, an SVG) shows rendered and is edited as its own source.
const ISLAND_CLASS = 'md-island';

// A finished task line in notes mode: its checkbox, then its text up to the
// end of the item (task items never nest a list, see data-indent).
const NOTE_TASK_LABEL_RE = /(<span class="md-task-box" role="checkbox" aria-checked="(?:true|false)" tabindex="0")><\/span><span class="md-task-text">([^\n]*?)<\/span><\/li>/g;

// The text a fragment of the renderer's own markup shows, as textContent
// would read it, without parsing it.
function _htmlText(html) {
  // Drop every tag with a scan (the input is this renderer's own markup, so a
  // tag always ends at its first `>`); entities are decoded after.
  let text = '';
  for (let at = 0, s = String(html); at < s.length; at++) {
    if (s[at] !== '<') { text += s[at]; continue; }
    const end = s.indexOf('>', at);
    if (end < 0) break;
    at = end;
  }
  return text
    .replace(/&(#x[0-9a-f]+|#\d+|amp|lt|gt|quot|#39|nbsp);/gi, (_m, ref) => {
      const named = { amp: '&', lt: '<', gt: '>', quot: '"', nbsp: ' ' }[ref.toLowerCase()];
      if (named) return named;
      const code = ref[1] === 'x' || ref[1] === 'X' ? parseInt(ref.slice(2), 16) : parseInt(ref.slice(1), 10);
      return code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : '';
    })
    .replace(/\s+/g, ' ')
    .trim();
}

// `opts.sourceMap` (the note editor, with the notes dialect) stamps what an
// edit cannot read back from the rendering onto the elements: a link's target
// as written, a fence's opener and closer, a table's alignment, and the source
// of each island. Cards and chat never pass it.
export function mdToHtml(src, opts) {
  const interactiveTasks = !!opts && opts.tasks === 'interactive';
  const notesImages = !!opts && opts.images === 'notes';
  const notesDialect = !!opts && opts.dialect === 'notes';
  const sourceMap = notesDialect && !!opts.sourceMap;
  // What each placeholder stood for in the source, so a stamp is the markdown
  // as written and never carries a placeholder (a restore pass would fill the
  // first occurrence of one, in an attribute, instead of its own).
  const rawInlineCode = [];
  const rawAllowedHtml = [];
  // A fenced block's source, by placeholder (`___CODE_BLOCK_0___`): an island
  // holding a fence (a <details>) is written back with the fence, not its HTML.
  const rawFences = new Map();
  const rawSource = (text, afterEscape = false) => {
    let out = String(text);
    for (let i = 0; i < 4 && /___(?:MD_ESC|INLINE_CODE|ALLOWED_HTML|MD_TAG|CODE_BLOCK|MERMAID_BLOCK|SVG_BLOCK)_/.test(out); i++) {
      out = out
        .replace(/___(?:CODE|MERMAID|SVG)_BLOCK_\d+___/g, m => rawFences.get(m) ?? m)
        .replace(/___INLINE_CODE_(\d+)___/g, (_m, n) => rawInlineCode[Number(n)] ?? '')
        .replace(/___ALLOWED_HTML_(\d+)___/g, (_m, n) => rawAllowedHtml[Number(n)] ?? '')
        .replace(/___MD_ESC_(\d+)___/g, (_m, n) => `\\${escapedChars[Number(n)]}`)
        .replace(NOTE_HTML_MARK_TOKEN_RE, (_m, close, tag) => `<${close}${tag}>`);
    }
    if (afterEscape) out = out.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
    return out;
  };
  const island = (raw, inner, block = false) => {
    const tag = block ? 'div' : 'span';
    return `<${tag} class="${ISLAND_CLASS}" contenteditable="false" data-md-src="${escapeHtml(raw)}">${inner}</${tag}>`;
  };
  const mediaNote = notesImages && opts.mediaNote ? String(opts.mediaNote) : '';
  // External images render only for a viewer who turned them on.
  const externalImages = notesImages && !!opts.externalImages;
  const escapedChars = [];
  // Raw HTML is sanitized while the notes dialect still holds its escaped
  // characters as placeholders, so they go back first: the sanitizer must
  // see `javascript\:` as the `javascript:` the page would end up with.
  const restoreNoteEscapes = html => (escapedChars.length ? html.replace(/___MD_ESC_(\d+)___/g, (_m, i) => escapeHtml(escapedChars[Number(i)])) : html);
  const imagesAsLinks = _imagesAsLinks && !notesImages && opts?.shortcodes !== false;
  const noteHtml = notesImages || notesDialect || interactiveTasks || imagesAsLinks
    ? { images: notesImages || imagesAsLinks } : null;
  const allowedHtmlBlocks = [];
  const codeBlocks = [];
  const inlineCodeBlocks = [];
  const mermaidBlocks = [];
  const svgVisualSlots = opts && opts._svgVisualSlots instanceof Map ? opts._svgVisualSlots : null;
  const svgVisualSlotNonce = opts && typeof opts._svgVisualSlotNonce === 'string' && opts._svgVisualSlotNonce
    ? opts._svgVisualSlotNonce
    : '';
  const emitSvgVisual = (svgSource) => {
    if (svgVisualSlots && svgVisualSlotNonce) {
      const slotId = `${svgVisualSlotNonce}-${svgVisualSlots.size}`;
      svgVisualSlots.set(slotId, String(svgSource || ''));
      return `<div data-svg-visual-slot="${slotId}"></div>`;
    }
    return renderSvgSandbox(svgSource);
  };
  const svgBlocks = [];
  // Extract fenced code blocks before any markdown/HTML preservation passes.
  // Otherwise placeholders from the allowed-HTML sanitizer (e.g.
  // ___ALLOWED_HTML_0___) can leak into quoted HTML/JS samples, because the
  // placeholder gets captured as literal code content and never restored inside
  // the final <pre><code> block.
  const commonmark = Boolean(opts && opts.commonmark);
  // `fence` (the notes task walk only) is the fence as written; `match` the
  // chat regex's whole match. The editor's source map keeps either.
  const renderFence = (lang, code, fence = null, match = '') => {
    const placeholder = renderFenceBlock(lang, code, fence);
    if (sourceMap) rawFences.set(placeholder, fence ? fence.raw : match);
    return placeholder;
  };
  const renderFenceBlock = (lang, code, fence) => {
    const fenceSource = sourceMap && fence ? [fence.open, ...fence.body, ...(fence.close == null ? [] : [fence.close])].join('\n') : '';
    const cleaned = code
      .replace(/\r\n/g, '\n')
      .replace(/[ \t]+$/gm, '')
      .replace(/^\s*\n+/, '')
      .replace(/\n+\s*$/g, '');

    // Visual-explainer skills emit a normal fenced SVG block. Render it
    // immediately in a unique-origin sandbox. The iframe CSP blocks scripts
    // and every network fetch;
    // malformed SVG remains confined to the frame instead of entering chat DOM.
    if (lang && lang.toLowerCase() === 'svg') {
      const placeholder = `___SVG_BLOCK_${svgBlocks.length}___`;
      svgBlocks.push(fenceSource ? island(fenceSource, emitSvgVisual(cleaned), true) : emitSvgVisual(cleaned));
      return placeholder;
    }

    // Mermaid diagrams: render as diagram instead of code block
    if (lang && lang.toLowerCase() === 'mermaid' && !imagesAsLinks) {
      const mermaidId = 'mermaid-' + Date.now() + '-' + mermaidBlocks.length;
      const raw = cleaned.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
      const placeholder = `___MERMAID_BLOCK_${mermaidBlocks.length}___`;
      const diagram = `<div class="mermaid-container"><pre class="mermaid" id="${mermaidId}">${escapeHtml(raw)}</pre></div>`;
      mermaidBlocks.push(fenceSource ? island(fenceSource, diagram, true) : diagram);
      return placeholder;
    }

    // Documents keep the fenced text exactly; chat trims it as it always has.
    const escaped = (commonmark ? code.replace(/\r\n/g, '\n') : cleaned).replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
    const placeholder = `___CODE_BLOCK_${codeBlocks.length}___`;

    const langClass = lang ? ` class="language-${lang}"` : '';
    const runnableLangs = ['python','py','javascript','js','html','bash','sh','shell','zsh'];
    const runBtn = (lang && runnableLangs.includes(lang.toLowerCase()))
      ? `<button type="button" class="run-code" data-code="${escapeHtml(escaped)}" data-lang="${lang}" data-run-key="${RUN_KEY}" data-code-runner-token="${_CODE_RUN_PROVENANCE}" title="Run code"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg></button>`
      : '';
    const editBtn = `<button type="button" class="edit-code" title="Edit"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg></button>`;
    const fenceStamp = sourceMap && fence
      ? ` data-md-open="${escapeHtml(fence.open)}"${fence.close == null ? '' : ` data-md-close="${escapeHtml(fence.close)}"`}`
      : '';
    codeBlocks.push(`<pre${fenceStamp}><code${langClass} data-lang="${lang || ''}">${escapeHtml(escaped)}</code>${runBtn}${editBtn}<button type="button" class="copy-code" aria-label="Copy code" data-code="${escapeHtml(escaped)}"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg></button></pre>`);

    return placeholder;
  };

  // Notes number their task lines on the raw source, before anything else.
  if (interactiveTasks) src = prepareNoteTasks(src ?? '', renderFence, { quotes: notesDialect });
  let s = extractMoreListPayloads(flattenLegacyNoteMoreDetails(src ?? ''));

  // Documents (opts.commonmark) resolve backslash escapes to inert tokens. Pick a
  // prefix absent from the source so prose and code can contain literal marker
  // strings without the restoration pass mistaking them for escapes.
  let escapePrefix = '___ESC_';
  for (let suffix = 0; commonmark && s.includes(escapePrefix); suffix++) escapePrefix = `___ESC${suffix}_`;
  const escapePattern = commonmark ? new RegExp(`${escapePrefix}(\\d{2,3})___`, 'g') : null;
  const restoreEscapes = (text, encode) => commonmark ? text.replace(escapePattern, (_, code) => {
    const char = String.fromCharCode(Number(code));
    return encode ? encode(char) : char;
  }) : text;

  s = commonmark
    ? replaceFencedBlocks(s, renderFence)
    : s.replace(/```(\w+)?\n([\s\S]*?)```/g, (match, lang, code) => renderFence(lang, code, null, match));

  if (notesDialect) {
    s = s.replace(NOTE_ESCAPE_RE, (match, code, _run, math, ch) => {
      if (code || math) return match;
      escapedChars.push(ch);
      return `___MD_ESC_${escapedChars.length - 1}___`;
    });
  }

  // Extract inline code spans before the link/autolink/HTML passes, mirroring
  // the fenced-block handling above. A URL inside `inline code` (e.g.
  // `irm http://127.0.0.1:3000/x`) is preceded by a space, so the bare-URL
  // autolink matches it, wraps it in an <a> tag, and swaps that for an
  // ___ALLOWED_HTML_ placeholder — corrupting the command. The old inline-code
  // pass ran after those passes, too late to protect it.
  const inlineCode = (match, code) => {
    if (code.startsWith('___CODE_BLOCK_') || code.startsWith('___MERMAID_BLOCK_') || code.startsWith('___SVG_BLOCK_')) return match;
    const placeholder = `___INLINE_CODE_${inlineCodeBlocks.length}___`;
    inlineCodeBlocks.push(`<code>${escapeHtml(code)}</code>`);
    rawInlineCode.push(match);
    return placeholder;
  };
  if (commonmark) {
    s = extractCodeSpansAndEscapes(s, (code) => {
      const placeholder = `___INLINE_CODE_${inlineCodeBlocks.length}___`;
      inlineCodeBlocks.push(`<code>${escapeHtml(code)}</code>`);
      rawInlineCode.push(code);
      return placeholder;
    }, (char) => `${escapePrefix}${char.charCodeAt(0)}___`);
  } else if (notesDialect) {
    s = s.replace(NOTE_CODE_SPAN_RE, (match, _run, code) => {
      if (!code) return match;
      // One space each side pads a span that starts or ends with a backtick.
      // A line break inside a span is a space (CommonMark).
      const flat = code.replace(/\r?\n/g, ' ');
      const inner = /^ [\s\S]*[^ ][\s\S]* $/.test(flat) ? flat.slice(1, -1) : flat;
      return inlineCode(match, inner);
    });
    // Underline, superscript, subscript and highlight survive the escape
    // pass below as tokens, and become their tags at the end.
    for (let i = 0; i < 4; i++) {
      const next = s.replace(NOTE_HTML_MARK_RE, (_m, tag, inner) => `___MD_TAG_${tag.toLowerCase()}___${inner}___MD_TAG_/${tag.toLowerCase()}___`);
      if (next === s) break;
      s = next;
    }
  } else {
    s = s.replace(/`([^`]+?)`/g, inlineCode);
  }
  // Escape tokens must not leak into attribute values.
  const literal = (text) => restoreEscapes(text);

  // Some models occasionally omit the requested ```svg fence. Treat a
  // complete raw SVG element as the same visual artifact, while fenced and
  // inline-code examples remain protected by the extraction passes above.
  s = replaceRawSvgBlocks(s, rawSvg => {
    const placeholder = `___SVG_BLOCK_${svgBlocks.length}___`;
    svgBlocks.push(sourceMap ? island(rawSource(rawSvg), emitSvgVisual(rawSvg), true) : emitSvgVisual(rawSvg));
    return placeholder;
  });

  // Repair common ways the agent mangles the entity-anchor convention
  // (`[Name](#kind-<id>)`). Models reliably get the single-link case
  // right but slip into other formats when listing many in a table.
  // These regexes upgrade the broken forms to proper markdown links so
  // the standard `[text](url)` handler below picks them up.
  const ANCHOR_KIND = '(?:session|document|note|image|email|event|task|skill|research|cookbook|settings)';
  // Case A: `[Name] [#kind-id]` — agent put the URL in brackets, often
  // in a table cell next to the label. Pair them.
  s = s.replace(
    new RegExp(`\\[([^\\]\\n]+?)\\]\\s*\\[#(${ANCHOR_KIND}-[A-Za-z0-9_-]+)\\]`, 'g'),
    '[$1](#$2)',
  );
  // Case B: bare `[#kind-id]` with no preceding label — give it a
  // generic "→ open" link text so it still renders as a button.
  s = s.replace(
    new RegExp(`\\[#(${ANCHOR_KIND}-[A-Za-z0-9_-]+)\\]`, 'g'),
    '[→ open](#$1)',
  );
  // Case C: bare `#kind-id` in plain text — only when it's word-
  // boundary delimited and NOT already inside a markdown link or
  // anchor syntax. Use a lookbehind for `](` or `[` to skip those.
  s = s.replace(
    new RegExp(`(^|[^\\[(])#(${ANCHOR_KIND}-[A-Za-z0-9_-]+)\\b`, 'g'),
    '$1[#$2](#$2)',
  );
  // Legacy search_chats output used bare session hashes (`#<uuid>`). Upgrade
  // those too so old answers and model summaries remain clickable.
  s = s.replace(
    /(^|[^\[(])#([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b/gi,
    '$1[#session-$2](#session-$2)',
  );
  // Final assistant summaries sometimes arrive as plain text rows with a UID
  // instead of the preferred `[title](#email-uid)` shape. Repair those before
  // normal markdown links are rendered so live and refreshed chat match.
  s = linkifyRawEmailToolBlocks(s);
  s = linkifyRawEmailReadBlocks(s);
  s = linkifyPlainEmailUidLines(s);
  s = linkifyRawCookbookLists(s);
  s = linkifyPlainSkillLists(s);
  // Older saved memory summaries used a plain-text instruction. Keep those
  // actionable too, using the existing Memory panel anchor handler.
  s = s.replace(
    /(^|\n)(\.\.\.and \d+ more saved memories\. )Open Memory to browse all\./g,
    '$1$2[Open Memory to browse all](#memory).',
  );

  // Raw HTML (and the editor's stamped links) is cleaned in one pass by the
  // allowed-HTML sanitizer, in notes mode for a note. Restore attribute values
  // before it checks the parsed HTML: the notes dialect's escapes first, then
  // the documents' tokens. Character references cannot introduce structural
  // markup.
  const cleanAllowedHtml = (html) => _sanitizeAllowedHtmlTo(
    restoreEscapes(restoreNoteEscapes(html), (char) => `&#${char.charCodeAt(0)};`), noteHtml, !commonmark);
  // `raw` is what the block stood for in the source, for the editor's stamps.
  const pushAllowedHtml = (html, raw) => {
    const placeholder = `___ALLOWED_HTML_${allowedHtmlBlocks.length}___`;
    allowedHtmlBlocks.push(html);
    rawAllowedHtml.push(raw);
    return placeholder;
  };

  // Convert markdown images before links so ![alt](url) does not become
  // literal "!" plus a normal link.
  s = s.replace(/!\[([^\]\n]*)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g, (match, alt, url, title) => {
    alt = literal(alt);
    url = literal(url);
    if (title !== undefined) title = literal(title);
    if (imagesAsLinks) return linkHtml(alt || url, url);
    if (!notesImages) return imageHtml(alt, url, title);
    // The image's markdown as written, for the editor's stamps.
    const stamps = (extra = '') => (sourceMap
      ? ` data-md-image=""${extra} data-md-alt="${escapeHtml(rawSource(alt))}" data-md-dest="${escapeHtml(rawSource(match.slice(match.indexOf('](') + 2, -1)))}"`
      : '');
    // Every <img> below is built from escaped parts here, so it skips the
    // allowed-HTML sanitizer, which would strip the data: URLs this policy
    // accepts and every external src. Raw HTML never reaches this branch.
    const imgSrc = noteMediaSrc(noteImageSrc(url), mediaNote);
    const uploadSrc = imgSrc ? '' : noteUploadElsewhere(url);
    if (uploadSrc) {
      // Written back as the note wrote it until it loads here (see
      // noteImages.js): an upload this server does not have keeps its address.
      return pushAllowedHtml(`<img class="md-note-image" src="${escapeHtml(noteMediaSrc(uploadSrc, mediaNote))}" alt="${escapeHtml(alt || '')}"${noteImageSize(title)}${stamps(' data-md-upload=""')} loading="lazy" decoding="async">`, rawSource(match));
    }
    const externalSrc = !imgSrc && externalImages ? noteExternalImageSrc(url) : '';
    if (externalSrc) {
      // Stamped like the link it would otherwise be, so the editor writes
      // back the markdown as written whatever the rendering shows. It never
      // sends a referrer or a credential.
      return pushAllowedHtml(`<img class="md-note-image md-note-external" src="${escapeHtml(externalSrc)}" alt="${escapeHtml(alt || '')}"${noteImageSize(title)}${stamps()} referrerpolicy="no-referrer" loading="lazy" decoding="async">`, rawSource(match));
    }
    if (!imgSrc) {
      if (!sourceMap) return linkHtml(alt || url, url);
      // An image from elsewhere is never fetched: it shows as a link, which
      // the editor writes back as the image it is.
      return pushAllowedHtml(cleanAllowedHtml(linkHtml(alt || url, url, false, stamps())), rawSource(match));
    }
    return pushAllowedHtml(`<img class="md-note-image" src="${escapeHtml(imgSrc)}" alt="${escapeHtml(alt || '')}"${noteImageSize(title)} loading="lazy" decoding="async">`, rawSource(match));
  });

  // Convert markdown links [text](url) to clickable links
  // Internal #hash links navigate in-page; external links open in new tab
  s = s.replace(/\[((?:\\.|[^\]\\\n])+)\]\(([^)]+)\)/g, (match, text, url) => {
    const label = text.replace(/\\([\[\]])/g, '$1');
    if (!sourceMap) return linkHtml(label, literal(url), notesDialect);
    return pushAllowedHtml(cleanAllowedHtml(linkHtml(label, literal(url), true, ` data-md-dest="${escapeHtml(rawSource(url))}"`)), rawSource(match));
  });

  // Autolink bare URLs (http/https). Skips URLs already inside <a> tags
  // (placed by markdown link replacement above) and URLs in backticks.
  s = s.replace(
    /(^|[\s(<])(https?:\/\/[^\s<>"'`\]]+[^\s<>"'`\].,;:!?])/g,
    (match, prefix, url) => {
      // A ")" the URL never opened closes the text around it, as in
      // "(see https://example.com/booking)": it stays out of the link.
      // Balanced ones, as in Wikipedia's ".../Mercury_(planet)", stay in.
      let trail = '';
      const unopened = () => url.endsWith(')') && (url.match(/\)/g) || []).length > (url.match(/\(/g) || []).length;
      while (unopened() || (trail && /[.,;:!?]$/.test(url))) {
        trail = url.slice(-1) + trail;
        url = url.slice(0, -1);
      }
      return `${prefix}${linkHtml(literal(url), literal(url))}${trail}`;
    }
  );

  // Autolink scheme-less domains the model often emits as plain text
  // (e.g. "techcrunch.com/ai", "perplexity.ai", "www.wired.com"). The TLD
  // allowlist keeps it from matching file names / versions ("package.json",
  // "node.js", "v1.2.3"); the required start/[\s(<] prefix means domains
  // already inside an http link (preceded by "//") or an email ("@") are
  // skipped. Require the TLD to end at a real domain boundary so dotted code
  // identifiers like `sklearn.metrics` do not link `sklearn.me` and leave
  // placeholder fragments in the remaining text.
  s = s.replace(
    /(^|[\s(<])((?:www\.)?[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|ai|co|dev|app|gov|edu|news|info|tech|xyz|me)(?=$|[\/\s<>"'`\]).,;:!?])(?:\/[^\s<>"'`\])]*)?)/gi,
    (match, prefix, domain) => {
      const trail = (domain.match(/[.,;:!?)]+$/) || [''])[0];
      const core = trail ? domain.slice(0, -trail.length) : domain;
      return `${prefix}${linkHtml(literal(core), 'https://' + literal(core))}${trail}`;
    }
  );

  // Extract <details>...</details> blocks and replace with placeholders.
  s = s.replace(/<details>([\s\S]*?)<\/details>/gi, (match) => {
    const html = cleanAllowedHtml(match);
    return pushAllowedHtml(sourceMap ? island(rawSource(match), html, true) : html, rawSource(match));
  });

  // ALSO preserve <a>/<img> tags the same way (they're now in the HTML from
  // markdown conversion)
  s = s.replace(/<(?:a\s+[^>]*>.*?<\/a|img\s+[^>]*?)>/gi,
    (match) => pushAllowedHtml(cleanAllowedHtml(match), rawSource(_stripHtmlTags(match))));

  // Now escape everything else
  s = escapeHtmlText(s);

  s = s.replace(/\n{3,}/g, '\n\n');

  // KaTeX math rendering (after code blocks are extracted, so math in code is safe)
  const mathBlocks = [];
  let sawPendingMath = false;

  // Typeset straight away when KaTeX is already in, otherwise bank the source in
  // an inert placeholder for renderMath() to swap once the library lands.
  const pushMath = (math, displayMode, match) => {
    const raw = decodeMathSource(restoreEscapes(math, (char) => `\\${char}`)).trim();
    const placeholder = `___MATH_BLOCK_${mathBlocks.length}___`;
    let html;
    if (window.katex) {
      html = katex.renderToString(raw, { displayMode, throwOnError: false });
    } else {
      sawPendingMath = true;
      html = `<span class="${MATH_PENDING_CLASS}" data-display="${displayMode}">${escapeHtml(raw)}</span>`;
    }
    mathBlocks.push(sourceMap ? island(rawSource(match, true), html) : html);
    return placeholder;
  };

  // Display math: \[ ... \]  — GPT-style delimiter (gpt-5.x, Claude, etc.).
  // Handle before $$/$ so all common delimiters render.
  s = s.replace(notesDialect ? NOTE_DISPLAY_MATH_RE : /\\\[([\s\S]*?)\\\]/g, (match, math) => {
    try { return pushMath(math, true, match); } catch (e) { return match; }
  });
  // Inline math: \( ... \)  — GPT-style inline delimiter. Single-line only
  // ([^\n]) so a stray escaped paren in prose can't swallow across lines.
  s = s.replace(/\\\(([^\n]*?)\\\)/g, (match, math) => {
    try { return pushMath(math, false, match); } catch (e) { return match; }
  });
  // Display math: $$...$$
  s = s.replace(/\$\$([\s\S]*?)\$\$/g, (match, math) => {
    try { return pushMath(math, true, match); } catch (e) { return match; }
  });
  // Inline math: $...$ — single line only, and Pandoc-style delimiter rules so
  // currency doesn't render as math ("$5 to $10"): the opening $ must be
  // immediately followed by a non-space, the closing $ must be immediately
  // preceded by a non-space and not followed by a digit.
  s = s.replace(/(?<![\$\d])\$(?!\$)(?=\S)([^\$\n]+?)(?<=\S)\$(?!\$|\d)/g, (match, math) => {
    try { return pushMath(math, false, match); } catch (e) { return match; }
  });

  if (sawPendingMath) _scheduleMathFlush();

  // Handle pipe tables
  s = s.replace(/(?:^|\n)([^\n]*\|[^\n]*\|[^\n]*)(?:\n([^\n]*\|[^\n]*\|[^\n]*))*/g, (table) => {
    if (table.includes('___CODE_BLOCK_') || table.includes('___ALLOWED_HTML_')) return table;
    // In a note the newline before the table stays: dropping it glued the
    // table onto the line above, and a heading or list item right above it
    // took the table in, where the editor cannot write it back.
    const lead = notesDialect && table.startsWith('\n') ? '\n' : '';

    const rows = table.trim().split('\n');
    if (rows.length < 2) return table;

    let html = '<table style="border-collapse: collapse; width: 100%; margin: 10px 0;">';
    // A note keeps a column's alignment (`:--`, `:-:`, `--:`).
    const aligns = notesDialect && /^[\s|:\-]+$/.test(rows[1])
      ? splitTableRow(rows[1]).map(cell => {
        const left = cell.startsWith(':');
        const right = cell.endsWith(':');
        return left && right ? 'center' : right ? 'right' : left ? 'left' : '';
      })
      : [];

    rows.forEach((row, idx) => {
      if (idx === 1 && /^[\s|:\-]+$/.test(row)) {
        html += '<tbody>';
        return;
      }
      const cells = splitTableRow(row);
      if (cells.length === 0) return;

      html += '<tr>';

      cells.forEach((cell, col) => {
        const tag = idx === 0 ? 'th' : 'td';
        const align = aligns[col] || '';
        html += `<${tag}${align ? ` data-align="${align}"` : ''} style="padding: 8px; text-align: ${align || 'left'}; border-bottom: 1px solid var(--border);">${cell.trim()}</${tag}>`;
      });
      html += '</tr>';
    });

    html += '</tbody></table>';
    return lead + html;
  });

  // Horizontal rules (must come before bold/italic to avoid * conflicts)
  s = s.replace(/^(?:---|\*\*\*|___)\s*$/gm, '<hr>');

  // Bold, italic, strikethrough
  if (commonmark) {
    // Documents: adjacent and nested emphasis, with escaped markers left alone.
    s = s.replace(/(?<!\\)\*\*\*([^*\n]+)(?<!\\)\*\*\*/g, '<strong><em>$1</em></strong>');
    s = s.replace(/(?<!\\)\*\*((?:[^*\n]|(?<!\\)\*(?!\s)[^*\n]+(?<!\s)(?<!\\)\*)+)(?<!\\)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/(?<!\\)\*\*([^*\n]+)(?<!\\)\*\*/g, '<strong>$1</strong>').replace(/(?<!\\)\*(?!\s)([^*\n]+?)(?<!\s)(?<!\\)\*/g, '<em>$1</em>');
    s = s.replace(/(?<!\\)~~([^~\n]+)(?<!\\)~~/g, '<del>$1</del>');
  } else {
    // In a note, a single `*` only opens emphasis when text follows it and only
    // closes it after text, on the same line, as in CommonMark. Otherwise the
    // `* ` of a bullet paired with the next bullet's and the list became italics.
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
         .replace(notesDialect ? /\*(?![\s*])([^*\n]*[^\s*])\*/g : /\*([^*]+)\*/g, '<em>$1</em>');
    s = s.replace(/~~([^~]+)~~/g, '<del>$1</del>');
  }

  // Headers
  s = s.replace(/^###### (.*)$/gm, '<h6>$1</h6>')
       .replace(/^##### (.*)$/gm, '<h5>$1</h5>')
       .replace(/^#### (.*)$/gm, '<h4>$1</h4>')
       .replace(/^### (.*)$/gm, '<h3>$1</h3>')
       .replace(/^## (.*)$/gm, '<h2>$1</h2>')
       .replace(/^# (.*)$/gm, '<h1>$1</h1>');

  // Ordered lists (1. 2. 3. etc.)
  // Documents also accept indented items (nested lists render flat) and `+` bullets.
  // The notes dialect remembers where a list starts; the number is moved onto
  // the <ol> at the end, once the paragraph pass has recognised the bare tag.
  const orderedStarts = [];
  s = s.replace(commonmark ? /^[ \t]*(\d+)\. (.*)$/gm : /^(\d+)\. (.*)$/gm, (_m, n, text) => {
    if (notesDialect && n !== '1') { orderedStarts.push(n); return `<oli>___MD_OL_${orderedStarts.length - 1}___${text}</oli>`; }
    return `<oli>${text}</oli>`;
  });
  // In a note the newline before the list stays: dropping it glued the <ol>
  // onto a bullet right above it, which then took the list in as its own item.
  s = s.replace(/(^|\n)(<oli>[\s\S]*?)(?=\n(?!<oli>)|$)/g, (_m, prefix, list) => `${notesDialect ? prefix : ''}<ol>${list.trim().replace(/<\/?oli>/g, (t) => t === '<oli>' ? '<li>' : '</li>')}</ol>`);

  // GitHub-style task lists (- [ ] / - [x]) → checkbox items. Must run before
  // the generic unordered-list rule so the "- " prefix isn't consumed first.
  // Emits <uli> (with a class) so the unordered-list wrapper below treats it
  // as a list item. Used by plan mode: plan + progress render as a checklist.
  s = s.replace(commonmark ? /^[ \t]*(?:[-*+] )\[([ xX])\] (.*)$/gm : /^(?:- |\* )\[([ xX])\] (.*)$/gm, (_m, mark, text) => {
    const done = mark.toLowerCase() === 'x';
    const token = interactiveTasks ? NOTE_TASK_TOKEN_RE.exec(text) : null;
    if (token) {
      return `<uli class="md-task${done ? ' md-task-done' : ''}" data-task-index="${token[1]}" data-done="${done}" data-indent="${token[2]}"><span class="md-task-box" role="checkbox" aria-checked="${done}" tabindex="0"></span><span class="md-task-text">${text.slice(token[0].length)}</span></uli>`;
    }
    return `<uli class="task-item${done ? ' task-done' : ''}"><span class="task-check" aria-hidden="true"></span><span class="task-text">${text}</span></uli>`;
  });

  // Unordered lists. <uli> may carry attributes (task-item class), so the
  // wrapper preserves them when converting <uli ...> → <li ...>.
  if (notesDialect) {
    s = s.replace(/^([ \t]*)(?:- |\* )(.*)$/gm, (_m, ws, text) => {
      const indent = _noteTaskIndent(ws);
      return indent ? `<uli data-indent="${indent}">${text}</uli>` : `<uli>${text}</uli>`;
    });
  } else {
    s = s.replace(commonmark ? /^[ \t]*(?:[-*+] )(.*)$/gm : /^(?:- |\* )(.*)$/gm, '<uli>$1</uli>');
  }
  s = s.replace(/(^|\n)((?:<uli\b[^>]*>[^\n]*<\/uli>(?:\n|$))+)/g, (_, prefix, block) =>
    `${prefix}<ul>${block.trim().replace(/<uli\b([^>]*)>/g, '<li$1>').replace(/<\/uli>/g, '</li>')}</ul>`);

  // Blockquotes
  s = s.replace(/^&gt; (.*)$/gm, '<bq>$1</bq>');
  s = s.replace(/(?:^|\n)(<bq>[\s\S]*?)(?=\n(?!<bq>)|$)/g, m =>
    `<blockquote>${m.trim().replace(/<\/?bq>/g, (t) => t === '<bq>' ? '<p>' : '</p>')}</blockquote>`);

  // Paragraphs - but NOT for code block placeholders or allowed HTML
  s = s.replace(/^(?!<h\d|<ul>|<ol>|<li|<oli>|<\/li>|<pre>|<blockquote>|<bq>|<hr>|<div|<table|___CODE_BLOCK_|___ALLOWED_HTML_|___MATH_BLOCK_|___MERMAID_BLOCK_|___SVG_BLOCK_)([^\n]+)$/gm, '<p>$1</p>');

  // Line breaks within paragraphs
  s = s.replace(/<p>([\s\S]*?)<\/p>/g, (match, content) => {
    if (content.includes('___CODE_BLOCK_') || content.includes('___ALLOWED_HTML_') || content.includes('___MATH_BLOCK_') || content.includes('___MERMAID_BLOCK_') || content.includes('___SVG_BLOCK_')) return match;
    const withLineBreaks = content.replace(/\n{2,}/g, '</p><p>').replace(/\n/g, '<br>');
    return `<p>${withLineBreaks}</p>`;
  });

  // Documents: a quote whose first line is `[!NOTE]` (or TIP, IMPORTANT, WARNING,
  // CAUTION) is a GitHub-style alert, shown with its label as in the Visual editor.
  if (commonmark) {
    s = s.replace(/<blockquote><p>\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]<\/p>/gi, (_, kind) => {
      const name = kind.toLowerCase();
      return `<blockquote class="markdown-alert markdown-alert-${name}"><p><span class="markdown-alert-label">${name[0].toUpperCase()}${name.slice(1)}</span></p>`;
    });
  }

  // Remove empty paragraphs
  s = s.replace(/<p><\/p>/g, '');

  // Restore escapes in the rendered text before reinserting protected blocks.
  // Encode underscores so escaping cannot create another block's placeholder.
  s = restoreEscapes(s, (char) => char === '_' ? '&#95;' : escapeHtml(char));

  // Every restore below passes a function replacer rather than the block string
  // itself. With a string replacement, `String.replace` reads `$&`, `` $` ``,
  // `$'` and `$$` in the *replacement* as substitution patterns, so a restored
  // block containing them is corrupted: `$&` re-inserts the placeholder, `` $` ``
  // and `$'` splice in the surrounding document, and `$$` collapses to `$`. Those
  // sequences are ordinary content in fenced code (`perl -pe 's/x/$& y/'`,
  // `echo "$$USD"`). A function replacer inserts its return value verbatim.

  // CRITICAL: Restore allowed HTML blocks first
  allowedHtmlBlocks.forEach((block, index) => {
    s = s.replace(`___ALLOWED_HTML_${index}___`, () => block);
  });

  // Restore math blocks
  mathBlocks.forEach((block, index) => {
    s = s.replace(`___MATH_BLOCK_${index}___`, () => block);
  });

  // Restore mermaid diagram blocks
  mermaidBlocks.forEach((block, index) => {
    s = s.replace(`___MERMAID_BLOCK_${index}___`, () => block);
  });

  // Restore isolated inline SVG previews before ordinary code blocks.
  svgBlocks.forEach((block, index) => {
    s = s.replace(`___SVG_BLOCK_${index}___`, () => block);
  });

  // CRITICAL: Restore code blocks at the end
  codeBlocks.forEach((block, index) => {
    s = s.replace(`___CODE_BLOCK_${index}___`, () => block);
  });

  // Restore inline code spans last, so placeholders carried inside restored
  // <a>/allowed-HTML blocks are resolved too.
  inlineCodeBlocks.forEach((block, index) => {
    s = s.replace(`___INLINE_CODE_${index}___`, () => block);
  });

  // A task line that ended up somewhere a list cannot render (inside inline
  // code, a <details> block) keeps its text; it just isn't clickable.
  if (interactiveTasks) {
    s = s.replace(/___MD_TASK_\d+_\d+___ ?/g, '');
    // Stamped last: the paragraph pass above only recognises a bare <ul>.
    s = s.replace(/<ul><li class="md-task/g, '<ul class="md-tasklist"><li class="md-task');
  }

  if (orderedStarts.length) {
    s = s.replace(/<ol><li>___MD_OL_(\d+)___/g, (_m, i) => `<ol start="${orderedStarts[Number(i)]}"><li>`);
    s = s.replace(/___MD_OL_\d+___/g, '');
  }
  if (escapedChars.length) s = s.replace(/___MD_ESC_(\d+)___/g, (_m, i) => escapeHtml(escapedChars[Number(i)]));
  if (notesDialect) s = s.replace(NOTE_HTML_MARK_TOKEN_RE, (_m, close, tag) => `<${close}${tag}>`);
  // A task's checkbox is named after its text, for screen readers. Read off
  // the finished markup as a string, so the note is never parsed a second time.
  if (interactiveTasks) s = s.replace(NOTE_TASK_LABEL_RE, (_m, box, text) => `${box} aria-label="${escapeHtml(_htmlText(text))}"></span><span class="md-task-text">${text}</span></li>`);
  return _useSvgEmoji() ? svgifyEmoji(s, opts) : s;
}

/**
 * Reduce excessive whitespace outside of code blocks
 */
export function squashOutsideCode(s) {
  if (!s) return "";
  const parts = String(s).split(/```/);
  for (let i = 0; i < parts.length; i += 2) {
    parts[i] = parts[i]
      .replace(/\r\n/g, '\n')
      .replace(/[ \t]+\n/g, '\n')
      .replace(/\n{3,}/g, '\n\n');
  }
  return parts.join('```');
}

/**
 * Render content that may be text or array of content blocks
 */
export function renderContent(content) {
  if (Array.isArray(content)) {
    const texts = [];
    for (const blk of content) {
      if (blk.type === 'text') texts.push(blk.text);
      else if (blk.type === 'image_url') texts.push('[image]');
    }
    return texts.join('\n');
  }
  return content;
}

/**
 * Initialize any unprocessed Mermaid diagrams in a container (or whole document).
 * Returns a promise so callers can await the (lazy) library load if they need to.
 */
export function renderMermaid(container) {
  const target = container || document;
  if (!target || typeof target.querySelectorAll !== 'function') return Promise.resolve();
  // Cheap pre-check: no fence on the page means Mermaid is never fetched.
  if (target.querySelectorAll('pre.mermaid:not([data-processed])').length === 0) return Promise.resolve();
  return ensureMermaid()
    .then((mermaid) => {
      // Re-query after the load: during streaming the renderer replaces the
      // message body repeatedly, so the nodes seen before the fetch are stale.
      const nodes = [...target.querySelectorAll('pre.mermaid:not([data-processed])')]
        .filter((node) => node.isConnected);
      if (nodes.length === 0) return;
      return mermaid.run({ nodes });
    })
    .catch((e) => { console.warn('Mermaid render error:', e); });
}

/**
 * Typeset any math that mdToHtml() had to defer because KaTeX was not loaded
 * yet. Once KaTeX is in, mdToHtml() renders inline and this finds nothing.
 */
export function renderMath(container) {
  const target = container || document;
  if (!target || typeof target.querySelectorAll !== 'function') return Promise.resolve();
  if (target.querySelectorAll('.' + MATH_PENDING_CLASS).length === 0) return Promise.resolve();
  return ensureKatex()
    .then((katex) => {
      target.querySelectorAll('.' + MATH_PENDING_CLASS).forEach((el) => {
        const displayMode = el.getAttribute('data-display') === 'true';
        try {
          el.outerHTML = katex.renderToString(el.textContent || '', { displayMode, throwOnError: false });
        } catch (e) {
          // Leave the source visible — readable, just not typeset.
          el.classList.remove(MATH_PENDING_CLASS);
        }
      });
    })
    .catch((e) => { console.warn('KaTeX render error:', e); });
}

const markdownModule = {
  escapeHtml,
  mdToHtml,
  sanitizeAllowedHtml,
  replaceWithSanitizedHtml,
  replaceWithRenderedMarkdown,
  replaceWithProcessedMarkdown,
  squashOutsideCode,
  renderContent,
  processWithThinking,
  isOwnRunButton,
  setImagesAsLinks,
  withImagesAsLinks,
  createCollapsible,
  hasUnclosedThinkTag,
  extractThinkingBlocks,
  normalizeThinkingMarkup,
  startsWithReasoningPrefix,
  renderMermaid,
  renderMath,
  ensureMermaid,
  ensureKatex,
  isTrustedCodeRunButton
};

export default markdownModule;

// Persist which thinking sections were expanded across page refreshes.
// IDs are render-generated (Date.now-based) so we key by a stable hash of
// the inner text content instead — same content reproduces the same hash on
// reload. LocalStorage holds a Set of expanded hashes; we observe the chat
// history and re-expand matching sections as they're inserted.
const THINK_EXPANDED_KEY = 'odysseus-thinking-expanded';
function _loadExpandedSet() {
  try { return new Set(JSON.parse(localStorage.getItem(THINK_EXPANDED_KEY) || '[]')); }
  catch { return new Set(); }
}
function _saveExpandedSet(set) {
  try {
    const arr = [...set];
    // Bound storage growth — keep the most recent 200 entries.
    if (arr.length > 200) arr.splice(0, arr.length - 200);
    localStorage.setItem(THINK_EXPANDED_KEY, JSON.stringify(arr));
  } catch {}
}
function _hashThinkingContent(el) {
  if (!el) return '';
  const text = (el.textContent || '').trim();
  if (!text) return '';
  let h = 0;
  for (let i = 0; i < text.length; i++) {
    h = (h * 31 + text.charCodeAt(i)) | 0;
  }
  return String(h);
}
// One sticky choice for every thinking drawer: the last time the user opened
// or folded one decides how all later ones appear ('1' open, '0' folded).
const THINK_OPEN_PREF_KEY = 'odysseus.thinkingOpenPref';
function _thinkingOpenPref() {
  try { return localStorage.getItem(THINK_OPEN_PREF_KEY); } catch { return null; }
}
window.__odysseusThinkingPrefOpen = () => _thinkingOpenPref() === '1';
function _setThinkingExpanded(content, toggle, header, expanded) {
  if (!content || !toggle) return;
  content.classList.toggle('expanded', expanded);
  toggle.classList.toggle('expanded', expanded);
  const label_el = header?.querySelector('.thinking-header-left span');
  if (label_el) {
    const label = label_el.dataset.label || 'thinking process';
    label_el.textContent = expanded ? `Hide ${label}` : `View ${label}`;
  }
}

// Delegated click handler for thinking toggle (CSP-safe, no inline onclick).
// Guard the binding: app.js and chatRenderer can load this module under two
// cache-bust tokens, and a second listener toggles the drawer straight back.
if (!window.__odysseusThinkingClickBound) {
window.__odysseusThinkingClickBound = true;
document.addEventListener('click', function(e) {
  const listMore = e.target.closest?.('a.chat-link[href^="#notes-more-"], a.chat-link[href^="#skills-more-"], a.chat-link[href^="#memories-more-"], a.chat-link[href^="#sessions-more-"]');
  if (listMore) {
    e.preventDefault();
    e.stopImmediatePropagation();
    const payload = moreListPayloadFromHref(listMore.getAttribute('href') || '');
    if (!payload.trim()) return;
    const paragraph = listMore.closest('p');
    const insertionPoint = paragraph || listMore;
    if (!insertionPoint.parentElement) return;

    let expanded = insertionPoint.previousElementSibling;
    const isOpen = expanded?.classList.contains('more-list-expanded');
    if (expanded?.classList.contains('more-list-expanded')) {
      if (isOpen) {
        expanded.style.maxHeight = `${expanded.scrollHeight}px`;
        requestAnimationFrame(() => {
          expanded.classList.remove('is-open');
          expanded.style.maxHeight = '0px';
        });
        listMore.setAttribute('aria-expanded', 'false');
        listMore.textContent = listMore.dataset.expandLabel || listMore.textContent;
      } else {
        const content = expanded.querySelector('.more-list-expanded-content');
        listMore.textContent = 'Show less';
        listMore.setAttribute('aria-expanded', 'true');
        expanded.classList.add('is-open');
        expanded.style.maxHeight = `${content?.scrollHeight || expanded.scrollHeight}px`;
      }
      return;
    }

    expanded = document.createElement('div');
    expanded.className = 'more-list-expanded';
    const content = document.createElement('div');
    content.className = 'more-list-expanded-content';
    content.innerHTML = mdToHtml(payload);
    expanded.appendChild(content);
    insertionPoint.insertAdjacentElement('beforebegin', expanded);

    listMore.dataset.expandLabel = listMore.textContent;
    listMore.textContent = 'Show less';
    listMore.setAttribute('aria-expanded', 'true');
    requestAnimationFrame(() => {
      expanded.classList.add('is-open');
      expanded.style.maxHeight = `${content.scrollHeight}px`;
    });
    return;
  }

  const header = e.target.closest('.thinking-header[data-thinking-id]');
  if (!header) return;
  const id = header.dataset.thinkingId;
  const content = document.getElementById(id);
  const toggle = document.getElementById(id + '-toggle');
  if (!content || !toggle) return;

  const willExpand = !content.classList.contains('expanded');
  const liveLabel = header.querySelector('.live-think-header-text');
  if (liveLabel) {
    // Live drawer: while the model is still thinking its header is the running
    // status, so only flip classes; once done, swap View/Hide like the others.
    content.classList.toggle('expanded', willExpand);
    toggle.classList.toggle('expanded', willExpand);
    if (/^(View|Hide) thinking process$/.test(liveLabel.textContent || '')) {
      liveLabel.textContent = (willExpand ? 'Hide' : 'View') + ' thinking process';
    }
  } else {
    _setThinkingExpanded(content, toggle, header, willExpand);
  }
  try { localStorage.setItem(THINK_OPEN_PREF_KEY, willExpand ? '1' : '0'); } catch {}

  // Persist by content hash so the choice survives a refresh.
  const hash = _hashThinkingContent(content);
  if (!hash) return;
  const set = _loadExpandedSet();
  if (willExpand) set.add(hash);
  else set.delete(hash);
  _saveExpandedSet(set);
});
}

// Watch the chat history; whenever a thinking section appears, expand it if
// its hash matches one the user previously expanded.
(function _watchThinking() {
  if (window._thinkingWatcherWired) return;
  window._thinkingWatcherWired = true;
  const _apply = (root) => {
    if (!root || !root.querySelectorAll) return;
    const sections = root.matches?.('.thinking-section')
      ? [root]
      : [...root.querySelectorAll('.thinking-section')];
    if (!sections.length) return;
    const pref = _thinkingOpenPref();
    if (pref === '0') return;
    const set = _loadExpandedSet();
    if (pref !== '1' && !set.size) return;
    for (const sec of sections) {
      const content = sec.querySelector('.thinking-content');
      if (!content) continue;
      if (content.classList.contains('expanded')) continue;
      if (sec.querySelector('.live-think-header-text')) continue;
      if (pref !== '1') {
        const hash = _hashThinkingContent(content);
        if (!hash || !set.has(hash)) continue;
      }
      const header = sec.querySelector('.thinking-header[data-thinking-id]');
      const id = header?.dataset.thinkingId;
      const toggle = id ? document.getElementById(id + '-toggle') : null;
      _setThinkingExpanded(content, toggle, header, true);
    }
  };
  const start = () => {
    const root = document.body;
    if (!root) return;
    _apply(root);
    new MutationObserver((mutations) => {
      for (const m of mutations) {
        for (const node of m.addedNodes) {
          if (node.nodeType === 1) _apply(node);
        }
      }
    }).observe(root, { childList: true, subtree: true });
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();

function _endpointNameFromUrl(url) {
  try {
    const parsed = new URL(url, window.location.origin);
    return parsed.host || parsed.hostname || 'Model endpoint';
  } catch (_) {
    return 'Model endpoint';
  }
}

const _trustedEndpointAddButtons = new WeakSet();
let _modelEndpointLinkWatcherWired = false;
const _UNTRUSTED_ENDPOINT_CONTAINERS =
  'label, .email-bubbles, .email-bubble-body, .email-body, .email-reader-body, #email-reader-body, .doc-rich-preview, #doc-preview, #doc-email-richbody, .doc-preview-content, [contenteditable="true"]';

function _appendEndpointAddButtons(root) {
  if (!root || !root.querySelectorAll) return;
  if (root.closest?.(_UNTRUSTED_EMAIL_CONTAINER_SELECTOR)) return;
  const anchors = root.matches?.('a[href]')
    ? [root]
    : [...root.querySelectorAll('a[href]')];
  for (const anchor of anchors) {
    if (anchor.dataset.endpointAddChecked === '1') continue;
    anchor.dataset.endpointAddChecked = '1';
    if (anchor.closest?.(_UNTRUSTED_ENDPOINT_CONTAINERS)) continue;
    const href = anchor.getAttribute('href') || '';
    if (!_isModelEndpointUrl(href)) continue;
    if (anchor.nextElementSibling?.classList?.contains('model-endpoint-add-btn')) continue;

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'model-endpoint-add-btn';
    btn.dataset.endpointUrl = new URL(href, window.location.origin).href.replace(/\/+$/, '');
    btn.title = 'Add this OpenAI-compatible endpoint to the model picker';
    btn.innerHTML = '<span aria-hidden="true">+</span><span>Add to model picker</span>';
    _trustedEndpointAddButtons.add(btn);
    anchor.insertAdjacentElement('afterend', btn);
  }
}

async function _registerEndpointFromButton(btn) {
  const baseUrl = String(btn?.dataset?.endpointUrl || '').trim();
  if (!baseUrl || !_isModelEndpointUrl(baseUrl)) return;
  const confirmed = await uiModule.styledConfirm(
    `Add "${baseUrl}" to the model picker?`,
    { title: 'Add model endpoint', confirmText: 'Add' },
  );
  if (!confirmed) return;
  const original = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span aria-hidden="true">...</span><span>Adding</span>';
  try {
    const existingRes = await fetch('/api/model-endpoints', { credentials: 'same-origin' });
    if (existingRes.ok) {
      const endpoints = await existingRes.json();
      const existing = Array.isArray(endpoints)
        ? endpoints.find((ep) => String(ep.base_url || '').replace(/\/+$/, '') === baseUrl)
        : null;
      if (existing) {
        btn.classList.add('added');
        btn.innerHTML = '<span aria-hidden="true">✓</span><span>Already added</span>';
        window.dispatchEvent(new CustomEvent('ge:model-endpoints-updated', { detail: { baseUrl } }));
        if (window.modelsModule?.refreshModels) window.modelsModule.refreshModels(true);
        if (window.sessionModule?.updateModelPicker) window.sessionModule.updateModelPicker();
        uiModule.showToast?.(`Already in model picker: ${existing.name || _endpointNameFromUrl(baseUrl)}`);
        return;
      }
    }

    const parsed = new URL(baseUrl, window.location.origin);
    const fd = new FormData();
    fd.append('base_url', baseUrl);
    fd.append('name', _endpointNameFromUrl(baseUrl));
    fd.append('model_type', 'llm');
    fd.append('endpoint_kind', 'auto');
    fd.append('skip_probe', 'true');
    if (/^(localhost|127\.0\.0\.1|0\.0\.0\.0)$/i.test(parsed.hostname)) {
      fd.append('container_local', 'true');
    }
    const res = await fetch('/api/model-endpoints', {
      method: 'POST',
      credentials: 'same-origin',
      body: fd,
    });
    if (!res.ok) {
      const body = await res.text().catch(() => '');
      throw new Error(`HTTP ${res.status}${body ? ': ' + body.slice(0, 160) : ''}`);
    }
    btn.classList.add('added');
    btn.innerHTML = '<span aria-hidden="true">✓</span><span>Added</span>';
    window.dispatchEvent(new CustomEvent('ge:model-endpoints-updated', { detail: { baseUrl } }));
    if (window.modelsModule?.refreshModels) await window.modelsModule.refreshModels(true);
    if (window.sessionModule?.updateModelPicker) window.sessionModule.updateModelPicker();
    uiModule.showToast?.(`Model endpoint added: ${_endpointNameFromUrl(baseUrl)}`);
  } catch (err) {
    btn.disabled = false;
    btn.innerHTML = original;
    uiModule.showError?.(`Add endpoint failed: ${err.message || err}`);
  }
}

(function _watchModelEndpointLinks() {
  if (_modelEndpointLinkWatcherWired) return;
  _modelEndpointLinkWatcherWired = true;

  document.addEventListener('click', (e) => {
    const btn = e.target.closest?.('.model-endpoint-add-btn');
    // Only a button that this page added itself, not HTML from a document.
    if (!btn || !_trustedEndpointAddButtons.has(btn)) return;
    if (btn.closest?.(_UNTRUSTED_ENDPOINT_CONTAINERS)) return;
    e.preventDefault();
    e.stopPropagation();
    _registerEndpointFromButton(btn);
  });

  const start = () => {
    const root = document.body;
    if (!root) return;
    _appendEndpointAddButtons(root);
    new MutationObserver((mutations) => {
      for (const m of mutations) {
        for (const node of m.addedNodes) {
          if (node.nodeType === 1) _appendEndpointAddButtons(node);
        }
      }
    }).observe(root, { childList: true, subtree: true });
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();
