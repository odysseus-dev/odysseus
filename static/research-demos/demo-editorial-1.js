
(function() {
  // ESC closes the report tab. window.close() works when the tab was
  // opened via window.open() (which is how the panel launches it). If the
  // browser blocks self-close (rare — e.g. report opened by direct URL),
  // fall back to history.back() so ESC still feels responsive.
  document.addEventListener('keydown', function(e) {
    if (document.body.classList.contains('story-open')) return;
    if (e.key !== 'Escape' || e.defaultPrevented) return;
    // Don't hijack ESC while typing in a field or with an open dropdown.
    var t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
    var menu = document.getElementById('export-menu');
    if (menu && menu.classList.contains('open')) {
      menu.classList.remove('open');
      var bookmark = menu.closest('.export-bookmark');
      if (bookmark) bookmark.classList.remove('is-open');
      var button = document.getElementById('btn-export');
      if (button) button.setAttribute('aria-expanded', 'false');
      return;
    }
    try { window.close(); } catch (err) {}
    // window.close() is a no-op when the tab wasn't script-opened; in that
    // case fall back to navigation so the key isn't ignored.
    setTimeout(function() { if (!window.closed) history.back(); }, 50);
  });

  // Export dropdown toggle. The downloaded HTML removes this control, so
  // keep the live report script valid when it is opened without the toolbar.
  var exportBtn = document.getElementById('btn-export');
  var exportMenu = document.getElementById('export-menu');
  var exportBookmark = exportBtn && exportBtn.closest('.export-bookmark');
  function setExportMenuOpen(open) {
    if (!exportMenu || !exportBtn) return;
    exportMenu.classList.toggle('open', open);
    exportBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (exportBookmark) exportBookmark.classList.toggle('is-open', open);
  }
  if (exportBtn && exportMenu) {
    exportBtn.addEventListener('click', function(e) {
      e.stopPropagation();
      setExportMenuOpen(!exportMenu.classList.contains('open'));
    });
    document.addEventListener('click', function() { setExportMenuOpen(false); });
  }

  // Save as PDF (browser print)
  var pdfBtn = document.getElementById('btn-pdf');
  if (pdfBtn) pdfBtn.addEventListener('click', function() {
    setExportMenuOpen(false);
    window.print();
  });

  // Download HTML
  var htmlBtn = document.getElementById('btn-html');
  if (htmlBtn) htmlBtn.addEventListener('click', function() {
    setExportMenuOpen(false);
    var exportedDocument = document.documentElement.cloneNode(true);
    var exportedToolbar = exportedDocument.querySelector('.toolbar .dropdown');
    if (exportedToolbar) exportedToolbar.remove();
    var blob = new Blob(['<!DOCTYPE html>\n' + exportedDocument.outerHTML], { type: 'text/html' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = document.title.replace(/[^a-z0-9]+/gi, '-').substring(0, 60) + '.html';
    a.click();
  });

  // Keep toolbar dismissal available without a permanent close control.
  var hideToolbarBtn = document.getElementById('btn-hide-toolbar');
  if (hideToolbarBtn) hideToolbarBtn.addEventListener('click', function() {
    setExportMenuOpen(false);
    var toolbar = exportBtn && exportBtn.closest('.toolbar');
    if (toolbar) toolbar.style.display = 'none';
  });

  // Per-image hide — fades the image out, then POSTs to the backend so
  // future renders of this report skip the URL. Falls back to a silent
  // no-op if there's no session_id (e.g. the report was opened from a
  // saved-HTML download where the backend isn't reachable).
  var __sessionId = "demo-editorial-1";
  // Unused scraped images — the reroll pool. Each is used at most once.
  var __spareImages = [];

  // Match the report accent to the hero image when its host permits canvas
  // sampling. The server-generated palette remains the fallback for images
  // without cross-origin access.
  function __applyImagePalette(url) {
    if (!url) return;
    var probe = new Image();
    probe.crossOrigin = 'anonymous';
    probe.onload = function() {
      try {
        var canvas = document.createElement('canvas');
        canvas.width = 32; canvas.height = 32;
        var ctx = canvas.getContext('2d', { willReadFrequently: true });
        ctx.drawImage(probe, 0, 0, 32, 32);
        var pixels = ctx.getImageData(0, 0, 32, 32).data;
        var r = 0, g = 0, b = 0, weight = 0;
        for (var i = 0; i < pixels.length; i += 4) {
          if (pixels[i + 3] < 180) continue;
          var hi = Math.max(pixels[i], pixels[i + 1], pixels[i + 2]);
          var lo = Math.min(pixels[i], pixels[i + 1], pixels[i + 2]);
          var saturation = hi ? (hi - lo) / hi : 0;
          if (saturation < 0.2 || hi < 35 || lo > 235) continue;
          var pixelWeight = 0.5 + saturation;
          r += pixels[i] * pixelWeight;
          g += pixels[i + 1] * pixelWeight;
          b += pixels[i + 2] * pixelWeight;
          weight += pixelWeight;
        }
        if (weight < 8) return;
        r = Math.round(r / weight); g = Math.round(g / weight); b = Math.round(b / weight);
        var dark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
        var luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b;
        var target = dark ? 178 : 112;
        var scale = Math.max(0.65, Math.min(1.8, target / Math.max(1, luminance)));
        r = Math.max(0, Math.min(255, Math.round(r * scale)));
        g = Math.max(0, Math.min(255, Math.round(g * scale)));
        b = Math.max(0, Math.min(255, Math.round(b * scale)));
        var root = document.documentElement.style;
        root.setProperty('--accent', 'rgb(' + r + ',' + g + ',' + b + ')');
        root.setProperty('--accent-light', 'rgb(' +
          Math.min(255, r + 32) + ',' + Math.min(255, g + 32) + ',' + Math.min(255, b + 32) + ')');
        root.setProperty('--accent-bg', 'rgba(' + r + ',' + g + ',' + b + ',0.08)');
        root.setProperty('--aurora-a', 'rgba(' + r + ',' + g + ',' + b + ',0.12)');
      } catch (err) { /* Cross-origin image: retain the generated palette. */ }
    };
    probe.src = url;
  }

  var heroWrap = document.querySelector('.hero-image[data-img-url]');
  if (heroWrap) __applyImagePalette(heroWrap.dataset.imgUrl);

  // Persist a rejected URL so future renders skip it.
  function __persistHide(url) {
    if (!__sessionId || !url) return;
    fetch('/api/research/' + encodeURIComponent(__sessionId) + '/hide-image', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: url }),
    }).catch(function(err) { console.warn('hide-image POST failed', err); });
  }

  // Once the pool is empty, there's nothing to swap to — hide all reroll btns.
  function __syncRerollAvailability() {
    if (__spareImages.length === 0) {
      document.querySelectorAll('.img-reroll-btn').forEach(function(b) { b.disabled = true; });
    }
  }

  document.querySelectorAll('.img-hide-btn').forEach(function(btn) {
    btn.addEventListener('click', function(e) {
      e.preventDefault(); e.stopPropagation();
      var wrap = btn.closest('[data-img-url]');
      if (!wrap) return;
      var url = wrap.dataset.imgUrl;
      wrap.classList.add('fading');
      setTimeout(function() { wrap.remove(); }, 280);
      __persistHide(url);
    });
  });

  // Reroll — swap the current image for the next unused scraped one, and
  // persist-hide the rejected URL so it won't resurface on reload.
  document.querySelectorAll('.img-reroll-btn').forEach(function(btn) {
    btn.addEventListener('click', function(e) {
      e.preventDefault(); e.stopPropagation();
      // Per-button busy flag — a rapid double-click would otherwise both
      // shift the spare pool, but only the second probe's image would land,
      // silently consuming the first one. Bail until finish() clears it.
      if (btn.dataset._busy === '1') return;
      if (__spareImages.length === 0) { btn.disabled = true; return; }
      var wrap = btn.closest('[data-img-url]');
      if (!wrap) return;
      var img = wrap.querySelector('img');
      if (!img) return;
      btn.dataset._busy = '1';
      var oldUrl = wrap.dataset.imgUrl;
      var newUrl = __spareImages.shift();
      btn.classList.add('spinning');
      // Swap once the new image has loaded (or failed) to avoid a flash of empty.
      var probe = new Image();
      var done = false;
      var finish = function(ok) {
        if (done) return; done = true;
        btn.classList.remove('spinning');
        delete btn.dataset._busy;
        if (ok) {
          img.src = newUrl;
          wrap.dataset.imgUrl = newUrl;
          if (wrap.classList.contains('hero-image')) __applyImagePalette(newUrl);
          __persistHide(oldUrl);
        } else {
          // Bad candidate — persist-hide it so it can't resurface on reload,
          // then try the next spare if any remain. Busy flag already cleared
          // so the synthetic click below proceeds.
          __persistHide(newUrl);
          if (__spareImages.length) btn.click();
        }
        __syncRerollAvailability();
      };
      probe.onload = function() { finish(true); };
      probe.onerror = function() { finish(false); };
      probe.src = newUrl;
    });
  });
  __syncRerollAvailability();

  // "Show hidden (N)" button — clears the hidden_images list on the
  // server, then reloads the page so all images come back.
  var restoreBtn = document.getElementById('btn-restore-images');
  if (restoreBtn && __sessionId) {
    restoreBtn.addEventListener('click', function() {
      restoreBtn.disabled = true;
      restoreBtn.textContent = 'Restoring…';
      fetch('/api/research/' + encodeURIComponent(__sessionId) + '/unhide-images', {
        method: 'POST', credentials: 'same-origin',
      }).then(function() { window.location.reload(); })
        .catch(function(err) {
          restoreBtn.disabled = false;
          restoreBtn.textContent = 'Failed — retry?';
          console.warn('unhide-images POST failed', err);
        });
    });
  }

  // TOC: explicit smooth-scroll handler (some browsers/anchor plugins
  // bypass the CSS `scroll-behavior: smooth` rule on hash clicks).
  // Also keeps the URL hash updated and toggles an `.active` highlight.
  var tocLinks = document.querySelectorAll('.toc-sidebar nav a[href^="#"]');
  function scrollToHeading(target) {
    var start = window.pageYOffset || document.documentElement.scrollTop || document.body.scrollTop || 0;
    var toolbarOffset = 64;
    var maxTop = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    var destination = Math.max(0, Math.min(maxTop, start + target.getBoundingClientRect().top - toolbarOffset));
    var distance = destination - start;
    if (Math.abs(distance) < 1) return;
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      window.scrollTo(0, destination);
      return;
    }
    var startedAt = null;
    var duration = 520;
    var step = function(timestamp) {
      if (startedAt === null) startedAt = timestamp;
      var progress = Math.min(1, (timestamp - startedAt) / duration);
      var eased = progress < 0.5
        ? 2 * progress * progress
        : 1 - Math.pow(-2 * progress + 2, 2) / 2;
      window.scrollTo(0, start + distance * eased);
      if (progress < 1) window.requestAnimationFrame(step);
    };
    window.requestAnimationFrame(step);
  }
  tocLinks.forEach(function(link) {
    link.addEventListener('click', function(e) {
      var id = link.getAttribute('href').slice(1);
      var target = document.getElementById(id);
      if (!target) return;
      e.preventDefault();
      scrollToHeading(target);
      history.replaceState(null, '', '#' + id);
    });
  });

  var mobileToc = document.getElementById('mobile-section-select');
  if (mobileToc) {
    mobileToc.addEventListener('change', function() {
      var target = document.getElementById(mobileToc.value);
      if (!target) return;
      scrollToHeading(target);
      history.replaceState(null, '', '#' + mobileToc.value);
    });
  }

  // Highlight the TOC entry that matches whichever heading is currently
  // closest to the top of the viewport. IntersectionObserver keeps it
  // cheap (no scroll listener spam).
  var tocMap = {};
  tocLinks.forEach(function(link) {
    tocMap[link.getAttribute('href').slice(1)] = link;
  });
  var activeId = null;
  function setActive(id) {
    if (id === activeId) return;
    if (activeId && tocMap[activeId]) tocMap[activeId].classList.remove('active');
    if (id && tocMap[id]) tocMap[id].classList.add('active');
    if (id && mobileToc && mobileToc.value !== id) mobileToc.value = id;
    activeId = id;
  }
  var headings = document.querySelectorAll('.content h2[id], .content h3[id]');
  if (headings.length && 'IntersectionObserver' in window) {
    var visible = new Set();
    var io = new IntersectionObserver(function(entries) {
      entries.forEach(function(en) {
        if (en.isIntersecting) visible.add(en.target.id);
        else visible.delete(en.target.id);
      });
      // Pick the visible heading that's furthest down in document order
      // before the current scroll — i.e. the section we're reading.
      var current = null;
      for (var i = 0; i < headings.length; i++) {
        if (visible.has(headings[i].id)) { current = headings[i].id; break; }
      }
      if (current) setActive(current);
    }, { rootMargin: '-10% 0px -75% 0px', threshold: 0 });
    headings.forEach(function(h) { io.observe(h); });
  }

  // Thin page-level progress gives long reports a stable sense of position.
  var progressBar = document.querySelector('.reading-progress-bar');
  var progressTicking = false;
  function updateReadingProgress() {
    var root = document.documentElement;
    var available = Math.max(1, root.scrollHeight - window.innerHeight);
    var current = window.pageYOffset || root.scrollTop || 0;
    progressBar.style.width = Math.max(0, Math.min(100, current / available * 100)) + '%';
    progressTicking = false;
  }
  window.addEventListener('scroll', function() {
    if (!progressTicking) {
      progressTicking = true;
      window.requestAnimationFrame(updateReadingProgress);
    }
  }, { passive: true });
  updateReadingProgress();

  // Chat about this research — POST to spinoff and redirect to the new chat
  var chatBtn = document.getElementById('btn-chat-about');
  if (chatBtn) {
    chatBtn.addEventListener('click', function() {
      var researchId = chatBtn.dataset.researchId;
      if (!researchId) return;
      var origLabel = chatBtn.innerHTML;
      chatBtn.disabled = true;
      chatBtn.innerHTML = '<span>Creating chat…</span>';
      fetch('/api/research/spinoff/' + encodeURIComponent(researchId), {
        method: 'POST', credentials: 'same-origin',
      }).then(function(res) {
        if (!res.ok) {
          return res.json().then(function(d) {
            throw new Error(d && d.detail ? d.detail : ('HTTP ' + res.status));
          }, function() { throw new Error('HTTP ' + res.status); });
        }
        return res.json();
      }).then(function(data) {
        if (!data || !data.session_id) {
          throw new Error('Server did not return a session id');
        }
        var url = '/#' + data.session_id;
        var opened = false;
        // The report typically opens in a new tab — if we have access to the
        // original Odysseus tab, navigate it and close this report tab so the
        // user lands directly in the new chat.
        try {
          if (window.opener && !window.opener.closed) {
            window.opener.location.href = url;
            window.opener.location.reload();
            window.opener.focus();
            opened = true;
            window.close();
          }
        } catch (e) { /* cross-origin or detached opener — fall through */ }
        if (!opened) {
          // No opener (report was opened directly via URL) — open the chat in a
          // new tab so the report stays available.
          var w = window.open(url, '_blank');
          if (w) {
            chatBtn.disabled = false;
            chatBtn.innerHTML = '<span>Chat opened in new tab</span>';
          } else {
            // Popup blocked — navigate this tab as a last resort.
            window.location.href = url;
            window.location.reload();
          }
        }
      }).catch(function(err) {
        chatBtn.disabled = false;
        chatBtn.innerHTML = origLabel;
        alert('Could not start follow-up chat: ' + err.message);
      });
    });
  }
})();


// ── Present / story mode ─────────────────────────────
(function() {
  var presentBtn = document.getElementById('btn-present');
  var storyMode = document.getElementById('story-mode');
  if (!presentBtn || !storyMode) return;
  var stage = document.getElementById('story-stage');
  var counter = document.getElementById('story-counter');
  var progressFill = document.getElementById('story-progress-fill');
  var prevBtn = document.getElementById('story-prev');
  var nextBtn = document.getElementById('story-next');
  var exitBtn = document.getElementById('story-exit');
  var slides = [];
  var index = 0;
  var built = false;

  function makeSlide(html, extraClass) {
    var slide = document.createElement('div');
    slide.className = 'story-slide' + (extraClass ? ' ' + extraClass : '');
    slide.innerHTML = html;
    return slide;
  }

  function buildSlides() {
    if (built) return;
    built = true;

    var heroTitle = document.querySelector('.hero h1');
    var heroLabel = document.querySelector('.hero-label');
    var stats = document.querySelector('.stats-bar');
    var evidence = document.querySelector('.evidence-profile');
    var coverHtml = '<div class="story-cover-kicker">' +
      (heroLabel ? heroLabel.textContent : 'Odysseus — Deep Research') + '</div>';
    coverHtml += '<h1>' + (heroTitle ? heroTitle.textContent : document.title) + '</h1>';
    if (stats) coverHtml += stats.outerHTML;
    if (evidence) coverHtml += evidence.outerHTML;
    coverHtml += '<div class="story-hint">Use ← → or Space to move · Esc to exit</div>';
    slides.push(makeSlide(coverHtml, 'story-cover'));

    var sections = document.querySelectorAll('.content > .report-section');
    if (sections.length) {
      sections.forEach(function(section, sectionIndex) {
        var html = '<div class="story-slide-kicker">Part ' +
          (sectionIndex + 1) + ' of ' + sections.length + '</div>';
        html += '<div class="story-slide-body">' + section.innerHTML + '</div>';
        slides.push(makeSlide(html));
      });
    } else {
      var content = document.querySelector('.content');
      if (content) {
        slides.push(makeSlide(
          '<div class="story-slide-body">' + content.innerHTML + '</div>'
        ));
      }
    }

    var sources = document.querySelector('.sources-panel');
    if (sources) {
      var sourcesClone = sources.cloneNode(true);
      sourcesClone.querySelectorAll('details').forEach(function(detail) {
        detail.open = true;
      });
      slides.push(makeSlide(
        '<div class="story-slide-kicker">Evidence &amp; method</div>' +
        '<div class="story-slide-body">' + sourcesClone.innerHTML + '</div>'
      ));
    }

    slides.forEach(function(slide) { stage.appendChild(slide); });
  }

  function show(nextIndex) {
    if (!slides.length) return;
    index = Math.max(0, Math.min(slides.length - 1, nextIndex));
    slides.forEach(function(slide, slideIndex) {
      var active = slideIndex === index;
      slide.classList.toggle('is-active', active);
      slide.setAttribute('aria-hidden', active ? 'false' : 'true');
    });
    counter.textContent = (index + 1) + ' / ' + slides.length;
    progressFill.style.width = ((index + 1) / slides.length * 100) + '%';
    prevBtn.disabled = index === 0;
    nextBtn.disabled = index === slides.length - 1;
    stage.scrollTop = 0;
  }

  function enter() {
    buildSlides();
    storyMode.hidden = false;
    storyMode.classList.add('is-open');
    storyMode.setAttribute('aria-hidden', 'false');
    document.body.classList.add('story-open');
    show(0);
    stage.focus();
  }

  function exit() {
    storyMode.classList.remove('is-open');
    storyMode.hidden = true;
    storyMode.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('story-open');
    presentBtn.focus();
  }

  presentBtn.addEventListener('click', enter);
  exitBtn.addEventListener('click', exit);
  prevBtn.addEventListener('click', function() { show(index - 1); });
  nextBtn.addEventListener('click', function() { show(index + 1); });

  document.addEventListener('keydown', function(event) {
    if (!storyMode.classList.contains('is-open')) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      exit();
      return;
    }
    if (event.key === 'ArrowRight' || event.key === ' ' || event.key === 'PageDown') {
      event.preventDefault();
      show(index + 1);
      return;
    }
    if (event.key === 'ArrowLeft' || event.key === 'PageUp') {
      event.preventDefault();
      show(index - 1);
      return;
    }
    if (event.key === 'Home') {
      event.preventDefault();
      show(0);
      return;
    }
    if (event.key === 'End') {
      event.preventDefault();
      show(slides.length - 1);
    }
  });

  if (new URLSearchParams(window.location.search).get('present') === '1') {
    setTimeout(enter, 80);
  }
})();


// Colorize comparison table cells
if (document.body.classList.contains('category-comparison')) {
  const pos = /^(yes|excellent|best|great|strong|fast|high|superior|winner|free|unlimited|native|full|advanced|built[- ]in|✓|✅|⭐)/i;
  const neg = /^(no|none|poor|weak|slow|low|limited|lacking|missing|basic|minimal|✗|❌|N\/A$)/i;
  const mid = /^(moderate|average|fair|partial|some|decent|okay|mixed|varies|depends)/i;
  document.querySelectorAll('.content table td').forEach(td => {
    if (td.cellIndex === 0) return;
    const t = td.textContent.trim();
    if (pos.test(t)) td.classList.add('cmp-pos');
    else if (neg.test(t)) td.classList.add('cmp-neg');
    else if (mid.test(t)) td.classList.add('cmp-mid');
  });
}
