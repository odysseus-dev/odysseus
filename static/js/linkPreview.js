// Single-click link preview for chat hyperlinks.
//
// Chat links point at arbitrary sites. Opening them immediately is easy to do
// by accident, so a click first shows a small preview card: the page title,
// thumbnail, and an explicit "Open link" action. Preview metadata is fetched
// lazily (and cached) so reading a chat never contacts third-party sites.

const CACHE_LIMIT = 100;
const previewCache = new Map();
const previewPromises = new Map();
const preloadSeen = new Set();
const preloadQueue = [];
const preloadImages = new Set();
let preloadActive = 0;
let preloadScheduled = false;
const PRELOAD_CONCURRENCY = 2;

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

function isLikelyLocalOrPrivateHost(url) {
  try {
    const host = new URL(url).hostname.replace(/^\[|\]$/g, '').toLowerCase();
    if (!host) return true;
    if (host === 'localhost' || host.endsWith('.localhost') || host.endsWith('.local')) return true;
    if (host === '::1' || host === '0:0:0:0:0:0:0:1' || host === '0.0.0.0') return true;
    if (/^(127\.|10\.|192\.168\.|169\.254\.|0\.)/.test(host)) return true;
    if (/^172\.(1[6-9]|2\d|3[0-1])\./.test(host)) return true;
    if (/^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(host)) return true;
    if (/^(fc|fd|fe[89ab])/i.test(host) && host.includes(':')) return true;
    return false;
  } catch (_) {
    return true;
  }
}

function isPreviewable(link) {
  if (!link || !link.closest) return false;
  if (!link.closest('.msg .body')) return false;
  // Image cards and the sources rail already carry their own affordances.
  if (link.closest('.chat-image, .chat-image-open, .chat-image-source, .source-link')) {
    return false;
  }
  try {
    const parsed = new URL(link.href);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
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

  const cached = previewCache.get(href);
  if (cached) {
    renderPreview(cached, link);
    return;
  }

  loadPreviewData(href)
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

function loadPreviewData(href) {
  const cached = previewCache.get(href);
  if (cached) return Promise.resolve(cached);
  const pending = previewPromises.get(href);
  if (pending) return pending;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 9000);
  const promise = fetch('/api/link-preview?url=' + encodeURIComponent(href), {
    credentials: 'same-origin',
    signal: controller.signal,
    headers: { Accept: 'application/json' },
  })
    .then((response) => {
      if (!response.ok) throw new Error('preview unavailable');
      return response.json();
    })
    .then((data) => {
      previewCache.set(href, data);
      if (previewCache.size > CACHE_LIMIT) {
        previewCache.delete(previewCache.keys().next().value);
      }
      return data;
    })
    .finally(() => {
      clearTimeout(timer);
      previewPromises.delete(href);
    });
  previewPromises.set(href, promise);
  return promise;
}

function renderPreview(data, link) {
  if (!popover || activeLink !== link || popover.hidden) return;
  const host = hostOf(link.href);
  const title = String(data.title || host).trim() || host;
  const description = String(data.description || '').trim();
  const site = String(data.site_name || host).trim();
  popover.querySelector('.link-preview-title').textContent = title;
  popover.querySelector('.link-preview-desc').textContent = description;
  popover.querySelector('.link-preview-site').textContent =
    site && site !== host ? site + ' \u00b7 ' + host : host;
  popover.querySelector('.link-preview-open').href = data.url || link.href;
  popover.querySelector('.link-preview-media').href = data.url || link.href;
  popover.classList.remove('is-loading');

  const img = popover.querySelector('.link-preview-img');
  const favicon = popover.querySelector('.link-preview-favicon');
  const letter = popover.querySelector('.link-preview-letter');
  const imageUrl = typeof data.image === 'string' ? data.image : '';
  if (!/^https?:\/\//i.test(imageUrl)) {
    img.hidden = true;
    img.removeAttribute('src');
    favicon.hidden = true;
    favicon.onload = favicon.onerror = null;
    letter.hidden = false;
    const targetUrl = data.url || link.href;
    if (!data.unavailable && !isLikelyLocalOrPrivateHost(targetUrl)) {
      try {
        const iconUrl = new URL('/favicon.ico', targetUrl).href;
        favicon.onload = () => {
          if (activeLink !== link || popover.hidden) return;
          favicon.hidden = false;
          letter.hidden = true;
        };
        favicon.onerror = () => {
          favicon.hidden = true;
          letter.hidden = false;
        };
        favicon.src = iconUrl;
      } catch (_) {
        favicon.removeAttribute('src');
      }
    } else {
      favicon.removeAttribute('src');
    }
    positionPopover(link);
    return;
  }
  favicon.hidden = true;
  favicon.onload = favicon.onerror = null;
  favicon.removeAttribute('src');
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
  img.src = imageUrl;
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
  if (link.dataset && link.dataset.directOpen === '1') return;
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
  if (link.dataset && link.dataset.directOpen === '1') return;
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

// Silent warm-up: once a message renders, fetch its link metadata and decode
// the thumbnail/favicon in the background so the hover card opens instantly.
function preloadPreviewImage(url) {
  if (!/^https?:\/\//i.test(url) || preloadImages.has(url)) return;
  preloadImages.add(url);
  const image = new Image();
  image.referrerPolicy = 'no-referrer';
  image.decoding = 'async';
  image.onload = image.onerror = () => preloadImages.delete(url);
  image.src = url;
}

function runPreloadQueue() {
  preloadScheduled = false;
  while (preloadActive < PRELOAD_CONCURRENCY && preloadQueue.length) {
    const href = preloadQueue.shift();
    preloadActive += 1;
    loadPreviewData(href)
      .then((data) => {
        const image = data && typeof data.image === 'string' ? data.image : '';
        if (image) preloadPreviewImage(image);
        try {
          if (data && data.url && !data.unavailable && !isLikelyLocalOrPrivateHost(data.url)) {
            preloadPreviewImage(new URL('/favicon.ico', data.url).href);
          }
        } catch (_) {}
      })
      .catch(() => {})
      .finally(() => {
        preloadActive -= 1;
        if (preloadQueue.length) schedulePreloadQueue();
      });
  }
}

function schedulePreloadQueue() {
  if (preloadScheduled) return;
  preloadScheduled = true;
  if (typeof window.requestIdleCallback === 'function') {
    window.requestIdleCallback(runPreloadQueue, { timeout: 1200 });
  } else {
    setTimeout(runPreloadQueue, 120);
  }
}

function queuePreviewHref(href) {
  if (!href || isLikelyLocalOrPrivateHost(href)) return;
  if (previewCache.has(href) || previewPromises.has(href) || preloadSeen.has(href)) return;
  preloadSeen.add(href);
  preloadQueue.push(href);
  schedulePreloadQueue();
}

// A streaming reply re-renders its links many times, each with a longer,
// still-incomplete URL. Preloading those asks the server to fetch pages that
// do not exist and stalls the stream. Only preload a link once it has stayed
// in the page, unchanged, for a moment.
const PRELOAD_SETTLE_MS = 1500;
const settlePending = new WeakSet();

function queueWhenSettled(link) {
  if (!link || settlePending.has(link)) return;
  settlePending.add(link);
  const href = link.href;
  setTimeout(() => {
    settlePending.delete(link);
    if (!link.isConnected) return;
    if (link.href !== href) { queueWhenSettled(link); return; }
    if (isPreviewable(link)) queuePreviewHref(href);
  }, PRELOAD_SETTLE_MS);
}

function collectPreviewLinks(root) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll('.msg .body a[href]').forEach((link) => {
    if (isPreviewable(link)) queueWhenSettled(link);
  });
}

function startPreviewPreloader() {
  if (!document.body) return;
  collectPreviewLinks(document.body);
  new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.matches?.('a[href]')) {
          if (isPreviewable(node)) queueWhenSettled(node);
        } else {
          collectPreviewLinks(node);
        }
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', startPreviewPreloader, { once: true });
} else {
  startPreviewPreloader();
}
