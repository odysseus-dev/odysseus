// Single-click link preview for chat hyperlinks.
//
// Chat links point at arbitrary sites. Opening them immediately is easy to do
// by accident, so a click first shows a small preview card: the page title,
// thumbnail, and an explicit "Open link" action. Preview metadata is fetched
// only on an explicit click (and cached), and thumbnails load strictly through
// the authenticated same-origin preview image endpoint so reading or previewing
// a chat never contacts third-party hosts directly.

const CACHE_LIMIT = 100;
const previewCache = new Map();
const previewPromises = new Map();

let popover = null;
let activeLink = null;
let activeRequest = null;
let closeOnScrollArmed = false;
let pendingClick = null;
let pendingTimer = null;

function hostOf(url) {
  try {
    return new URL(url).hostname.replace(/^www\./i, '') || url;
  } catch (_) {
    return url;
  }
}

function previewRequestUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    // Never send credentials in query strings or server logs.
    if (parsed.username || parsed.password) return '';
    // Strip fragments before calling the metadata endpoint; navigation keeps link.href.
    parsed.hash = '';
    return parsed.href;
  } catch (_) {
    return '';
  }
}

function proxyImageUrl(rawUrl) {
  if (typeof rawUrl !== 'string') return '';
  const trimmed = rawUrl.trim();
  if (!trimmed) return '';
  if (trimmed.startsWith('/api/link-preview/image?url=')) return trimmed;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return '/api/link-preview/image?url=' + encodeURIComponent(parsed.href);
    }
  } catch (_) {
    return '';
  }
  return '';
}

function isPreviewable(link) {
  if (!link || !link.closest || !link.getAttribute) return false;
  if (!link.closest('.msg .body')) return false;
  // Image cards, sources rail, and in-app action links carry their own affordances.
  if (link.closest('.chat-image, .chat-image-open, .chat-image-source, .source-link, .agent-thread-summary-link')) {
    return false;
  }
  if (link.hasAttribute('download')) return false;
  if (link.dataset && (link.dataset.directOpen === '1' || link.dataset.noteHistory)) {
    return false;
  }
  const rawHref = (link.getAttribute('href') || '').trim();
  // Exclude fragment links (#notes-more-..., #note-..., #plan) and relative app paths.
  if (!rawHref || rawHref.startsWith('#') || !/^https?:\/\//i.test(rawHref)) {
    return false;
  }
  try {
    const parsed = new URL(rawHref);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    if (window.location && window.location.origin && parsed.origin === window.location.origin) {
      return false;
    }
    return true;
  } catch (_) {
    return false;
  }
}

function ensurePopover() {
  if (popover) return popover;
  popover = document.createElement('div');
  popover.className = 'link-preview-pop';
  popover.hidden = true;
  popover.setAttribute('role', 'dialog');
  popover.setAttribute('aria-label', 'Link preview');
  popover.innerHTML =
    '<a class="link-preview-open" target="_blank" rel="noopener noreferrer">'
    + '<span>Open link</span>'
    + '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" '
    + 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    + '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path>'
    + '<polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line>'
    + '</svg></a>'
    + '<a class="link-preview-media" target="_blank" rel="noopener noreferrer" aria-label="Open link">'
    + '<span class="link-preview-letter" aria-hidden="true"></span>'
    + '<img class="link-preview-favicon" alt="" referrerpolicy="no-referrer" decoding="async" hidden>'
    + '<img class="link-preview-img" alt="" referrerpolicy="no-referrer" decoding="async" hidden>'
    + '<span class="link-preview-media-open" aria-hidden="true">'
    + '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" '
    + 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    + '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path>'
    + '<polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line>'
    + '</svg></span>'
    + '</a>'
    + '<div class="link-preview-copy">'
    + '<div class="link-preview-title"></div>'
    + '<div class="link-preview-desc"></div>'
    + '<div class="link-preview-site"></div>'
    + '</div>';
  document.body.appendChild(popover);
  popover.querySelector('.link-preview-open').addEventListener('click', hidePopover);
  popover.querySelector('.link-preview-media').addEventListener('click', hidePopover);
  return popover;
}

function positionPopover(link) {
  if (!popover || popover.hidden || !link) return;
  const rect = link.getBoundingClientRect();
  const margin = 8;
  const gap = 6;
  const width = popover.offsetWidth;
  const height = popover.offsetHeight;
  let left = rect.left;
  let top = rect.bottom + gap;

  if (left + width > window.innerWidth - margin) {
    left = window.innerWidth - width - margin;
  }
  left = Math.max(margin, left);

  const belowFits = top + height <= window.innerHeight - margin;
  if (!belowFits) {
    const above = rect.top - height - gap;
    top = above >= margin ? above : Math.max(margin, window.innerHeight - height - margin);
  }

  popover.style.left = left + 'px';
  popover.style.top = top + 'px';
}

function showPopover(link, keyboard) {
  const pop = ensurePopover();
  if (activeRequest) {
    activeRequest.abort();
    activeRequest = null;
  }
  activeLink = link;
  const href = link.href;
  const host = hostOf(href);

  pop.querySelector('.link-preview-title').textContent = 'Loading preview\u2026';
  pop.querySelector('.link-preview-desc').textContent = '';
  pop.querySelector('.link-preview-site').textContent = host;
  pop.querySelector('.link-preview-letter').textContent = (host[0] || '?').toUpperCase();
  pop.querySelector('.link-preview-letter').hidden = false;
  const img = pop.querySelector('.link-preview-img');
  img.hidden = true;
  img.onload = img.onerror = null;
  img.removeAttribute('src');
  const favicon = pop.querySelector('.link-preview-favicon');
  favicon.hidden = true;
  favicon.onload = favicon.onerror = null;
  favicon.removeAttribute('src');
  pop.classList.add('is-loading');
  pop.querySelector('.link-preview-open').href = href;
  pop.querySelector('.link-preview-media').href = href;
  pop.hidden = false;
  positionPopover(link);

  if (!closeOnScrollArmed) {
    closeOnScrollArmed = true;
    window.addEventListener('scroll', hideOnScroll, true);
    window.addEventListener('resize', hidePopover, true);
  }
  if (keyboard) {
    pop.querySelector('.link-preview-open').focus({ preventScroll: true });
  }

  const requestUrl = previewRequestUrl(href);
  if (!requestUrl) {
    renderPreview(
      { url: href, title: host, description: '', image: null, site_name: host, unavailable: true },
      link,
    );
    return;
  }

  const cached = previewCache.get(requestUrl);
  if (cached) {
    renderPreview(cached, link);
    return;
  }

  loadPreviewData(requestUrl)
    .then((data) => {
      if (activeLink !== link) return;
      renderPreview(data, link);
    })
    .catch(() => {
      if (activeLink !== link) return;
      renderPreview(
        { url: href, title: host, description: '', image: null, site_name: host, unavailable: true },
        link,
      );
    });
}

function loadPreviewData(requestUrl) {
  const cached = previewCache.get(requestUrl);
  if (cached) return Promise.resolve(cached);
  const pending = previewPromises.get(requestUrl);
  if (pending) return pending;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 9000);
  const promise = fetch('/api/link-preview?url=' + encodeURIComponent(requestUrl), {
    credentials: 'same-origin',
    signal: controller.signal,
    headers: { Accept: 'application/json' },
  })
    .then((response) => {
      if (!response.ok) throw new Error('preview unavailable');
      return response.json();
    })
    .then((data) => {
      previewCache.set(requestUrl, data);
      if (previewCache.size > CACHE_LIMIT) {
        previewCache.delete(previewCache.keys().next().value);
      }
      return data;
    })
    .finally(() => {
      clearTimeout(timer);
      previewPromises.delete(requestUrl);
    });
  previewPromises.set(requestUrl, promise);
  return promise;
}

function renderPreview(data, link) {
  if (!popover || activeLink !== link || popover.hidden) return;
  // Keep the original link href (including fragments and host) so the action
  // never silently changes destination or disagrees with the displayed host.
  const targetHref = link.href;
  const host = hostOf(targetHref);
  const title = String(data.title || host).trim() || host;
  const description = String(data.description || '').trim();
  const rawSite = String(data.site_name || '').trim();
  const metaHost = data && data.url ? hostOf(data.url) : '';
  const site = (
    rawSite
    && rawSite.toLowerCase() !== host.toLowerCase()
    && (!metaHost || rawSite.toLowerCase() !== metaHost.toLowerCase())
  ) ? rawSite : '';

  popover.querySelector('.link-preview-title').textContent = title;
  popover.querySelector('.link-preview-desc').textContent = description;
  popover.querySelector('.link-preview-site').textContent =
    site ? site + ' \u00b7 ' + host : host;
  popover.querySelector('.link-preview-open').href = targetHref;
  popover.querySelector('.link-preview-media').href = targetHref;
  popover.classList.remove('is-loading');

  const img = popover.querySelector('.link-preview-img');
  const favicon = popover.querySelector('.link-preview-favicon');
  const letter = popover.querySelector('.link-preview-letter');
  favicon.hidden = true;
  favicon.onload = favicon.onerror = null;
  favicon.removeAttribute('src');

  const proxiedImage = data.unavailable ? '' : proxyImageUrl(data.image);
  if (!proxiedImage) {
    img.hidden = true;
    img.onload = img.onerror = null;
    img.removeAttribute('src');
    letter.hidden = false;
    positionPopover(link);
    return;
  }

  img.onload = () => {
    if (activeLink !== link || popover.hidden) return;
    img.hidden = false;
    letter.hidden = true;
    positionPopover(link);
  };
  img.onerror = () => {
    img.hidden = true;
    letter.hidden = false;
    positionPopover(link);
  };
  img.src = proxiedImage;
}

function hideOnScroll(event) {
  if (!popover || popover.hidden) return;
  if (event && event.target && popover.contains(event.target)) return;
  hidePopover();
}

function hidePopover() {
  if (activeRequest) {
    activeRequest.abort();
    activeRequest = null;
  }
  activeLink = null;
  if (popover) {
    popover.hidden = true;
    popover.classList.remove('is-loading');
  }
}

function openLink(link) {
  const href = link.href;
  const anchor = document.createElement('a');
  anchor.href = href;
  anchor.target = '_blank';
  anchor.rel = 'noopener noreferrer';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

function cancelPendingClick() {
  if (pendingTimer) {
    clearTimeout(pendingTimer);
    pendingTimer = null;
  }
  pendingClick = null;
}

document.addEventListener('click', (event) => {
  if (event.defaultPrevented || event.button !== 0) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target && event.target.closest
    ? event.target.closest('.msg .body a[href]')
    : null;
  if (!isPreviewable(link)) return;
  event.preventDefault();
  event.stopPropagation();
  // The second click of a double-click must not toggle the card; dblclick
  // opens the destination directly.
  if (event.detail > 1) {
    cancelPendingClick();
    hidePopover();
    return;
  }
  if (event.detail === 0) {
    cancelPendingClick();
    if (activeLink === link && popover && !popover.hidden) hidePopover();
    else showPopover(link, true);
    return;
  }
  // Delay the single-click card just long enough to distinguish it from a
  // double-click, which should open the link immediately.
  cancelPendingClick();
  pendingClick = link;
  pendingTimer = setTimeout(() => {
    const target = pendingClick;
    pendingTimer = null;
    pendingClick = null;
    if (!target) return;
    if (activeLink === target && popover && !popover.hidden) hidePopover();
    else showPopover(target, false);
  }, 240);
}, true);

document.addEventListener('dblclick', (event) => {
  if (event.defaultPrevented || event.button !== 0) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target && event.target.closest
    ? event.target.closest('.msg .body a[href]')
    : null;
  if (!isPreviewable(link)) return;
  event.preventDefault();
  event.stopPropagation();
  cancelPendingClick();
  hidePopover();
  openLink(link);
}, true);

document.addEventListener('pointerdown', (event) => {
  if (!popover || popover.hidden) return;
  if (popover.contains(event.target) || (activeLink && activeLink.contains(event.target))) return;
  hidePopover();
}, true);

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && popover && !popover.hidden) {
    event.preventDefault();
    const link = activeLink;
    hidePopover();
    if (link) link.focus({ preventScroll: true });
  }
});

export { hidePopover };
