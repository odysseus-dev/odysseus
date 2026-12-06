/**
 * Frame of the image editor around the canvas: the topbar with its menu scroll
 * thumbs, compact mode and maximize toggle, the tool options bar, and the body
 * row that holds the tool rail. Returns the elements the coordinator fills.
 *
 * Reads the shared `state` store directly. Every window listener takes the
 * session signal; the observers are released through `_onEditorSessionEnd`.
 */
import { buildOptionsBar as _buildOptionsBar } from './build/options-bar.js?v=20261104autoselectsave';
import { buildTopbar as _buildTopbar } from './build/topbar.js';
import { state } from './state.js';

export function buildEditorChrome({
  container,
  signal,
  toolbar,
  _onEditorSessionEnd,
  _schedulePersist,
}) {
  // Top bar — static DOM lives in editor/build/topbar.js; all click
  // handlers below wire to the IDs baked into the markup.
  const topBar = _buildTopbar();
  container.appendChild(topBar);

  // Custom scroll indicator for the editor dropdown menus: macOS and headless
  // browsers hide native overlay scrollbars, so draw a thin 3px thumb that
  // tracks scrollTop inside any menu that overflows.
  {
    const MENU_SELECTORS = '.ge-image-menu, .ge-layer-menu, .ge-filter-menu, .ge-edit-menu, .ge-selection-menu, .ge-type-menu, .ge-3d-menu, .ge-view-menu, .ge-window-menu, .ge-plugins-menu, .ge-help-menu, .ge-submenu';
    const wireMenuThumb = (menu) => {
      if (!menu || menu.__geThumb) return;
      menu.__geThumb = true;
      const thumb = document.createElement('span');
      thumb.className = 'ge-menu-thumb';
      menu.appendChild(thumb);
      const sync = () => {
        if (menu.hidden) { thumb.style.display = 'none'; return; }
        const sh = menu.scrollHeight;
        const ch = menu.clientHeight;
        if (sh - ch <= 1) { thumb.style.display = 'none'; return; }
        const h = Math.max(18, Math.round((ch / sh) * ch));
        const maxTop = Math.max(0, ch - h);
        const top = maxTop <= 0 ? 0 : Math.round((menu.scrollTop / (sh - ch)) * maxTop);
        thumb.style.display = 'block';
        thumb.style.height = h + 'px';
        thumb.style.transform = 'translateY(' + top + 'px)';
      };
      menu.addEventListener('scroll', sync, { passive: true });
      if (typeof MutationObserver !== 'undefined') {
        const mo = new MutationObserver(sync);
        mo.observe(menu, { attributes: true, attributeFilter: ['hidden', 'style', 'class'] });
        _onEditorSessionEnd(() => mo.disconnect());
      }
      sync();
    };
    topBar.querySelectorAll(MENU_SELECTORS).forEach(wireMenuThumb);
    window.addEventListener('resize', () => topBar.querySelectorAll(MENU_SELECTORS).forEach((m) => m.dispatchEvent(new Event('scroll'))), { signal });
  }

  // Custom scroll indicator for the editor dropdown menus. macOS and headless
  // browsers hide overlay scrollbars, so draw a thin 3px thumb driven by the
  // menu's own scrollTop; it appears only when the menu actually overflows.
  {
    const _menuSel = '.ge-image-menu, .ge-layer-menu, .ge-filter-menu, .ge-edit-menu, .ge-selection-menu, .ge-type-menu, .ge-3d-menu, .ge-view-menu, .ge-window-menu, .ge-plugins-menu, .ge-help-menu';
    const _wireMenuThumb = (menu) => {
      if (!menu || menu.__geThumbWired) return;
      menu.__geThumbWired = true;
      let thumb = menu.querySelector(':scope > .ge-menu-thumb');
      if (!thumb) {
        thumb = document.createElement('span');
        thumb.className = 'ge-menu-thumb';
        menu.appendChild(thumb);
      }
      const sync = () => {
        const sh = menu.scrollHeight;
        const ch = menu.clientHeight;
        if (sh - ch <= 1) { thumb.style.display = 'none'; return; }
        const h = Math.max(18, Math.round((ch / sh) * ch));
        const top = (menu.scrollTop / (sh - ch)) * (ch - h);
        thumb.style.display = 'block';
        thumb.style.height = h + 'px';
        thumb.style.transform = `translateY(${Math.round(top)}px)`;
      };
      menu.addEventListener('scroll', sync);
      if (typeof MutationObserver !== 'undefined') {
        const mo = new MutationObserver(sync);
        mo.observe(menu, { attributes: true, attributeFilter: ['hidden', 'style', 'class'] });
        _onEditorSessionEnd(() => mo.disconnect());
      }
      sync();
    };
    const _wireMenuThumbs = () => topBar.querySelectorAll(_menuSel).forEach(_wireMenuThumb);
    _wireMenuThumbs();
  }

  // Guarantee all twelve Photoshop menus stay visible: if the flat menu bar
  // overflows its track, collapse the right group to icon-only Import/Save
  // before Window/Help scroll out of view.
  {
    const syncTopbarCompact = () => {
      const left = topBar.querySelector('.ge-topbar-left');
      if (!left) return;
      topBar.classList.toggle('ge-topbar-compact', left.scrollWidth - left.clientWidth > 1);
    };
    syncTopbarCompact();
    window.addEventListener('resize', syncTopbarCompact, { signal });
    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(syncTopbarCompact);
      ro.observe(topBar);
      _onEditorSessionEnd(() => ro.disconnect());
    }
  }

  // Maximize/restore the editor frame. The editor opens full-viewport by
  // default (Photoshop-style); the toggle remembers a user's windowed
  // preference in localStorage.
  let setEditorWindowed = null;
  {
    const MAX_KEY = 'ge-editor-windowed';
    let windowed = false;
    try { windowed = localStorage.getItem(MAX_KEY) === '1'; } catch (_) {}
    const _MAX_ICON_EXPAND = '<polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/>';
    const _MAX_ICON_RESTORE = '<polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/><line x1="14" y1="10" x2="21" y2="3"/><line x1="3" y1="21" x2="10" y2="14"/>';
    // While the editor is in fullscreen, tuck the app's left nav away (collapse
    // it to its icon rail) so the canvas gets the width; restore it when the
    // editor returns to a window.
    let _sidebarPrevCollapsed = null;
    const _setAppSidebar = (collapsed) => {
      const html = document.documentElement;
      const sb = document.getElementById('sidebar');
      const rail = document.getElementById('icon-rail');
      html.classList.remove('ody-sidebar-off');
      html.classList.toggle('ody-sidebar-mini', collapsed);
      if (sb) sb.classList.toggle('hidden', collapsed);
      if (rail) rail.classList.toggle('rail-hidden', !collapsed);
      try { window.syncRailSide?.(); } catch (_) {}
    };
    const applyMaxState = (isWindowed) => {
      container.classList.toggle('ge-editor-windowed', isWindowed);
      if (!isWindowed) {
        if (_sidebarPrevCollapsed === null) {
          const sb = document.getElementById('sidebar');
          _sidebarPrevCollapsed = sb ? sb.classList.contains('hidden') : false;
        }
        _setAppSidebar(true);
      } else if (_sidebarPrevCollapsed !== null) {
        _setAppSidebar(_sidebarPrevCollapsed);
        _sidebarPrevCollapsed = null;
      }
      const btn = document.getElementById('ge-maximize-toggle');
      if (!btn) return;
      btn.classList.toggle('is-windowed', isWindowed);
      btn.setAttribute('aria-pressed', String(isWindowed));
      btn.title = isWindowed ? 'Maximize editor' : 'Restore editor window';
      // One SVG, swapped between the expand and restore shapes.
      const icon = btn.querySelector('.ge-max-icon');
      if (icon) icon.innerHTML = isWindowed ? _MAX_ICON_RESTORE : _MAX_ICON_EXPAND;
    };
    applyMaxState(windowed);
    document.getElementById('ge-maximize-toggle')?.addEventListener('click', () => {
      windowed = !windowed;
      try { localStorage.setItem(MAX_KEY, windowed ? '1' : '0'); } catch (_) {}
      applyMaxState(windowed);
    });
    setEditorWindowed = (isWindowed) => {
      windowed = !!isWindowed;
      try { localStorage.setItem(MAX_KEY, windowed ? '1' : '0'); } catch (_) {}
      applyMaxState(windowed);
    };
  }

  // Contextual tool options bar — mirrors the right-panel controls for
  // the active tool (Photoshop-style). Its body is populated once the
  // right-panel controls exist, since it delegates to them.
  const optionsBar = _buildOptionsBar();
  optionsBar.addEventListener('ge-editor-prefs-change', () => { _schedulePersist(); });
  container.appendChild(optionsBar);

  // The open documents are surfaced as tabs in the GALLERY tab bar (see
  // _renderEditorDocTabs) — the editor has no separate title-bar strip. The
  // primary actions (Import, Save) live in the topbar row with File/Edit/…,
  // and the maximize control moves up into the modal header.
  {
    const topbarRight = topBar.querySelector('.ge-topbar-right') || topBar;
    const importBtn = topBar.querySelector('#ge-import-topbar');
    const saveWrap = topBar.querySelector('.ge-save-wrap');
    const maxBtn = topBar.querySelector('#ge-maximize-toggle');
    if (importBtn) topbarRight.appendChild(importBtn);
    if (saveWrap) topbarRight.appendChild(saveWrap);
    // The editor's maximize control moves up into the modal header, sitting
    // next to the window's own minimize (_) and close (×) buttons. Adopt their
    // class so it reads as one matched set (no bespoke title-bar sizing).
    if (maxBtn) {
      maxBtn.classList.remove('ge-btn', 'ge-btn-sm', 'ge-win-btn');
      maxBtn.classList.add('modal-minimize-btn', 'ge-header-max-btn');
      const header = state.container?.closest('.modal')?.querySelector('.modal-header')
        || document.querySelector('#gallery-modal .modal-header');
      if (header) {
        // The button is adopted out of the editor container, so rebuilding the
        // editor (File > New, opening another document) used to leave the
        // previous copy behind in the modal header and stack up duplicates.
        header.querySelectorAll('.ge-header-max-btn').forEach((stale) => stale.remove());
        const anchor = header.querySelector('.modal-minimize-btn:not(.ge-header-max-btn)')
          || header.querySelector('.modal-close, .close-btn');
        if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(maxBtn, anchor);
        else header.appendChild(maxBtn);
      }
    }
  }

  // Editor body (toolbar + canvas + panel)
  const editorBody = document.createElement('div');
  editorBody.className = 'ge-editor-body';
  // Wrap the tool rail so a "more tools" chevron can overlay its right edge on
  // phones (the rail scrolls sideways; the fade alone read as a hard clip).
  {
    const toolbarWrap = document.createElement('div');
    toolbarWrap.className = 'ge-toolbar-wrap';
    toolbarWrap.appendChild(toolbar);
    const toolbarMore = document.createElement('button');
    toolbarMore.type = 'button';
    toolbarMore.className = 'ge-tool-more';
    toolbarMore.title = 'More tools';
    toolbarMore.setAttribute('aria-label', 'More tools');
    toolbarMore.textContent = '\u203A';
    toolbarMore.addEventListener('click', () => {
      toolbar.scrollBy({ left: Math.max(160, Math.round(toolbar.clientWidth * 0.6)), behavior: 'smooth' });
    });
    toolbarWrap.appendChild(toolbarMore);
    const syncMore = () => {
      const max = toolbar.scrollWidth - toolbar.clientWidth;
      toolbarMore.classList.toggle('is-visible', max - toolbar.scrollLeft > 8);
    };
    toolbar.addEventListener('scroll', syncMore, { passive: true });
    window.addEventListener('resize', syncMore, { signal });
    requestAnimationFrame(syncMore);
    editorBody.appendChild(toolbarWrap);
  }

  return { optionsBar, editorBody };
}
