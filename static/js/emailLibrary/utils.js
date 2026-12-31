// static/js/emailLibrary/utils.js
//
// Pure helpers extracted from emailLibrary.js. No DOM state, no fetch,
// no shared mutable references — safe to import anywhere.

import { compactUrlSchemeValue } from '../shared/domain/urlSchemes.js';
import { _htmlToPlainText } from '../document/domain/documentKinds.js';

// ── Talon-inspired multilingual quote-detection regexes ───────────
// Borrowed (loosely) from Mailgun's `talon` library. These are partial
// regex source strings — combined with surrounding patterns by callers.
// Multilingual on purpose: a typed "wrote:" line is locale-bound, and
// people forward / reply across language settings all the time.

export const _TALON_WROTE = '(?:wrote|écrit|escribió|scrisse|schrieb|skrev|schreef|napisał|написал|napsal|написа|έγραψε|katselivat|napisao|написав|napisała|napisali|hat geschrieben|kirjoitti|написала|escreveu|napisao|написа|написала)';

export const _TALON_FROM = '(?:From|Från|Von|De|Da|От|Od|Van|差出人|发件人|寄件人|Ut|Frá|Lähettäjä|Avsender|Pošiljatelj|Од|Від|Posiljatelj|Frå)';
export const _TALON_SENT = '(?:Sent|Skickat|Gesendet|Envoy[ée]|Inviato|Enviado|Verzonden|Отправлено|Wysłane|Date|送信日時|发送时间|寄件日期|Sendt|Lähetetty|Tarih|Datum|Data|Datum)';
export const _TALON_ORIG_RE = /(?:^|\n)[\s>]*[-_=]{3,}\s*(?:Original\s+Message|Forwarded\s+message|Ursprüngliche\s+Nachricht|Mensaje\s+original|Messaggio\s+originale|Message\s+d['’]origine|Oorspronkelijk\s+bericht|Original\s+meddelande|Vor[ ]asal[a]\s+meddelande|原文|原始邮件|転送)\s*[-_=]{3,}/i;

// Minimum plain-text length of a "signature" before we bother folding it.
// Short closings ("Cheers, John") stay inline — folding them would add
// a click for two bytes of saving.
export const _SIG_BLOAT_MIN_CHARS = 200;

// HTML-escape a string by round-tripping through a detached div. Cheap
// and correct (handles all the entities that matter for innerHTML).
export function _esc(text) {
  const div = document.createElement('div');
  div.textContent = text || '';
  // innerHTML leaves quotes alone, and callers use this inside attributes.
  return div.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

const _EMAIL_SUMMARY_ERROR_MESSAGES = Object.freeze({
  email_summary_missing_body: 'No email body to summarize',
  email_summary_not_configured: 'No model configured for email summaries',
  email_summary_empty: 'The model returned an empty summary',
  email_summary_unavailable: 'Failed to summarize',
});

export function _emailSummaryErrorMessage(result) {
  const code = String(result?.error_code || '');
  return _EMAIL_SUMMARY_ERROR_MESSAGES[code] || 'Failed to summarize';
}

export function _renderEmailSummaryError(container, result) {
  const message = container.ownerDocument.createElement('span');
  message.style.color = 'var(--red)';
  message.textContent = _emailSummaryErrorMessage(result);
  container.replaceChildren(message);
}

function _attrEsc(text) {
  return String(text ?? '')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/`/g, '&#96;');
}

function _isDangerousUrl(value) {
  const compact = compactUrlSchemeValue(value);
  return compact.startsWith('javascript:') || compact.startsWith('vbscript:') || compact.startsWith('data:');
}

function _isDangerousSrcset(value) {
  return String(value || '').split(',').some(candidate => _isDangerousUrl(candidate));
}

// Escape + linkify URLs and email addresses. Returns innerHTML-safe markup.
export function _escLinkify(text) {
  const raw = String(text || '');
  // Match raw text once so generated anchors are never linkified again.
  const tokenRe = /\b((?:https?:\/\/|www\.)[^\s<>"']+[^\s<>"'.,;:!?)\]])|\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b/g;
  const parts = [];
  let offset = 0;
  for (const match of raw.matchAll(tokenRe)) {
    parts.push(_esc(raw.slice(offset, match.index)));
    const token = match[0];
    const isUrl = !!match[1];
    const href = isUrl
      ? (token.startsWith('www.') ? `https://${token}` : token)
      : `mailto:${token}`;
    const attrs = isUrl ? ' target="_blank" rel="noopener noreferrer"' : '';
    parts.push(`<a href="${_attrEsc(_esc(href))}"${attrs}>${_esc(token)}</a>`);
    offset = match.index + token.length;
  }
  parts.push(_esc(raw.slice(offset)));
  return parts.join('');
}

// Pull display name out of "Name <email@x>"; fallback to local-part of
// the email; final fallback to the input string.
export function _extractName(addr) {
  const text = String(addr || '').trim();
  const angle = text.match(/^(?:"?([^"<]*)"?\s*)?<([^>]+)>$/);
  if (angle) {
    const display = (angle[1] || '').trim();
    if (display) return display;
    const inner = angle[2].trim();
    return inner.split('@')[0] || inner;
  }
  const localPart = text.split('@')[0];
  return localPart || text;
}

// Parse the "Author <email> · Date" metadata string emitted by the
// server-side thread parser.
export function _parseTurnMeta(meta) {
  if (!meta) return { author: '', email: '', date: '' };
  const m = String(meta);
  const eMatch = m.match(/<([^<>\s]+@[^<>\s]+)>/) ||
                 m.match(/\b([\w.+-]+@[\w.-]+\.[A-Za-z]{2,})\b/);
  const email = eMatch ? eMatch[1].toLowerCase().trim() : '';
  const parts = m.split(/\s+[·•]\s+/);
  let author = '', date = '';
  if (parts.length >= 2) {
    author = _htmlToPlainText(parts[0]).trim();
    date = parts.slice(1).join(' · ').trim();
  } else {
    author = _htmlToPlainText(m).trim();
  }
  // A broken parser turn can stuff the whole quoted body into the metadata.
  // Only keep a date that actually looks like one, and never let a runaway
  // author string push the bubble header outside its container.
  if (!date || date.length > 40 || !/(?:\b(?:19|20)\d{2}\b|\b\d{1,2}:\d{2}\b|\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b)/i.test(date)) {
    // Some quoted headers arrive with the whole reply body merged into the
    // metadata. Recover the first real-looking date from anywhere in the
    // fragment instead of losing the timestamp entirely.
    const candidates = [
      /(?:On\s+)?((?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*[,.]?\s+[A-Z][a-z]+\s+\d{1,2},?\s+(?:19|20)\d{2}(?:\s*(?:at|,)?\s*\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?)?)/i,
      /((?:19|20)\d{2}年\d{1,2}月\d{1,2}日[^\n]{0,24}\d{1,2}:\d{2})/,
      /((?:19|20)\d{2}-\d{2}-\d{2}[T ][^\s]{0,16})/,
      /(\d{1,2}\/\d{1,2}\/\d{4}(?:[^,]{0,20}\d{1,2}:\d{2}(?:\s*(?:AM|PM))?)?)/i,
    ];
    for (const re of candidates) {
      const found = m.match(re);
      if (found && found[1]) { date = found[1].trim(); break; }
    }
    if (date.length > 40) date = date.slice(0, 40).trim();
  }
  author = author.replace(/\s+/g, ' ').trim();
  if (author.length > 80) author = author.slice(0, 80).trimEnd() + '…';
  if (!author) author = email || '';
  return { author, email, date };
}

// Short, locale-aware display string for a chat-bubble timestamp.
// Returns '' for invalid / empty input.
export function _formatBubbleDate(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (!d || isNaN(d.getTime())) return '';
  try {
    return d.toLocaleString(undefined, {
      month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    });
  } catch (_) { return ''; }
}

// Format a raw "to" address string ("Foo <foo@x.com>, bar@y.com") into a
// short, readable list — display names when present, just the local part
// of the email otherwise, and ", +N" once there are more than 2 recipients.
export function _formatRecipients(raw) {
  if (!raw) return '';
  const addrs = String(raw).split(',').map(s => s.trim()).filter(Boolean);
  if (!addrs.length) return '';
  const friendly = addrs.map(a => {
    const m = a.match(/^\s*"?([^"<]+?)"?\s*<[^>]+>\s*$/);
    if (m && m[1].trim()) return m[1].trim();
    const em = a.replace(/[<>]/g, '').trim();
    return em.split('@')[0] || em;
  });
  if (friendly.length === 1) return friendly[0];
  if (friendly.length === 2) return friendly.join(', ');
  return friendly.slice(0, 2).join(', ') + ' +' + (friendly.length - 2);
}

// Deterministic per-sender colour. Same hashing as
// emailInbox.js#_senderColor so a sender's avatar / name colour matches
// across the list view and the bubble reader.
export function _senderColor(name) {
  if (!name) return 'hsl(220, 55%, 65%)';
  const key = String(name).toLowerCase();
  let hash = 2166136261;
  for (let i = 0; i < key.length; i++) {
    hash ^= key.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  const hue = (hash >>> 0) % 360;
  return `hsl(${hue}, 55%, 65%)`;
}

// 1- or 2-letter initials for an avatar bubble. Unicode-friendly.
export function _initials(s) {
  if (!s) return '?';
  const clean = _htmlToPlainText(String(s)).replace(/[^\p{L}\s]/gu, ' ').trim();
  const parts = clean.split(/\s+/).filter(Boolean);
  if (!parts.length) return '?';
  const first = parts[0][0] || '';
  const last = parts.length > 1 ? parts[parts.length - 1][0] : '';
  return (first + last).toUpperCase();
}

// A mail may not carry the ids, classes and data attributes that this page's own
// click handlers and styles look for. Those that mail programs put on signatures
// and quotes stay, because signatureFold.js needs them.
const _MAIL_MARK = /^(?:gmail_[\w-]+|(?:moz|yahoo)[\w-]*|[Ss]ignature|divRplyFwdMsg)$/;
function _keepMailMark(el, name, value) {
  const kept = value.split(/\s+/).filter(token => _MAIL_MARK.test(token)).join(' ');
  if (kept) el.setAttribute(name, kept);
  else el.removeAttribute(name);
}

// HTML sanitizer for rendering remote email bodies. Strips script/iframe/
// form/style/etc., kills `on*` handlers, blocks `javascript:`/`vbscript:`/
// `data:` URLs on every known URL attribute, scrubs inline colour/font/
// position styles so the theme can take over, and wraps highlight-bearing
// inline tags in <mark> so they render legibly across themes.
function _sanitizeHtmlOnce(html) {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  doc.querySelectorAll(
    'script, iframe, object, embed, form, style, link, ' +
    'svg, math, base, meta, noscript, frame, frameset, applet, portal, template'
  ).forEach(el => el.remove());

  const URL_ATTRS = ['href', 'src', 'xlink:href', 'srcset', 'action', 'formaction', 'background', 'poster', 'data'];
  // Strip classes, IDs, data-* attributes, and form/interactive hooks so
  // remote email HTML cannot spoof app delegated click targets (.run-code,
  // .model-endpoint-add-btn, etc.) or clobber DOM lookups.
  const STRIP_ATTRS = new Set([
    'class', 'id', 'name', 'is', 'contenteditable', 'srcdoc',
    'form', 'formaction', 'formmethod', 'formtarget',
    'popovertarget', 'popovertargetaction', 'command', 'commandfor',
  ]);
  // Signature folding looks for these exact mail-client markers.
  const SIGNATURE_IDS = new Set(['Signature', 'signature', 'divRplyFwdMsg']);
  const signatureMarker = (el, name) => {
    if (name === 'class' && el.classList.contains('gmail_signature')) return 'gmail_signature';
    if (name === 'data-smartmail' && el.getAttribute(name) === 'gmail_signature') return 'gmail_signature';
    if (name === 'id' && SIGNATURE_IDS.has(el.id)) return el.id;
    return '';
  };

  const STRIP_CSS_PROPS = ['color', 'background', 'background-color',
                           'font-family', 'font', '-webkit-text-fill-color',
                           'position', 'z-index'];
  const HIGHLIGHT_INLINE_TAGS = new Set(['SPAN', 'FONT', 'EM', 'B', 'I',
                                         'STRONG', 'SMALL', 'U']);
  const HAS_BG_COLOR = /background(?:-color)?\s*:\s*(?!\s*(?:transparent|none|inherit|initial)\b)[^;]+/i;
  const _markedForHighlight = [];

  doc.querySelectorAll('*').forEach(el => {
    for (const attr of [...el.attributes]) {
      const name = attr.name.toLowerCase();
      if (name.startsWith('on')) { el.removeAttribute(attr.name); continue; }
      if (name === 'srcdoc' || name === 'name') { el.removeAttribute(attr.name); continue; }
      if (name === 'id' || name === 'class' || name.startsWith('data-')) {
        _keepMailMark(el, attr.name, attr.value);
        continue;
      }
      if (URL_ATTRS.includes(name) && (name === 'srcset' ? _isDangerousSrcset(attr.value) : _isDangerousUrl(attr.value))) {
        el.removeAttribute(attr.name);
        continue;
      }
    }
    el.removeAttribute('color');
    const bgcolor = el.getAttribute('bgcolor');
    el.removeAttribute('bgcolor');
    el.removeAttribute('face');
    const style = el.getAttribute('style');
    const hadHighlight =
      HIGHLIGHT_INLINE_TAGS.has(el.tagName) &&
      ((style && HAS_BG_COLOR.test(style)) || (bgcolor && bgcolor !== 'transparent'));
    if (hadHighlight) _markedForHighlight.push(el);
    if (style) {
      const kept = style.split(';').map(s => s.trim()).filter(decl => {
        if (!decl) return false;
        const lower = compactUrlSchemeValue(decl);
        if (lower.includes('javascript:') || lower.includes('vbscript:') || lower.includes('data:') || lower.includes('expression(')) return false;
        const prop = decl.split(':', 1)[0].trim().toLowerCase();
        return !STRIP_CSS_PROPS.includes(prop);
      });
      if (kept.length) el.setAttribute('style', kept.join('; '));
      else el.removeAttribute('style');
    }
    if (el.tagName === 'A') {
      el.setAttribute('target', '_blank');
      el.setAttribute('rel', 'noopener noreferrer');
    }
  });

  _markedForHighlight.forEach(el => {
    if (el.tagName === 'MARK' || !el.firstChild) return;
    const mark = doc.createElement('mark');
    while (el.firstChild) mark.appendChild(el.firstChild);
    el.appendChild(mark);
  });

  return doc.body.innerHTML;
}

export function _sanitizeHtml(html) {
  let out = String(html ?? '');
  for (let i = 0; i < 4; i++) {
    const next = _sanitizeHtmlOnce(out);
    if (next === out) break;
    out = next;
  }
  return out;
}
