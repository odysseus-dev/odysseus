// Shared DOM overlay helpers for modal guided tours.
// Contains only presentation primitives that are genuinely identical across
// the modal tour handlers; handler-specific positioning and orchestration stay
// in static/js/slashCommands.js.

import { registerEscapeLayer } from '/static/js/escMenuStack.js';

const MODAL_TOUR_STYLES_CSS =
  '#tour-tooltip{position:fixed;z-index:10001;background:var(--bg);color:var(--fg);' +
  'border:1px solid var(--border);border-radius:8px;padding:12px 14px;max-width:280px;' +
  'font-family:inherit;font-size:0.8rem;line-height:1.5;' +
  'box-shadow:0 2px 12px rgba(0,0,0,0.3);pointer-events:auto;' +
  'opacity:0;transform:translateY(4px);transition:opacity 0.3s ease-out,transform 0.3s ease-out}' +
  '#tour-tooltip.tour-fade-in{opacity:1;transform:translateY(0)}' +
  '#tour-tooltip .tour-text{margin-bottom:8px;opacity:0.8}' +
  '.tour-nav{display:flex;align-items:center;justify-content:space-between}' +
  '.tour-nav button{background:none;border:1px solid var(--border);color:var(--fg);' +
  'cursor:pointer;font-family:inherit;border-radius:4px;transition:all .1s}' +
  '.tour-nav button:hover{background:color-mix(in srgb,var(--fg) 8%,transparent)}' +
  '.tour-btn-arrow{font-size:1rem;padding:4px 12px;opacity:0.6}' +
  '.tour-btn-arrow:hover{opacity:1}' +
  '.tour-btn-arrow.disabled{opacity:0.15;pointer-events:none}' +
  '.tour-btn-skip{font-size:0.72rem;padding:3px 10px;opacity:0.35;border-color:transparent!important}' +
  '.tour-btn-skip:hover{opacity:0.6}';

export function clearTourInput() {
  const msgEl = document.getElementById('message');
  if (msgEl) {
    msgEl.value = '';
    msgEl.dispatchEvent(new Event('input', { bubbles: true }));
  }
}

export function ensureModalTourStyles() {
  if (document.getElementById('tour-styles')) return;
  const s = document.createElement('style');
  s.id = 'tour-styles';
  s.textContent = MODAL_TOUR_STYLES_CSS;
  document.head.appendChild(s);
}

export function createTourTooltip() {
  const tooltip = document.createElement('div');
  tooltip.id = 'tour-tooltip';
  document.body.appendChild(tooltip);
  return tooltip;
}

export function createTourHalo(target, { trackEntranceMs = 0 } = {}) {
  const halo = document.createElement('div');
  halo.className = 'tour-halo';
  document.body.appendChild(halo);
  let destroyed = false;
  const update = () => {
    if (destroyed) return;
    const r = target.getBoundingClientRect();
    halo.style.top = (r.top - 4) + 'px';
    halo.style.left = (r.left - 4) + 'px';
    halo.style.width = (r.width + 8) + 'px';
    halo.style.height = (r.height + 8) + 'px';
  };
  update();

  let rafId = 0;
  if (trackEntranceMs > 0) {
    const tStart = performance.now();
    const tick = () => {
      if (destroyed) return;
      update();
      if (performance.now() - tStart < trackEntranceMs) {
        rafId = requestAnimationFrame(tick);
      }
    };
    rafId = requestAnimationFrame(tick);
  }

  window.addEventListener('resize', update);
  window.addEventListener('scroll', update, true);
  const fadeRafId = requestAnimationFrame(() => {
    if (!destroyed) halo.classList.add('tour-fade-in');
  });

  return {
    el: halo,
    update,
    destroy() {
      if (destroyed) return;
      destroyed = true;
      if (rafId) cancelAnimationFrame(rafId);
      if (fadeRafId) cancelAnimationFrame(fadeRafId);
      window.removeEventListener('resize', update);
      window.removeEventListener('scroll', update, true);
      halo.remove();
    },
  };
}

export function positionModalTooltip(tooltip, target, placement) {
  tooltip.style.visibility = 'hidden';
  tooltip.style.display = '';
  const tw = tooltip.offsetWidth || 260;
  const th = tooltip.offsetHeight || 100;
  if (placement === 'center-above') {
    const top = Math.max(10, window.innerHeight * 0.32 - th / 2);
    const left = Math.max(10, window.innerWidth / 2 - tw / 2);
    tooltip.style.top = top + 'px';
    tooltip.style.left = left + 'px';
    tooltip.style.visibility = '';
    return;
  }
  const r = target.getBoundingClientRect();
  const gap = 12;
  let top;
  let left;
  if (r.bottom + gap + th < window.innerHeight - 10) {
    top = r.bottom + gap;
    left = r.left + r.width / 2 - tw / 2;
  } else if (r.top - gap - th > 10) {
    top = r.top - gap - th;
    left = r.left + r.width / 2 - tw / 2;
  } else {
    top = r.top + r.height / 2 - th / 2;
    left = r.right + gap;
    if (left + tw > window.innerWidth - 10) left = r.left - tw - gap;
  }
  if (left + tw > window.innerWidth - 10) left = window.innerWidth - tw - 10;
  if (left < 10) left = 10;
  if (top < 10) top = 10;
  tooltip.style.top = top + 'px';
  tooltip.style.left = left + 'px';
  tooltip.style.visibility = '';
}

export function renderModalStepHtml(text, { isFirst = false, isLast = false } = {}) {
  return (
    '<div class="tour-text">' + text + '</div>' +
    '<div class="tour-nav">' +
      '<button class="tour-btn-arrow' + (isFirst ? ' disabled' : '') + '" data-act="back">←</button>' +
      '<button class="tour-btn-skip" data-act="skip">' + (isLast ? 'done' : 'skip tour') + '</button>' +
      '<button class="tour-btn-arrow" data-act="next">' + (isLast ? '✓' : '→') + '</button>' +
    '</div>'
  );
}

export function clearTourOverlayDOM() {
  document.querySelectorAll('.odysseus-highlight, .odysseus-highlight-click')
    .forEach(e => e.classList.remove('odysseus-highlight', 'odysseus-highlight-click'));
  document.querySelectorAll('.tour-halo').forEach(e => e.remove());
  document.getElementById('tour-tooltip')?.remove();
  document.body?.classList.remove('tour-active');
}

let _activeTourRun = null;

export function cancelActiveTour(reason = 'cancel') {
  const active = _activeTourRun;
  if (active) {
    active.cancel(reason);
  }
  clearTourOverlayDOM();
}

export function beginTourRun() {
  if (_activeTourRun) {
    _activeTourRun.cancel('replaced');
  }
  // Clear any legacy overlay DOM left by an untouched tour handler before claiming ownership.
  clearTourOverlayDOM();

  let tooltip = null;
  let mounted = false;
  const halos = [];
  const timers = new Set();
  const cancelWaiters = new Set();
  let ended = false;
  let stepCleanup = null;
  let unregisterEscape = () => {};

  function isActive() {
    return !ended && _activeTourRun === run;
  }

  function mount() {
    if (!isActive()) return null;
    if (mounted) return tooltip;
    clearTourOverlayDOM();
    document.body.classList.add('tour-active');
    tooltip = createTourTooltip();
    mounted = true;
    unregisterEscape = registerEscapeLayer(() => teardown(), () => isActive());
    return tooltip;
  }

  function clearHalos() {
    while (halos.length) {
      halos.pop().destroy();
    }
    if (isActive() && mounted) {
      document.querySelectorAll('.tour-halo').forEach(e => e.remove());
    }
  }

  function addHalo(target, opts) {
    if (!isActive() || !mounted) return null;
    const halo = createTourHalo(target, opts);
    halos.push(halo);
    return halo;
  }

  function clearTimers() {
    for (const id of timers) clearTimeout(id);
    timers.clear();
  }

  function delay(delayMs) {
    return new Promise(resolve => {
      if (!isActive()) {
        resolve(false);
        return;
      }
      let settled = false;
      let timerId = null;
      const finishWait = (stillActive) => {
        if (settled) return;
        settled = true;
        cancelWaiters.delete(onCancel);
        if (timerId !== null) {
          clearTimeout(timerId);
          timers.delete(timerId);
          timerId = null;
        }
        resolve(stillActive);
      };
      const onCancel = () => finishWait(false);
      cancelWaiters.add(onCancel);
      timerId = setTimeout(() => {
        timers.delete(timerId);
        timerId = null;
        finishWait(isActive());
      }, delayMs);
      timers.add(timerId);
    });
  }

  function schedule(fn, delayMs) {
    if (!isActive()) return null;
    const id = setTimeout(() => {
      timers.delete(id);
      if (!isActive()) return;
      fn();
    }, delayMs);
    timers.add(id);
    return id;
  }

  function settleStepCleanup() {
    const cleanup = stepCleanup;
    stepCleanup = null;
    if (cleanup) {
      try { cleanup(); } catch (_) {}
    }
  }

  function waitForStep(setup) {
    return new Promise(resolve => {
      if (!isActive()) {
        resolve('skip');
        return;
      }
      let settled = false;
      const done = (act) => {
        if (settled) return;
        settled = true;
        cancelWaiters.delete(onCancel);
        settleStepCleanup();
        resolve(act);
      };
      const onCancel = () => done('skip');
      cancelWaiters.add(onCancel);
      const setCleanup = (fn) => {
        if (settled || !isActive()) {
          if (fn) { try { fn(); } catch (_) {} }
          return;
        }
        stepCleanup = fn;
      };
      setup(done, setCleanup);
    });
  }

  function teardown() {
    if (ended) return;
    ended = true;
    const wasCurrent = _activeTourRun === run;
    if (wasCurrent) _activeTourRun = null;

    unregisterEscape();
    unregisterEscape = () => {};
    clearTimers();
    const waiters = [...cancelWaiters];
    cancelWaiters.clear();
    settleStepCleanup();
    while (halos.length) {
      halos.pop().destroy();
    }
    if (tooltip) {
      tooltip.remove();
      tooltip = null;
    }
    if (wasCurrent && mounted) {
      document.querySelectorAll('.odysseus-highlight').forEach(e => e.classList.remove('odysseus-highlight'));
      document.querySelectorAll('.tour-halo').forEach(e => e.remove());
      document.body.classList.remove('tour-active');
    }
    mounted = false;
    for (const wake of waiters) wake();
  }

  const run = {
    get tooltip() { return tooltip; },
    isActive,
    mount,
    delay,
    addHalo,
    clearHalos,
    schedule,
    waitForStep,
    finish: teardown,
    cancel: teardown,
  };

  _activeTourRun = run;
  return run;
}
