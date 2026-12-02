/**
 * Cookbook hand-offs for the image editor: open Cookbook on its Dependencies
 * tab with a package row highlighted (the "rembg not installed" path), open
 * it on Serve filtered to image models (the img2img path), and the cached
 * check that shows or hides the Bg Remove install notice.
 *
 * Writes `state.rembgInstalledCache`. The factory takes the `ui.js` module
 * instance used for the fallback toasts, passed in so this module does not
 * import ui.js under a second cache-busting URL.
 *
 * @param {{
 *   uiModule: { showToast: (message: string, ms?: number) => void } | null,
 * }} deps
 */
import { state } from './state.js';
import modalManager from '../modalManager.js';

export function createCookbookPrompts({ uiModule }) {
  // Open the Cookbook modal scoped to img2img-capable models so the user
  // can serve one in a few clicks. Falls back to plain Cookbook if the
  // filter hook isn't available.
  // Open Cookbook on its Dependencies tab and highlight a specific
  // package row. Used for "rembg not installed" → install path.
  function _openCookbookForDependency(pkgName) {
    // Use cookbookModule.open({ tab: 'Dependencies' }) so the intent is
    // honored after Cookbook's async render. The old path clicked the
    // sidebar button + polled for the modal, but Cookbook's _renderRecipes
    // runs AFTER an awaited _syncFromServer, so depsTab.click() often
    // raced and the user landed on Download.
    const cookbook = window.cookbookModule;
    if (!cookbook || typeof cookbook.open !== 'function') {
      // Fall back to the old click-then-poll path if the module isn't
      // on window for some reason.
      const btn = document.getElementById('tool-cookbook-btn');
      if (btn) btn.click();
      else if (uiModule) uiModule.showToast(`Open Cookbook to install ${pkgName}`, 6000);
      return;
    }
    cookbook.open({ tab: 'Dependencies' });
    // Now wait for the Dependencies group to render, switch the server
    // selector to Local, and highlight the package row.
    const cb = document.getElementById('cookbook-modal');
    if (cb) cb.style.zIndex = 260;
    const tryServer = (attempt = 0) => {
      const serverSel = document.getElementById('hwfit-deps-server');
      if (!serverSel) {
        if (attempt < 25) return setTimeout(() => tryServer(attempt + 1), 80);
        return;
      }
      if (serverSel.value !== 'local') {
        serverSel.value = 'local';
        serverSel.dispatchEvent(new Event('change', { bubbles: true }));
      }
    };
    tryServer();
    const tryHighlight = (a2 = 0) => {
      const rows = document.querySelectorAll('[data-pkg-name]');
      if (!rows.length) {
        if (a2 < 40) return setTimeout(() => tryHighlight(a2 + 1), 100);
        return;
      }
      const row = Array.from(rows).find(r => (r.dataset.pkgName || '').toLowerCase() === pkgName.toLowerCase());
      if (row) {
        row.scrollIntoView({ block: 'center' });
        row.classList.add('cookbook-pkg-flash');
        setTimeout(() => row.classList.remove('cookbook-pkg-flash'), 2000);
      }
    };
    tryHighlight();
  }

  // Async check whether `rembg` is installed on the Odysseus server.
  // Toggles the "install rembg" notice + the Bg Remove run button. The
  // `/api/cookbook/packages` endpoint is cheap (importlib calls only).
  async function _checkRembgInstalled() {
    const noticeEl = document.getElementById('ge-rembg-dep-missing');
    const runRow = document.getElementById('ge-rembg-run-row');
    if (!noticeEl || !runRow) return;
    // Use cached result if we already checked this editor session.
    if (state.rembgInstalledCache !== null) {
      noticeEl.style.display = state.rembgInstalledCache ? 'none' : '';
      runRow.style.display = state.rembgInstalledCache ? '' : 'none';
      return;
    }
    try {
      const r = await fetch('/api/cookbook/packages', { credentials: 'same-origin' });
      if (!r.ok) throw new Error('packages query failed');
      const data = await r.json();
      const pkg = (data.packages || []).find(p => (p.name || '').toLowerCase() === 'rembg');
      state.rembgInstalledCache = pkg ? !!pkg.installed : null;
    } catch (e) {
      state.rembgInstalledCache = null; // unknown — fall back to silent
    }
    if (state.rembgInstalledCache === false) {
      noticeEl.style.display = '';
      runRow.style.display = 'none';
    } else {
      noticeEl.style.display = 'none';
      runRow.style.display = '';
    }
  }

  function _openCookbookForImg2img() {
    // Try multiple openers in order — the sidebar button may be hidden on
    // mobile so we fall back to the rail button, then to modalManager.
    let opened = false;
    const btn = document.getElementById('tool-cookbook-btn');
    const railBtn = document.getElementById('rail-cookbook');
    if (btn && btn.offsetParent !== null) { btn.click(); opened = true; }
    else if (railBtn) { railBtn.click(); opened = true; }
    else { try { modalManager.restore('cookbook-modal'); opened = true; } catch {} }
    if (opened) {
      // Two-stage navigation: 1) wait for modal mount, 2) click Serve tab,
      // 3) after the serve tag chips render, click the "image" one.
      const tryServe = (attempt = 0) => {
        const cb = document.getElementById('cookbook-modal');
        const serveTab = cb ? cb.querySelector('.cookbook-tab[data-backend="Serve"]') : null;
        // Retry until BOTH the modal mounts AND its tab bar has rendered.
        // Cookbook builds its body html after the modal opens, so we need
        // to wait a bit longer than just "modal exists".
        if (!cb || !serveTab) {
          if (attempt < 40) return setTimeout(() => tryServe(attempt + 1), 80);
          return;
        }
        cb.style.zIndex = 260;
        serveTab.click();
        // Now wait for the serve-tags container to populate (it lazy-loads
        // after the cached-models fetch resolves) and click the image chip.
        const tryImageFilter = (a2 = 0) => {
          const tags = document.getElementById('serve-tags');
          if (!tags || !tags.querySelector('.memory-cat-chip')) {
            if (a2 < 20) return setTimeout(() => tryImageFilter(a2 + 1), 100);
            return;
          }
          const imgChip = Array.from(tags.querySelectorAll('.memory-cat-chip'))
            .find(c => /^image$/i.test(c.dataset.serveTag || '') || /image/i.test(c.textContent || ''));
          if (imgChip) imgChip.click();
        };
        tryImageFilter();
      };
      tryServe();
      return;
    }
    if (uiModule) uiModule.showToast('Open Cookbook from the sidebar to serve an img2img model', 6000);
  }

  return {
    openCookbookForDependency: _openCookbookForDependency,
    checkRembgInstalled: _checkRembgInstalled,
    openCookbookForImg2img: _openCookbookForImg2img,
  };
}
