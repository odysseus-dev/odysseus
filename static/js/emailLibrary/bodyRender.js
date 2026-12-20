// static/js/emailLibrary/bodyRender.js
//
// Turning a fetched message into reader HTML: the plain and threaded body
// paths, inline MIME image handling, and the quote/thread folding that sits on
// top of the detectors in ./signatureFold.js.
//
// Everything here writes into a reader element via innerHTML, so every branch
// that touches server-supplied HTML goes through `_sanitizeHtml` from
// ./utils.js first. `tests/test_security_regressions.py` counts those call
// sites against the raw per-turn HTML reads, package-wide — so do not name that
// property in a comment, or the count stops matching.

import {
  _QUOTE_ICON,
  _SIG_ICON,
  _extractQuoteMeta,
  _extractTurnMetaFromBlockquote,
  _foldSignature,
  _foldSummary,
  _harvestAttribution,
  _isBloatedSig,
  _looksLikeSignature,
} from './signatureFold.js';
import { state } from './state.js';
import {
  _SIG_BLOAT_MIN_CHARS,
  _TALON_ORIG_RE,
  _TALON_WROTE,
  _esc,
  _escLinkify,
  _extractName,
  _formatBubbleDate,
  _formatRecipients,
  _initials,
  _parseTurnMeta,
  _sanitizeHtml,
  _senderColor,
} from './utils.js';

const API_BASE = window.location.origin;

function _bubbleHasMultipleRecipients(data) {
  var myAddress = String(window._myEmailAddress || '').toLowerCase();
  var extract = function(str) {
    return String(str || '').split(',').map(function(item) {
      var m = item.match(/<([^>]+)>/);
      return (m ? m[1] : item).trim().toLowerCase();
    }).filter(function(addr) { return addr && addr !== myAddress; });
  };
  var recipients = new Set(extract(data && data.to).concat(extract(data && data.cc)));
  var from = String(data && data.from_address || '').toLowerCase();
  if (from && from !== myAddress) recipients.add(from);
  return recipients.size > 1;
}

/**
 * Wrap a probable signature block in a collapsed <details> so it stops
 * eating the whole reader. We try, in priority order:
 *   1. Mail-client signature wrappers — Gmail's `gmail_signature` div is
 *      explicit, no guessing required. Same for Apple Mail's data-smartmail.
 *   2. The standard "-- " RFC 3676 sig delimiter.
 *   3. A common closing phrase ("Best regards", "Cheers", etc.) on its own
 *      line — fuzzier, but catches sigs without the dash marker.
 *   4. "Sent from my iPhone/Android" / "Get Outlook for ..." mobile-client
 *      boilerplate.
 * Anything matched gets wrapped from the marker through end-of-body.
 */
/**
 * Render the email body with sig/quote folds. If the backend has cached
 * LLM-detected boundary offsets (data.boundaries), use those for an exact
 * fold based on plain-text positions. Otherwise fall back to the regex
 * detectors. The plain-body branch is always preferred when boundaries
 * exist because the offsets are computed against plain text.
 */
// Global escape hatch — when the server's thread parser misfires (it
// occasionally splits a single reply into two bogus "turns" by treating a
// signature/disclaimer as its own message), the user can flip this off to
// fall back to plain rendering. Survives reloads.
const _BUBBLES_DISABLED_KEY = 'odysseus.email.bubblesDisabled';
// The user can opt out and fall back to plain rendering if the server's
// thread parser misfires. Bubbles are on by default for real threads.
function _bubblesDisabled() {
  try { return localStorage.getItem(_BUBBLES_DISABLED_KEY) === '1'; } catch (_) { return false; }
}
function _setBubblesDisabled(v) {
  try { localStorage.setItem(_BUBBLES_DISABLED_KEY, v ? '1' : '0'); } catch {}
}

export function _renderEmailBody(data) {
  const plain = (typeof data?.body === 'string' && data.body.length) ? data.body : '';
  const folder = String(data?.folder || '').toLowerCase();
  const isSentFolder = folder.includes('sent');
  const fromAddr = String(data?.from_address || '').toLowerCase().trim();
  const isMine = !!fromAddr && _meEmailAddrs().has(fromAddr);

  // Messages authored by the user (Sent folder or self-sent copies in INBOX)
  // are current authored text. Do not let cached boundaries or HTML
  // blockquote parsing hide the whole thing behind "Earlier reply".
  if ((isSentFolder || isMine) && plain) {
    const plainTurns = _renderPlaintextThread(plain);
    if (plainTurns && !/^\s*<details\b/i.test(plainTurns.trim())) {
      return _foldSignature(plainTurns, null);
    }
    return _foldSignature(_escLinkify(plain).replace(/\n/g, '<br>'), null);
  }

  // Prefer the normalized plain-text thread when the message contains
  // explicit reply markers. HTML mail from Outlook/Gmail commonly wraps the
  // same quoted message in several nested blockquotes; feeding that markup
  // to the HTML walker creates phantom chains such as "Earlier reply >
  // Earlier reply > sender". The plain representation has the actual quote
  // levels and gives us one stable fold per real quoted message.
  // Prefer the server-cached thread parse before the plain-text fallback:
  // real reply threads carry both quote markers and richer turns, and the
  // chat-bubble layout is built around those turns.
  const cachedTurns = Array.isArray(data && data.thread_turns) ? data.thread_turns : [];
  const bubbleTurns = cachedTurns.length
    ? cachedTurns
    : [{ level: 0, body_html: (data && data.body_html) || '', meta: null }];
  if (!_bubblesDisabled() && bubbleTurns.length) {
    const bubbleHtml = _renderTurnsAsBubbles(bubbleTurns, data);
    if (bubbleHtml) return bubbleHtml;
    // The parser found turns but they were not a real conversation
    // (signature/disclaimer fragments, empty quote shells, or repeated
    // copies). Fall through to the normal rendering path.
  }

  const hasPlainThreadMarkers = plain && (
    /^\s*>/m.test(plain)
    || /^\s*-{5,}\s*(?:Previous message|Original message)\s*-{5,}\s*$/im.test(plain)
    || /^\s*On\s.+?\s(?:wrote|skrev|schrieb|écrit|escribió)\s*:\s*$/im.test(plain)
  );
  if (hasPlainThreadMarkers) {
    const plainThread = _renderPlaintextThread(plain);
    if (plainThread) return _foldSignature(plainThread, data && data.sender_signature || null);
  }
  const b = data && data.boundaries;
  // Use cached boundaries when present AND we have plain-text body to slice
  if (b && plain && (b.sig_start >= 0 || b.quote_start >= 0)) {
    // Pick the EARLIER of the two as the cut for "everything below this is
    // foldable", but render sig and quote with their own labels.
    let sig = (typeof b.sig_start === 'number' && b.sig_start >= 0) ? b.sig_start : -1;
    let quote = (typeof b.quote_start === 'number' && b.quote_start >= 0) ? b.quote_start : -1;
    // Clamp
    if (sig >= plain.length) sig = -1;
    if (quote >= plain.length) quote = -1;
    let head = plain;
    let sigSection = '';
    let quoteSection = '';
    if (sig >= 0 && quote >= 0) {
      const earlier = Math.min(sig, quote);
      head = plain.slice(0, earlier);
      if (sig < quote) {
        sigSection = plain.slice(sig, quote);
        quoteSection = plain.slice(quote);
      } else {
        quoteSection = plain.slice(quote, sig);
        sigSection = plain.slice(sig);
      }
    } else if (sig >= 0) {
      head = plain.slice(0, sig);
      sigSection = plain.slice(sig);
    } else {
      head = plain.slice(0, quote);
      quoteSection = plain.slice(quote);
    }
    const fmt = (s) => _escLinkify(s).replace(/\n/g, '<br>');
    let out = fmt(head);
    if (quoteSection) {
      out += '<details class="email-quote-fold">'
           + _foldSummary('Earlier thread', _QUOTE_ICON, _extractQuoteMeta(quoteSection))
           + fmt(quoteSection) + '</details>';
    }
    if (sigSection) {
      const sigHtml = fmt(sigSection);
      const sigPlain = sigSection.replace(/\s+/g, ' ').trim();
      const suspicious = /remote image blocked|image blocked|tracking pixel|unsubscribe/i.test(sigPlain);
      const realSignature = !suspicious
        && (sigPlain.length <= 400 || _looksLikeSignature(sigSection));
      if (_isBloatedSig(sigHtml) && realSignature) {
        out += '<details class="email-sig-fold">' + _foldSummary('Signature', _SIG_ICON)
             + sigHtml + '</details>';
      } else {
        // Short closing or a bad boundary — leave inline rather than hide content.
        out += sigHtml;
      }
    }
    return out;
  }
  // Fallback: client-side parse (HTML or plaintext).
  const hintSig = (data && data.sender_signature) || null;
  const isHtml = !!data.body_html;
  let rendered;
  if (isHtml) {
    rendered = _sanitizeEmailBodyHtml(data.body_html);
  } else {
    const plainTurns = _renderPlaintextThread(data.body || '');
    if (plainTurns) return _foldBubbleSignoff(plainTurns, hintSig);
    rendered = _escLinkify(data.body || '').replace(/\n/g, '<br>');
  }
  const threaded = _renderThreadStructure(rendered);
  if (threaded) return _prepareEmailInlineImages(_foldBubbleSignoff(threaded, hintSig));
  return _prepareEmailInlineImages(_foldBubbleSignoff(_foldQuotedReplies(rendered), hintSig));
}

function _emailBodyHasVisibleContent(html) {
  const raw = String(html || '');
  if (!raw.trim()) return false;
  if (/<(?:img|video|audio|iframe|table|hr)\b/i.test(raw)) return true;
  const text = raw
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;|&#160;/gi, ' ')
    .replace(/&[a-z]+;|&#\d+;/gi, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  return text.length > 0;
}

function _emailCalendarLinkHtml(data) {
  const uids = Array.isArray(data && data.calendar_event_uids)
    ? data.calendar_event_uids.map(uid => String(uid || '').trim()).filter(Boolean)
    : [];
  if (!uids.length) return '';
  return `<div class="email-calendar-extracted">`
    + `<span class="email-calendar-extracted-icon" aria-hidden="true"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="17" rx="2"></rect><line x1="8" y1="2" x2="8" y2="6"></line><line x1="16" y1="2" x2="16" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line></svg></span>`
    + `<span>Added to calendar</span>`
    + `<button type="button" class="email-calendar-extracted-open" data-email-calendar-open="${_esc(uids[0])}">Open event</button>`
    + `</div>`;
}

export function _safeRenderEmailBody(data) {
  try {
    const html = _renderEmailBody(data);
    const calendar = _emailCalendarLinkHtml(data);
    if (_emailBodyHasVisibleContent(html)) {
      return calendar + _prepareEmailInlineImages(html);
    }
    const plain = (typeof data?.body === 'string') ? data.body : '';
    if (plain.trim()) return calendar + _escLinkify(plain).replace(/\n/g, '<br>');
    if (data?.body_html && _emailBodyHasVisibleContent(_sanitizeHtml(data.body_html))) {
      return calendar + _prepareEmailInlineImages(_sanitizeEmailBodyHtml(data.body_html));
    }
    return calendar + '<span class="email-body-empty">This message has no text body.</span>';
  } catch (e) {
    console.error('email body render failed:', e);
    const calendar = _emailCalendarLinkHtml(data);
    const plain = (typeof data?.body === 'string') ? data.body : '';
    if (plain.trim()) return calendar + _escLinkify(plain).replace(/\n/g, '<br>');
    if (data?.body_html) return calendar + _prepareEmailInlineImages(_sanitizeEmailBodyHtml(data.body_html));
    return calendar + '<span class="email-body-empty">This message has no text body.</span>';
  }
}

function _prepareEmailInlineImages(html) {
  const raw = String(html || '');
  if (!/<img[\s>]/i.test(raw)) return raw;
  const doc = new DOMParser().parseFromString(`<div>${raw}</div>`, 'text/html');
  const root = doc.body.firstElementChild;
  if (!root) return raw;
  root.querySelectorAll('img').forEach((img, idx) => {
    const src = (img.getAttribute('src') || '').trim();
    const alt = (img.getAttribute('alt') || img.getAttribute('title') || '').trim();
    const isHttp = /^(?:https?:)?\/\//i.test(src);
    const isCid = /^cid:/i.test(src);
    const cid = isCid ? src.replace(/^cid:/i, '').replace(/^<|>$/g, '').trim() : '';
    const label = alt || (isCid ? 'Inline image' : 'Remote image');
    const ph = doc.createElement('span');
    ph.className = 'email-inline-image-placeholder';
    ph.setAttribute('role', 'group');
    ph.setAttribute('aria-label', label);
    if (src) ph.dataset.emailImgSrc = src;
    if (cid) ph.dataset.emailImgCid = cid;
    ph.innerHTML = `
      <span class="email-inline-image-skeleton">
        <span class="email-inline-image-icon">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/></svg>
        </span>
      </span>
      <span class="email-inline-image-info">
        <span class="email-inline-image-title">${_esc(label)}</span>
        <span class="email-inline-image-sub">${isHttp ? 'Remote image blocked' : isCid ? 'Inline image hidden' : 'Image unavailable'}</span>
      </span>
      <span class="email-inline-image-actions">
        ${isHttp ? `<a class="email-inline-image-btn email-inline-image-download-btn" href="${_esc(src)}" target="_blank" rel="noopener noreferrer" download title="Download" aria-label="Download"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></a>` : ''}
        ${isCid ? `<button type="button" class="email-inline-image-btn email-inline-image-download-btn" data-email-img-download="${idx}" title="Download" aria-label="Download"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></button>` : ''}
      </span>
    `;
    img.replaceWith(ph);
  });
  return root.innerHTML;
}

export function _wireEmailInlineImages(reader) {
  if (!reader) return;
  const placeholders = Array.from(reader.querySelectorAll('.email-inline-image-placeholder'));
  const visiblePlaceholders = placeholders.filter(ph => (
    ph.isConnected &&
    (ph.dataset.emailImgSrc || ph.dataset.emailImgCid) &&
    getComputedStyle(ph).display !== 'none'
  ));
  const autoLoadInlineImages = state._libViewInlineImages !== false;
  // "Show" means load every image automatically; "Hide" means leave
  // placeholders until the user chooses Load all for this message.
  const manualPlaceholders = autoLoadInlineImages ? [] : visiblePlaceholders;
  reader.querySelector('.email-inline-image-load-all')?.remove();
  const loadPlaceholder = (ph) => {
    if (!ph || !ph.isConnected) return;
    const src = (ph.dataset.emailImgSrc || '').trim();
    const cid = (ph.dataset.emailImgCid || '').trim();
    const ctxRoot = reader.dataset?.emailUid
      ? reader
      : ph.closest('[data-email-uid]') || reader.closest?.('[data-email-uid]');
    const folder = ctxRoot?.dataset?.emailFolder || reader.dataset?.emailFolder || state._libFolder || 'INBOX';
    const account = ctxRoot?.dataset?.emailAccount || reader.dataset?.emailAccount || state._libAccountId || '';
    const uid = ctxRoot?.dataset?.emailUid || reader.dataset?.emailUid || '';
    const inlineUrl = () => {
      if (!uid || !cid) return '';
      const params = new URLSearchParams({ cid, folder });
      if (account) params.set('account_id', account);
      return `${API_BASE}/api/email/inline-image/${encodeURIComponent(uid)}?${params.toString()}`;
    };
    const isRemoteImage = /^(?:https?:)?\/\//i.test(src);
    const isCidImage = !!cid && !isRemoteImage;
    const remoteSrc = isRemoteImage ? (src.startsWith('//') ? `https:${src}` : src) : '';
    const loadSrc = isRemoteImage ? remoteSrc : inlineUrl();
    if (!loadSrc || ph.classList.contains('is-loading')) return;
    ph.classList.remove('is-error');
    ph.classList.add('is-loading');
    const sub = ph.querySelector('.email-inline-image-sub');
    if (sub) sub.textContent = 'Loading image...';
    const actions = ph.querySelector('.email-inline-image-actions');
    if (actions) actions.style.display = 'none';
    const img = document.createElement('img');
    img.className = 'email-inline-image-loaded';
    img.alt = ph.querySelector('.email-inline-image-title')?.textContent || 'Loaded email image';
    img.loading = 'eager';
    img.referrerPolicy = 'no-referrer';
    let settled = false;
    let objectUrl = '';
    let frame = null;
    let directFallbackUsed = false;
    const ensureFrame = () => {
      if (frame) return frame;
      frame = document.createElement('span');
      frame.className = 'email-inline-image-frame is-loading';
      frame.appendChild(img);
      if (ph.isConnected) ph.replaceWith(frame);
      return frame;
    };
    const showLoaded = () => {
      if (settled) return;
      settled = true;
      if (frame) frame.classList.remove('is-loading');
      img.classList.add('is-visible');
    };
    const showError = (err) => {
      if (settled) return;
      settled = true;
      if (frame?.isConnected) frame.replaceWith(ph);
      ph.classList.remove('is-loading');
      ph.classList.add('is-error');
      ph.dataset.emailImgAutoRequested = '0';
      if (sub) sub.textContent = err?.message ? `Image failed: ${err.message}` : 'Image failed to load';
      if (actions) actions.style.display = '';
      if (objectUrl) {
        try { URL.revokeObjectURL(objectUrl); } catch {}
      }
    };
    const loadDirect = () => {
      directFallbackUsed = true;
      ensureFrame();
      img.src = loadSrc;
      if (img.complete && img.naturalWidth > 0) showLoaded();
    };
    img.addEventListener('load', showLoaded, { once: true });
    img.addEventListener('error', () => {
      if (!directFallbackUsed && objectUrl && isCidImage) {
        try { URL.revokeObjectURL(objectUrl); } catch {}
        objectUrl = '';
        loadDirect();
        return;
      }
      showError();
    }, { once: true });
    if (isCidImage || isRemoteImage) {
      loadDirect();
      setTimeout(() => {
        if (!settled && frame) {
          frame.classList.add('is-loading');
        }
      }, 12000);
      return;
    }
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 20000);
    fetch(loadSrc, { credentials: 'same-origin', signal: controller.signal })
      .then(async res => {
        clearTimeout(timeoutId);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        if (!blob || !blob.size) throw new Error('Empty image');
        const type = blob.type && blob.type.startsWith('image/') ? blob.type : 'image/png';
        objectUrl = URL.createObjectURL(blob.type === type ? blob : new Blob([blob], { type }));
        ensureFrame();
        img.src = objectUrl;
        if (img.complete && img.naturalWidth > 0) showLoaded();
        if (!settled && typeof img.decode === 'function') {
          img.decode().then(showLoaded).catch(() => {
            if (img.complete && img.naturalWidth === 0) showError();
          });
        }
      })
      .catch(err => {
        clearTimeout(timeoutId);
        showError(err?.name === 'AbortError' ? new Error('request timed out') : err);
      });
    setTimeout(() => {
      if (!settled && !frame) {
        ph.classList.remove('is-loading');
        if (sub) sub.textContent = 'Still loading...';
        if (actions) actions.style.display = '';
      }
    }, 12000);
  };
  if (manualPlaceholders.length) {
    const bar = document.createElement('div');
    bar.className = 'email-inline-image-load-all';
    const label = autoLoadInlineImages
      ? `${manualPlaceholders.length} external image${manualPlaceholders.length === 1 ? '' : 's'} blocked`
      : `${manualPlaceholders.length} hidden inline image${manualPlaceholders.length === 1 ? '' : 's'}`;
    bar.innerHTML = `
      <span>${label}</span>
      <button type="button" data-email-img-dismiss-all>Dismiss</button>
      <button type="button" data-email-img-load-all>Load all</button>
    `;
    bar.querySelector('[data-email-img-load-all]')?.addEventListener('click', ev => {
      ev.preventDefault();
      ev.stopPropagation();
      bar.remove();
      manualPlaceholders.forEach(loadPlaceholder);
    });
    bar.querySelector('[data-email-img-dismiss-all]')?.addEventListener('click', ev => {
      ev.preventDefault();
      ev.stopPropagation();
      bar.remove();
      manualPlaceholders.forEach(ph => ph.remove());
      // Dismiss only clears this message's blocked images. Changing the
      // account-wide Show Inline Images preference here made the settings
      // switch flip itself and confused the on/off behaviour.
    });
    const bodyHost = reader.querySelector('.email-reader-body') || reader;
    bodyHost.insertBefore(bar, bodyHost.firstChild);
  }
  placeholders.forEach(ph => {
    if (ph.dataset.wired !== '1') {
      ph.dataset.wired = '1';
      const src = (ph.dataset.emailImgSrc || '').trim();
      const cid = (ph.dataset.emailImgCid || '').trim();
      const ctxRoot = reader.dataset?.emailUid
        ? reader
        : ph.closest('[data-email-uid]') || reader.closest?.('[data-email-uid]');
      const folder = ctxRoot?.dataset?.emailFolder || reader.dataset?.emailFolder || state._libFolder || 'INBOX';
      const account = ctxRoot?.dataset?.emailAccount || reader.dataset?.emailAccount || state._libAccountId || '';
      const uid = ctxRoot?.dataset?.emailUid || reader.dataset?.emailUid || '';
      const inlineUrl = () => {
        if (!uid || !cid) return '';
        const params = new URLSearchParams({ cid, folder });
        if (account) params.set('account_id', account);
        return `${API_BASE}/api/email/inline-image/${encodeURIComponent(uid)}?${params.toString()}`;
      };
      ph.querySelector('[data-email-img-download]')?.addEventListener('click', (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        const url = inlineUrl();
        if (!url) return;
        const a = document.createElement('a');
        a.href = url;
        a.download = 'inline-image';
        document.body.appendChild(a);
        a.click();
        a.remove();
      });
    }
    const cid = (ph.dataset.emailImgCid || '').trim();
    const src = (ph.dataset.emailImgSrc || '').trim();
    const canRetry = ph.dataset.emailImgAutoRequested !== '1' || ph.classList.contains('is-error');
    if (autoLoadInlineImages && (cid || src) && ph.isConnected && canRetry) {
      ph.dataset.emailImgAutoRequested = '1';
      ph.classList.remove('is-error');
      loadPlaceholder(ph);
    }
  });
}

// ── Chat-bubble rendering for email threads ──
// Each parsed turn renders as a chat bubble. Bubbles for the active
// account's outgoing replies align right; everyone else aligns left.
// Order is reversed so the oldest message sits at the top of the
// conversation and the newest (the message currently being read) sits
// at the bottom — matches the mental model people have from chat.

function _meEmailAddrs() {
  const set = new Set();
  for (const a of (state._libAccounts || [])) {
    if (a && a.from_address) set.add(String(a.from_address).toLowerCase().trim());
    if (a && a.imap_user) set.add(String(a.imap_user).toLowerCase().trim());
  }
  return set;
}

function _meNameSet() {
  const set = new Set();
  for (const a of (state._libAccounts || [])) {
    for (const value of [a && a.display_name, a && a.from_name, a && a.name]) {
      const text = String(value || '').trim().toLowerCase();
      if (text && !text.includes('@')) set.add(text);
    }
    for (const value of [a && a.from_address, a && a.imap_user]) {
      const local = String(value || '').split('@')[0].trim().toLowerCase();
      if (local) set.add(local);
    }
  }
  return set;
}

function _bodySignatureMine(html, names) {
  if (!names || !names.size) return false;
  const text = String(html || '')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/(?:p|div|li|tr|h[1-6])>/gi, '\n')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;|&#160;/gi, ' ')
    .replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/[ \t]+/g, ' ')
    .replace(/\n\s*\n+/g, '\n');
  const quote = text.search(/(?:-{3,}\s*(?:Previous|Original)\s+message|On\s[\s\S]{0,220}?\bwrote:|From\s*:)/i);
  const head = quote > 0 ? text.slice(0, quote) : text;
  const tail = head.slice(-700);
  for (const name of names) {
    if (!name) continue;
    const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const closing = new RegExp(`(?:Best|Thanks|Thank you|Regards|Cheers|Sincerely|Warm regards|Many thanks|Take care)\\s*[,!.]?\\s*${escaped}\\b`, 'i');
    if (closing.test(tail)) return true;
  }
  return false;
}

function _looksLikeMineName(author, names) {
  const key = String(author || '').trim().toLowerCase();
  if (!key) return false;
  for (const name of names) {
    if (!name) continue;
    if (key === name || key.startsWith(name + ' ') || name.startsWith(key + ' ')) return true;
  }
  return false;
}

// _parseTurnMeta / _formatBubbleDate / _formatRecipients / _senderColor /
// _initials live in ./emailLibrary/utils.js

function _bubbleTurnHasContent(turn) {
  const html = String(turn && turn.body_html || '').trim();
  if (!html) return false;
  if (/<(?:img|video|audio|table|hr)\b/i.test(html)) return true;
  const text = html
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;|&#160;/gi, ' ')
    .replace(/&[a-z]+;|&#\d+;/gi, ' ')
    .replace(/https?:\/\/\S+/gi, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  if (text.length >= 2) {
    // Attribution-only parser fragments ("On … wrote:" / "2026年… <a@b>:")
    // are not real message bodies.
    if (/^(?:On\s.+?\s(?:wrote|écrit|escribió|schrieb|skrev|schreef)\s*:|\d{4}[年/.-]\d{1,2}[月/.-]\d{1,2}.*\d{1,2}:\d{2}.*:?)$/i.test(text)) return false;
    if (/^(?:From|Sent|To|Cc|Bcc|Subject)\s*:/i.test(text)) return false;
    if (/^[-_—–\s]{12,}$/.test(text)) return false;
    return true;
  }
  return false;
}

function _linkifyBareUrlsInHtml(html) {
  const raw = String(html || '');
  if (!/(?:https?:\/\/|www\.)/i.test(raw)) return raw;
  try {
    const doc = new DOMParser().parseFromString(
      `<div id="__email_linkify_host">${raw}</div>`, 'text/html');
    const root = doc.getElementById('__email_linkify_host');
    if (!root) return raw;
    const SHOW_TEXT = (globalThis.NodeFilter && globalThis.NodeFilter.SHOW_TEXT) || 4;
    const walker = doc.createTreeWalker(root, SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const parent = node.parentElement;
      if (!parent || parent.closest('a, script, style, textarea')) continue;
      const text = node.nodeValue || '';
      const re = /\b((?:https?:\/\/|www\.)[^\s<>"']+[^\s<>"'.,;:!?)\]])/gi;
      const matches = Array.from(text.matchAll(re));
      if (!matches.length) continue;
      const frag = doc.createDocumentFragment();
      let offset = 0;
      for (const match of matches) {
        const token = match[0];
        frag.appendChild(doc.createTextNode(text.slice(offset, match.index)));
        const anchor = doc.createElement('a');
        anchor.href = token.startsWith('www.') ? `https://${token}` : token;
        anchor.textContent = token;
        anchor.target = '_blank';
        anchor.rel = 'noopener noreferrer';
        frag.appendChild(anchor);
        offset = match.index + token.length;
      }
      frag.appendChild(doc.createTextNode(text.slice(offset)));
      node.parentNode.replaceChild(frag, node);
    }
    return root.innerHTML;
  } catch (_) {
    return raw;
  }
}

function _sanitizeEmailBodyHtml(html) {
  return _linkifyBareUrlsInHtml(_sanitizeHtml(html || ''));
}

function _bubbleBodyHtml(html) {
  return _sanitizeEmailBodyHtml(html || '').replace(/(?:&nbsp;|&#160;|\u00a0){2,}/gi, ' ');
}

function _stripBubbleSeparators(html) {
  return String(html || '').replace(
    /(?:<br\s*\/?>|\n)?\s*-{3,}\s*(?:Previous|Original)\s+message\s*-{3,}\s*(?:<br\s*\/?>|\n)?/gi,
    '',
  );
}

function _foldLeadingSignature(html) {
  try {
    const doc = new DOMParser().parseFromString(`<div id="__lead">${html}</div>`, 'text/html');
    const root = doc.getElementById('__lead');
    if (!root) return html;
    const nodes = Array.from(root.childNodes);
    let prefix = '';
    let splitAt = -1;
    for (let i = 0; i < nodes.length; i++) {
      const text = (nodes[i].textContent || '').replace(/\s+/g, ' ').trim();
      if (!text) continue;
      if (/^(?:Dear|Hi|Hello|Hey|お世話になって|ご返信ありがとう|拝啓)/i.test(text)) {
        splitAt = i;
        break;
      }
      prefix += ' ' + text;
    }
    const prefixText = prefix.trim();
    if (splitAt <= 0 || prefixText.length < 80) return html;
    const looksSignature = /@|https?:\/\/|www\.|(?:tel|phone|mobile|cell|fax)\s*[:：]|〒|\b(?:株式会社|company|corporation)\b/i.test(prefixText);
    if (!looksSignature) return html;
    const det = doc.createElement('details');
    det.className = 'email-sig-fold email-sig-header-fold';
    det.innerHTML = _foldSummary('Header', _SIG_ICON);
    root.insertBefore(det, nodes[splitAt]);
    for (let i = 0; i < splitAt; i++) det.appendChild(nodes[i]);
    return root.innerHTML;
  } catch (_) {
    return html;
  }
}

function _foldBubbleSignoff(html, hintSig) {
  const text = _foldLeadingSignature(_stripBubbleSeparators(html));
  const quote = text.match(/(?:-{3,}\s*(?:Previous|Original)\s+message\s*-{3,}|On\s[\s\S]{0,300}?\bwrote:|From\s*:)/i);
  const idx = quote ? quote.index : text.length;
  const head = _stripBubbleSeparators(text.slice(0, idx));
  const tail = _stripBubbleSeparators(text.slice(idx));
  const foldedQuote = tail
    ? '<details class="email-quote-fold">'
      + _foldSummary('Earlier thread', _QUOTE_ICON, _extractQuoteMeta(tail))
      + tail + '</details>'
    : '';
  return _foldSignature(head, hintSig, { minSigChars: 2 }) + foldedQuote;
}

if (typeof document !== 'undefined' && !window.__emailCalendarOpenBound) {
  window.__emailCalendarOpenBound = true;
  document.addEventListener('click', (ev) => {
    const btn = ev.target.closest && ev.target.closest('[data-email-calendar-open]');
    if (!btn) return;
    ev.preventDefault();
    ev.stopPropagation();
    const uid = btn.dataset.emailCalendarOpen || '';
    if (!uid) return;
    import('../calendar.js?v=20261211emailsource1').then((mod) => {
      const open = mod.openCalendarTo || (mod.default && mod.default.openCalendarTo);
      if (open) open(uid);
    }).catch(() => {});
  }, true);
}

if (typeof document !== 'undefined' && !window.__emailBubbleCollapseBound) {
  window.__emailBubbleCollapseBound = true;
  const closeTips = (except) => {
    document.querySelectorAll('.email-bubble-author.show-tip, .email-bubble-avatar.show-tip').forEach((el) => {
      if (el !== except) el.classList.remove('show-tip');
    });
  };
  const toggleTip = (el) => {
    const show = !el.classList.contains('show-tip');
    closeTips();
    if (show) el.classList.add('show-tip');
    return show;
  };
  const toggleBubble = (head) => {
    const bubble = head.closest('.email-bubble');
    if (!bubble) return;
    const collapsed = bubble.classList.toggle('email-bubble-collapsed');
    bubble.querySelectorAll('.email-bubble-author').forEach((author) => {
      author.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    });
    closeTips();
  };
  document.addEventListener('click', (ev) => {
    const target = ev.target;
    const author = target.closest && target.closest('.email-bubble-author, .email-bubble-avatar');
    if (author) {
      ev.preventDefault();
      ev.stopPropagation();
      toggleTip(author);
      return;
    }
    const head = target.closest && target.closest('.email-bubble-head');
    if (head) {
      ev.preventDefault();
      ev.stopPropagation();
      toggleBubble(head);
      return;
    }
    closeTips();
  }, true);
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') {
      closeTips();
      return;
    }
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    const author = ev.target.closest && ev.target.closest('.email-bubble-author, .email-bubble-avatar');
    if (!author) return;
    ev.preventDefault();
    toggleTip(author);
  }, true);
}

function _renderTurnsAsBubbles(turns, data) {
  if (!Array.isArray(turns) || !turns.length) return '';
  const mineSet = _meEmailAddrs();
  const mineNames = _meNameSet();
  const lvl0Email = String(data && data.from_address || '').toLowerCase().trim();
  const lvl0Author = (data && (data.from_name || data.from_address)) || '';
  const lvl0Mine = (!!lvl0Email && mineSet.has(lvl0Email))
    || _looksLikeMineName(lvl0Author, mineNames);
  const lvl0Date = _formatBubbleDate(data && data.date);

  // Turns arrive shallow→deep (level 0 = latest reply, deeper levels =
  // older quoted material), so keep that order: latest message on top.
  let ordered = turns.slice().filter(_bubbleTurnHasContent);
  // Parser output can be all quote wrappers even though the message has a
  // real body. Fall back to the whole message as one bubble.
  if (!ordered.length) {
    const fallbackHtml = String(data && data.body_html || '').trim()
      || (data && data.body ? _escLinkify(data.body).replace(/\n/g, '<br>') : '');
    if (_bubbleTurnHasContent({ body_html: fallbackHtml })) {
      ordered = [{ level: 0, body_html: fallbackHtml, meta: null }];
    }
  }
  if (ordered.length < 1) return '';

  let bubbleActionsAdded = false;
  const rows = ordered.map((t, i) => {
    let isMine, author, date, email = '';
    if (t.level === 0) {
      isMine = lvl0Mine;
      author = lvl0Author || 'Me';
      date = lvl0Date;
      email = lvl0Email;
    } else {
      const p = _parseTurnMeta(t.meta || '');
      email = p.email || '';
      isMine = (!!p.email && mineSet.has(p.email))
        || _looksLikeMineName(p.author, mineNames)
        || _bodySignatureMine(t.body_html, mineNames);
      author = p.author || (t.meta || 'Earlier reply');
      date = p.date;
      // Broken quote metadata can repeat the current sender for an older
      // turn. In a two-message exchange the other turn is the recipient.
      if (!p.email && ordered.length === 2 && lvl0Author
          && author.toLowerCase() === String(lvl0Author).toLowerCase()) {
        const other = String(data && data.to || '')
          .split(',').map(v => v.trim()).find(Boolean);
        const otherEmail = (String(other || '').match(/[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}/) || [''])[0].toLowerCase();
        if (otherEmail && otherEmail !== String(lvl0Email || '').toLowerCase()) {
          author = _extractName(other);
          if (author) author = author.charAt(0).toUpperCase() + author.slice(1);
          isMine = mineSet.has(otherEmail);
        }
      }
    }
    const side = isMine ? 'mine' : 'theirs';
    const latestTag = (i === 0 && ordered.length > 1)
      ? `<span class="email-bubble-latest">(latest)</span>`
      : '';
    const initials = _initials(author);
    const color = _senderColor(author || (t.level === 0 ? lvl0Email : ''));
    const fullNameText = String(author || '').trim();
    const fullNameAttr = _esc(fullNameText).replace(/"/g, '&quot;');
    const tipText = email ? `${fullNameText} \u00b7 ${email}` : fullNameText;
    const tipAttr = _esc(tipText).replace(/"/g, '&quot;');
    const head =
      `<div class="email-bubble-head">`
      + `<span class="email-bubble-author" style="--sender-color:${color};color:${color}" title="${fullNameAttr}" data-fullname="${fullNameAttr}" data-tip="${tipAttr}" tabindex="0" role="button" aria-expanded="true">From: ${_esc(author)}</span>`
      + (date ? `<span class="email-bubble-date">${_esc(date)}</span>` : '')
      + latestTag
      + `<span class="email-bubble-chevron" aria-hidden="true"><svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg></span>`
      + `</div>`;
    const avatar = `<div class="email-bubble-avatar" role="img" aria-label="${fullNameAttr}" title="${fullNameAttr}" data-fullname="${fullNameAttr}" data-tip="${tipAttr}" tabindex="0" style="background:${color}">${_esc(initials)}</div>`;
    const bodyHtml = _foldBubbleSignoff(
      _bubbleBodyHtml(t.body_html || ''),
      t.level === 0 ? (data && data.sender_signature || null) : null,
    );
    const showBubbleActions = !isMine && !bubbleActionsAdded;
    if (showBubbleActions) bubbleActionsAdded = true;
    const bubbleActions = showBubbleActions
      ? `<div class="email-bubble-actions" role="group" aria-label="Reply actions">`
        + `<button type="button" class="email-bubble-action email-bubble-action-ai" data-act="ai-reply" title="AI reply" aria-label="AI reply"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 0L14.59 8.41L23 12L14.59 15.59L12 24L9.41 15.59L1 12L9.41 8.41Z"/></svg></button>`
        + `<button type="button" class="email-bubble-action" data-act="reply" title="Reply" aria-label="Reply"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 17 4 12 9 7"/><path d="M20 18v-2a4 4 0 0 0-4-4H4"/></svg></button>`
        + (_bubbleHasMultipleRecipients(data) ? `<button type="button" class="email-bubble-action" data-act="reply-all" title="Reply all" aria-label="Reply all"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="7 17 2 12 7 7"/><polyline points="12 17 7 12 12 7"/><path d="M22 18v-2a4 4 0 0 0-4-4H7"/></svg></button>` : '')
        + `<button type="button" class="email-bubble-action" data-act="forward" title="Forward" aria-label="Forward"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 17 20 12 15 7"/><path d="M4 18v-2a4 4 0 0 1 4-4h12"/></svg></button>`
        + `</div>`
      : '';
    return (
      `<div class="email-bubble-row email-bubble-${side}" style="--bubble-accent:${color}">`
      + (isMine ? '' : avatar)
      + `<div class="email-bubble">`
      +   head
      +   `<div class="email-bubble-body">${bodyHtml}</div>`
      +   bubbleActions
      + `</div>`
      + (isMine ? avatar : '')
      + `</div>`
    );
  });
  return `<div class="email-bubbles">${rows.join('')}</div>`;
}

/**
 * Render server-cached thread turns (list of {level, body_html, meta})
 * into the same nested-card structure the client-side parser produces.
 */
function _renderTurnsFromServer(turns) {
  if (!Array.isArray(turns) || !turns.length) return '';
  let out = '';
  const stack = []; // [{ level, html }]
  const wrap = (t) =>
    `<details class="email-thread-turn email-quote-fold">`
    + _foldSummary('Earlier reply', _QUOTE_ICON, t.meta || '')
    + `<div class="email-thread-turn-body">${t.html}</div>`
    + '</details>';

  for (const t of turns) {
    if (t.level === 0) {
      while (stack.length) {
        const top = stack.pop();
        const w = wrap(top);
        if (stack.length) stack[stack.length - 1].html += w; else out += w;
      }
      out += _sanitizeEmailBodyHtml(t.body_html || '');
    } else {
      while (stack.length && stack[stack.length - 1].level > t.level) {
        const top = stack.pop();
        const w = wrap(top);
        if (stack.length) stack[stack.length - 1].html += w; else out += w;
      }
      if (!stack.length || stack[stack.length - 1].level < t.level) {
        stack.push({ level: t.level, meta: t.meta, html: _sanitizeEmailBodyHtml(t.body_html || '') });
      } else {
        stack[stack.length - 1].html += _sanitizeEmailBodyHtml(t.body_html || '');
        if (t.meta && !stack[stack.length - 1].meta) {
          stack[stack.length - 1].meta = t.meta;
        }
      }
    }
  }
  while (stack.length) {
    const top = stack.pop();
    const w = wrap(top);
    if (stack.length) stack[stack.length - 1].html += w; else out += w;
  }
  // Mark the bottom-most fold for rounded corners.
  const lastIdx = out.lastIndexOf('<details class="email-thread-turn email-quote-fold"');
  if (lastIdx >= 0) {
    out = out.slice(0, lastIdx)
        + out.slice(lastIdx).replace(
            'email-thread-turn email-quote-fold"',
            'email-thread-turn email-quote-fold last-fold"'
          );
  }
  return out;
}

/**
 * Parse an email body's reply chain into a stack of turn-cards.
 * Each turn = { author, date, bodyHtml, nested[] } where the body is
 * everything UP TO the next quote boundary, and `nested` is the sub-thread
 * inside (recursively parsed). Returns null if the email has no quoted
 * thread to parse (single message, no folds needed).
 */
// ── Talon-inspired multilingual quote-detection patterns ──
// Sources:
//   github.com/mailgun/talon (HTML/text quote detection)
//   github.com/crisp-oss/email-reply-parser (locale list)
//
// _TALON_* / _SIG_BLOAT_MIN_CHARS live in ./emailLibrary/utils.js
// _SIG_ICON / _QUOTE_ICON live in ./emailLibrary/signatureFold.js

function _renderThreadStructure(html) {
  if (!html || typeof html !== 'string' || html.length > 200000) return null;
  let doc;
  try { doc = new DOMParser().parseFromString(`<div id="__t">${html}</div>`, 'text/html'); }
  catch { return null; }
  const root = doc.getElementById('__t');
  if (!root) return null;

  // Find top-level blockquotes (not nested inside another blockquote).
  const tops = Array.from(root.querySelectorAll('blockquote')).filter(b =>
    !b.parentElement.closest('blockquote')
  );
  if (!tops.length) return null;

  // Build the current-message body: everything in root up to the first
  // top-level blockquote, minus the "On <date>, <author> wrote:" attribution
  // line that introduces it.
  const head = doc.createElement('div');
  let cursor = root.firstChild;
  while (cursor && cursor !== tops[0]) {
    const next = cursor.nextSibling;
    head.appendChild(cursor);
    cursor = next;
  }
  // Strip trailing "On <date>, <name> wrote:" / Outlook-style attribution
  // from `head` since the same info will appear in the turn header.
  let attribution = _harvestAttribution(head);

  // Recursively parse each top-level blockquote into a turn (and its nested chain).
  const turnsHtml = [];
  for (let i = 0; i < tops.length; i++) {
    const bq = tops[i];
    // The blockquote may have an Outlook-style "From: / Sent: / Subject:"
    // header inside as the first text. Extract that as the turn meta.
    const meta = _extractTurnMetaFromBlockquote(bq) || attribution || _extractQuoteMeta(bq.innerHTML);
    const innerHtml = bq.innerHTML;

    // Heuristic: if a blockquote has no detectable attribution (no "From:",
    // no "On <date>... wrote:") AND its content matches signature-style
    // patterns (corporate disclaimer, "registered in", legal notices, just
    // a name + title), treat it as a Signature fold instead of an Earlier
    // Reply. This stops mail clients that wrap signatures in <blockquote>
    // from making the signature appear as a phantom prior email.
    if (!meta && _looksLikeSignature(innerHtml)) {
      turnsHtml.push(
        '<details class="email-sig-fold">'
        + _foldSummary('Signature', _SIG_ICON)
        + `<div class="email-sig-body">${innerHtml}</div>`
        + '</details>'
      );
      attribution = null;
      continue;
    }

    // Recursively render the inside of this blockquote (which may contain
    // its own nested blockquotes representing earlier replies).
    const nested = _renderThreadStructure(innerHtml);
    const bodyHtml = nested || innerHtml;
    const isLast = i === tops.length - 1;
    turnsHtml.push(
      `<details class="email-thread-turn email-quote-fold${isLast ? ' last-fold' : ''}">`
        + _foldSummary('Earlier reply', _QUOTE_ICON, meta || '')
        + `<div class="email-thread-turn-body">${bodyHtml}</div>`
      + '</details>'
    );
    // Only the first turn uses the harvested attribution; deeper turns
    // get their own from inside the blockquote.
    attribution = null;
  }

  return head.innerHTML + turnsHtml.join('');
}

// Looks like a signature / corporate disclaimer rather than a quoted email.
// Used to demote attribution-less blockquotes that some senders wrap their
// sig+disclaimer in (Outlook, EY, big firms) from "Earlier reply" to a
// proper Signature fold. Conservative — only fires when there's no quoted
// reply markers AND it matches strong corporate-noise phrases.
// _looksLikeSignature / _harvestAttribution / _extractTurnMetaFromBlockquote
// live in ./emailLibrary/signatureFold.js

/**
 * Wrap any quoted reply chain in a collapsed <details> so deep email threads
 * don't dominate the reader. Detects:
 *   - <blockquote> tags (Gmail / native quoted replies)
 *   - Outlook-style "From: ... Sent: ... To: ... Subject: ..." headers
 * Each gets its own "Earlier thread" toggle.
 */
/**
 * Parse a plaintext email body into stacked turn-cards by walking
 * `> ` quote-prefix levels and Outlook-style "On X wrote:" / Original-Message
 * boundaries. Returns rendered HTML, or null when there's no quoted content
 * (caller falls back to flat rendering).
 *
 * Mirrors talon's `extract_from_plain` and email-reply-parser fragments:
 *   1. Lines starting with one or more `>` chars are quoted (level = count of >).
 *   2. Increasing the level opens a deeper turn (nested reply).
 *   3. `-----Original Message-----` and `On <date>, <name> wrote:` start a
 *      new turn even without `>`.
 *   4. The leading non-quoted segment is the current message.
 */
function _renderPlaintextThread(text) {
  if (!text || typeof text !== 'string' || text.length > 200000) return null;
  const lines = text.split(/\r?\n/);
  const levels = lines.map(l => {
    const m = l.match(/^((?:>\s?)+)/);
    return m ? (m[1].match(/>/g) || []).length : 0;
  });
  const hasQuotes = levels.some(l => l > 0);
  const attribLineRe = new RegExp(`(?:^|\\n)\\s*On\\s.+?\\s${_TALON_WROTE}\\s*:\\s*$`, 'im');
  const hasAttrib = attribLineRe.test(text) || _TALON_ORIG_RE.test(text);
  if (!hasQuotes && !hasAttrib) return null;

  const turns = [];
  let buf = [];
  let curLevel = 0;
  let pendingMeta = null;
  const flush = () => {
    if (!buf.length) return;
    const t = buf.join('\n').trimEnd();
    if (t || curLevel > 0) turns.push({ level: curLevel, text: t, meta: pendingMeta });
    buf = [];
    pendingMeta = null;
  };
  for (let i = 0; i < lines.length; i++) {
    const lvl = levels[i];
    const raw = lines[i];
    const stripped = lvl > 0 ? raw.replace(/^(?:>\s?)+/, '') : raw;
    const isSeparatorLine = lvl === 0 && /^-{5,}\s*Previous message\s*-{5,}$/i.test(raw.trim());
    const isAttribLine = lvl === 0
      && (new RegExp(`^\\s*On\\s.+?\\s${_TALON_WROTE}\\s*:\\s*$`, 'i').test(raw)
          || _TALON_ORIG_RE.test('\n' + raw));
    if (isSeparatorLine || isAttribLine) {
      flush();
      pendingMeta = isSeparatorLine ? null : (_extractQuoteMeta(raw) || raw.trim());
      curLevel = 1;
      continue;
    }
    if (lvl !== curLevel) {
      flush();
      curLevel = lvl;
    }
    buf.push(stripped);
  }
  flush();

  if (!turns.length || (turns.length === 1 && turns[0].level === 0)) return null;

  const fmt = s => _escLinkify(s).replace(/\n/g, '<br>');
  let out = '';
  const stack = [];
  const wrapTurn = (t) =>
    `<details class="email-thread-turn email-quote-fold">`
    + _foldSummary('Earlier reply', _QUOTE_ICON, t.meta || '')
    + `<div class="email-thread-turn-body">${t.html}</div>`
    + '</details>';

  for (const t of turns) {
    if (t.level === 0) {
      while (stack.length) {
        const top = stack.pop();
        const wrapped = wrapTurn(top);
        if (stack.length) stack[stack.length - 1].html += wrapped; else out += wrapped;
      }
      out += fmt(t.text);
    } else {
      while (stack.length && stack[stack.length - 1].level > t.level) {
        const top = stack.pop();
        const wrapped = wrapTurn(top);
        if (stack.length) stack[stack.length - 1].html += wrapped; else out += wrapped;
      }
      if (!stack.length || stack[stack.length - 1].level < t.level) {
        stack.push({ level: t.level, meta: t.meta, html: fmt(t.text) });
      } else {
        stack[stack.length - 1].html += '<br>' + fmt(t.text);
        if (t.meta && !stack[stack.length - 1].meta) stack[stack.length - 1].meta = t.meta;
      }
    }
  }
  while (stack.length) {
    const top = stack.pop();
    const wrapped = wrapTurn(top);
    if (stack.length) stack[stack.length - 1].html += wrapped; else out += wrapped;
  }
  const lastIdx = out.lastIndexOf('<details class="email-thread-turn email-quote-fold"');
  if (lastIdx >= 0) {
    out = out.slice(0, lastIdx)
        + out.slice(lastIdx).replace(
            'email-thread-turn email-quote-fold"',
            'email-thread-turn email-quote-fold last-fold"'
          );
  }
  return out;
}

// _foldSummary / _extractQuoteMeta / _SIG_ICON / _QUOTE_ICON
// live in ./emailLibrary/signatureFold.js

function _foldQuotedReplies(html) {
  if (!html || typeof html !== 'string') return html;
  if (html.length > 200000) return html;
  const before = html;
  // Use DOMParser for proper nested-blockquote handling. Regex against HTML
  // mishandles nesting and leaves orphan close tags that the browser
  // re-balances, producing two visually inconsistent fold styles.
  try {
    const doc = new DOMParser().parseFromString(`<div id="__r">${html}</div>`, 'text/html');
    const root = doc.getElementById('__r');
    if (root) {
      // Only fold TOP-LEVEL blockquotes (children of the root that are not
      // already inside another blockquote). The inner blockquote chain stays
      // intact inside the fold and renders with the existing
      // .email-quote-fold blockquote styles, so everything matches.
      const tops = Array.from(root.querySelectorAll('blockquote')).filter(b =>
        !b.parentElement.closest('blockquote')
      );
      if (tops.length) {
        for (const bq of tops) {
          const det = doc.createElement('details');
          det.className = 'email-quote-fold';
          // Build the summary as raw HTML — easier than building DOM by hand.
          const summary = _foldSummary('Earlier thread', _QUOTE_ICON, _extractQuoteMeta(bq.innerHTML));
          det.innerHTML = summary;
          bq.parentNode.insertBefore(det, bq);
          det.appendChild(bq); // move the original blockquote (and any nested ones) into the details
        }
        // Tag only the last fold so CSS can give it rounded bottom corners.
        const allFolds = root.querySelectorAll('.email-quote-fold');
        if (allFolds.length) allFolds[allFolds.length - 1].classList.add('last-fold');
        return root.innerHTML;
      }
    }
  } catch (e) {
    // Fall through to the legacy regex path below if DOMParser fails
  }
  // If DOM-pass already wrapped something, we returned above. Otherwise no
  // blockquotes were found — try the Outlook-header heuristic.
  if (html !== before) return html;
  // Outlook-style quoted-reply header — multilingual. Fold from the first
  // "From: ... Sent: ... Subject: ..." block through end-of-body so all
  // prior thread levels collapse together.
  const FROM = '(?:From|Från|Von|De|De\\s|Da|От|Od|Van)';
  const SENT = '(?:Sent|Skickat|Gesendet|Envoyé|Inviato|Enviado|Verzonden|Отправлено|Wysłane)';
  const SUBJ = '(?:Subject|Ämne|Betreff|Objet|Oggetto|Asunto|Onderwerp|Тема|Temat)';
  const outlookRe = new RegExp(
    `(<br\\s*/?>|</p>|</div>|<p[^>]*>|<div[^>]*>|\\n)\\s*((?:<[^>]+>\\s*)*${FROM}\\s*:\\s*[^<\\n]+(?:<[^>]+>\\s*|\\s)*${SENT}\\s*:[\\s\\S]+?${SUBJ}\\s*:[\\s\\S]+)$`,
    'i'
  );
  const m = html.match(outlookRe);
  if (m) {
    const idx = html.lastIndexOf(m[0]);
    // Outlook fallback only ever produces ONE fold, so tag it as last.
    html = html.slice(0, idx) + m[1]
      + '<details class="email-quote-fold last-fold">'
      + _foldSummary('Earlier thread', _QUOTE_ICON, _extractQuoteMeta(m[2]))
      + m[2] + '</details>';
  }
  return html;
}

export function _emailScrollBottomButtonHtml() {
  return '<button type="button" class="scroll-nav-btn email-scroll-bottom-btn"'
    + ' title="Scroll to bottom" aria-label="Scroll to bottom">'
    + '<span class="scroll-nav-caret" aria-hidden="true">▾</span></button>';
}

// Mirror the chat's scroll-to-bottom affordance inside a reader. The reader
// body is the scroller; the button is an overlay sibling so it stays put while
// the message moves. Only long, scrollable messages show it.
export function _wireEmailScrollBottom(reader) {
  if (!reader) return;
  const body = reader.querySelector('.email-reader-body');
  const btn = reader.querySelector('.email-scroll-bottom-btn');
  if (!body || !btn) return;
  const prev = reader._emailScrollState;
  if (prev && prev.body === body && prev.btn === btn) return;
  if (prev && typeof prev.cleanup === 'function') prev.cleanup();

  let raf = 0;
  let animRaf = 0;
  let animTimer = 0;
  let scrolling = false;
  const distanceToBottom = () => body.scrollHeight - body.scrollTop - body.clientHeight;

  const cleanup = () => {
    if (raf) cancelAnimationFrame(raf);
    if (animRaf) cancelAnimationFrame(animRaf);
    if (animTimer) clearTimeout(animTimer);
    raf = animRaf = animTimer = 0;
    scrolling = false;
    ro.disconnect();
    mo.disconnect();
    body.removeEventListener('scroll', queue);
    body.removeEventListener('load', queue, true);
    body.removeEventListener('wheel', cancelScroll, { passive: true });
    body.removeEventListener('touchstart', cancelScroll, { passive: true });
    btn.removeEventListener('click', onButtonClick);
  };

  const update = () => {
    raf = 0;
    if (!reader.isConnected) { cleanup(); return; }
    const scrollable = body.scrollHeight > body.clientHeight + 10;
    const show = scrollable && distanceToBottom() > 120;
    btn.classList.toggle('show', show);
    btn.classList.toggle('slide-out', !show);
  };

  function queue() {
    if (!raf) raf = requestAnimationFrame(update);
  }

  function cancelScroll() {
    scrolling = false;
    if (animRaf) cancelAnimationFrame(animRaf);
    if (animTimer) clearTimeout(animTimer);
    animRaf = animTimer = 0;
  }

  function scrollToBottom() {
    cancelScroll();
    const target = body.scrollHeight - body.clientHeight;
    scrolling = true;
    const step = () => {
      if (!scrolling) return;
      const diff = target - body.scrollTop;
      if (diff <= 1) {
        body.scrollTop = target;
        scrolling = false;
        return;
      }
      body.scrollTop += Math.max(1, diff * 0.22);
      animRaf = requestAnimationFrame(step);
    };
    step();
    animTimer = setTimeout(() => {
      if (scrolling) {
        body.scrollTop = target;
        scrolling = false;
      }
    }, 1500);
  }

  function onButtonClick() {
    scrollToBottom();
  }

  const ro = new ResizeObserver(queue);
  const mo = new MutationObserver(queue);
  body.addEventListener('scroll', queue, { passive: true });
  body.addEventListener('load', queue, true);
  body.addEventListener('wheel', cancelScroll, { passive: true });
  body.addEventListener('touchstart', cancelScroll, { passive: true });
  btn.addEventListener('click', onButtonClick);
  ro.observe(body);
  mo.observe(body, { childList: true, subtree: true, characterData: true });
  reader._emailScrollState = { body, btn, cleanup };
  queue();
}
