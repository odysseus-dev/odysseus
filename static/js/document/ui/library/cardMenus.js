// frontend/src/features/documents/ui/library/cardMenus.js
/**
 * Shared Document Library card menus, long-press gesture, filter chips,
 * inline pagination button, domino cascade tracker, and relative timestamps.
 */

import { formatArchiveAge, formatRecentAge } from '/static/js/shared/domain/relativeTime.js';
import { topPortalZ } from '/static/js/toolWindowZOrder.js';
import { registerMenuDismiss, dismissOrRemove } from '/static/js/escMenuStack.js';
import { orderActionMenuItems, actionMenuRank, SELECT_MENU_ICON } from '/static/js/actionMenuOrder.js';

export const LIB_DD_ICONS = Object.freeze({
  open: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
  archive: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>',
  restore: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 9-9"/><polyline points="3 4 3 9 8 9"/></svg>',
  delete: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>',
  export: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
  clone: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  copy: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
});

export function setLibraryCountChipContent(chip, label, count) {
  const text = document.createElement('span');
  text.textContent = label;
  const value = document.createElement('strong');
  value.textContent = String(count);
  chip.replaceChildren(text, value);
}

export function createTabCascadeTracker() {
  const cascadedTabs = new Set();
  return function maybeCascadeGrid(grid, tabKey) {
    if (!grid || !tabKey || cascadedTabs.has(tabKey)) return;
    cascadedTabs.add(tabKey);
    grid.classList.add('doclib-just-opened');
    setTimeout(() => grid.classList.remove('doclib-just-opened'), 900);
  };
}

export function appendInlineLoadMore(grid, totalCount, currentLimit, onClick) {
  if (!grid || !grid.parentElement) return;
  grid.parentElement.querySelectorAll(':scope > .doclib-inline-load-more').forEach(b => b.remove());
  if (totalCount <= currentLimit) return;
  const btn = document.createElement('button');
  btn.className = 'doclib-load-more doclib-inline-load-more';
  btn.textContent = `Load more (${currentLimit} of ${totalCount})`;
  btn.addEventListener('click', onClick);
  grid.parentElement.appendChild(btn);
}

export function formatLibraryRelativeTime(isoString) {
  if (!isoString) return '';
  const now = Date.now();
  const then = new Date(isoString).getTime();
  const diffS = Math.floor((now - then) / 1000);
  const recent = formatRecentAge(diffS);
  if (recent !== null) return recent;
  const diffD = Math.floor(diffS / 86400);
  if (diffD === 1) return 'yesterday';
  if (diffD < 14) return diffD + 'd ago';
  const diffW = Math.floor(diffD / 7);
  if (diffW < 8) return diffW + 'w ago';
  return new Date(isoString).toLocaleDateString();
}

export function formatArchiveRelativeTime(iso) {
  return formatArchiveAge(iso, Date.now());
}

/**
 * Long-press a list card to enter mobile bulk selection or open its kebab menu.
 * Movement beyond 10px or release before 500ms cancels the gesture.
 */
export function attachLongPressMenu(card, menuSelector) {
  let hold = null;
  let start = null;
  const cancel = () => {
    if (hold) { clearTimeout(hold); hold = null; }
    start = null;
  };
  card.addEventListener('pointerdown', (e) => {
    if (e.target.closest(menuSelector + ', .memory-select-cb, button')) return;
    start = { x: e.clientX, y: e.clientY };
    hold = setTimeout(() => {
      hold = null;
      card._suppressNextClick = true;
      setTimeout(() => { card._suppressNextClick = false; }, 400);
      if (navigator.vibrate) try { navigator.vibrate(15); } catch {}
      if (window.innerWidth <= 768 && ('ontouchstart' in window || navigator.maxTouchPoints > 0)) {
        const selectBtn = [...document.querySelectorAll('[id$="-select-btn"]')]
          .find(btn => btn.offsetParent !== null);
        if (selectBtn) {
          if (!selectBtn.classList.contains('active')) selectBtn.click();
          setTimeout(() => card.querySelector('.memory-select-cb')?.click(), 40);
          return;
        }
      }
      const btn = card.querySelector(menuSelector);
      if (btn) btn.click();
    }, 500);
  });
  card.addEventListener('pointermove', (e) => {
    if (!start) return;
    if (Math.hypot(e.clientX - start.x, e.clientY - start.y) > 10) cancel();
  });
  card.addEventListener('pointerup', cancel);
  card.addEventListener('pointercancel', cancel);
}

/**
 * Shared action dropdown for Document Library cards and mobile menus.
 */
export function showLibDropdown(anchor, items, opts) {
  opts = opts || {};
  const openForAnchor = [...document.querySelectorAll('._lib-dd')]
    .find(menu => menu._anchor === anchor);
  if (openForAnchor) {
    if (typeof openForAnchor._dismiss === 'function') openForAnchor._dismiss();
    else openForAnchor.remove();
    return;
  }
  document.querySelectorAll('._lib-dd').forEach(dismissOrRemove);

  const dd = document.createElement('div');
  dd.className = 'dropdown session-dropdown-menu _lib-dd';
  dd._anchor = anchor;
  const menuItems = [...items];
  if (typeof opts.onSelect === 'function') {
    menuItems.push({ label: 'Select', menuOrder: 650, action: opts.onSelect, iconSvg: SELECT_MENU_ICON });
  }
  menuItems.push({
    label: 'Cancel',
    menuOrder: 1000,
    cancel: true,
    action: opts.onCancel,
    iconSvg: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
  });

  const orderedItems = orderActionMenuItems(menuItems);
  let addedActionDivider = false;
  let _unreg = () => {};
  const close = (e) => { if (!dd.contains(e.target)) teardown(); };
  const teardown = () => {
    _unreg();
    _unreg = () => {};
    document.removeEventListener('click', close);
    dd.remove();
  };

  for (const [index, item] of orderedItems.entries()) {
    if (!addedActionDivider && index > 0 && actionMenuRank(item) >= 700) {
      const divider = document.createElement('div');
      divider.className = 'dropdown-divider';
      dd.appendChild(divider);
      addedActionDivider = true;
    }
    const row = document.createElement('div');
    row.className = 'dropdown-item-compact' + (item.danger ? ' dropdown-item-danger' : '') + (item.cancel ? ' dropdown-cancel-mobile' : '');
    const iconKey = item.icon || item.label.toLowerCase();
    const iconSvg = item.iconSvg || LIB_DD_ICONS[iconKey] || '';
    row.innerHTML = (iconSvg ? '<span class="dropdown-icon">' + iconSvg + '</span>' : '') + '<span>' + item.label + '</span>';
    row.addEventListener('click', (e) => {
      e.stopPropagation();
      teardown();
      if (typeof item.action === 'function') item.action();
    });
    dd.appendChild(row);
  }

  document.body.appendChild(dd);
  const rect = anchor.getBoundingClientRect();
  dd.style.right = (window.innerWidth - rect.right) + 'px';
  dd.style.top = (rect.bottom + 4) + 'px';
  dd.style.display = 'block';
  dd.style.zIndex = String(topPortalZ());
  requestAnimationFrame(() => {
    const mr = dd.getBoundingClientRect();
    if (mr.bottom > window.innerHeight - 8) {
      dd.style.top = (rect.top - mr.height - 2) + 'px';
    }
    if (mr.left < 8) { dd.style.left = '8px'; dd.style.right = 'auto'; }
  });

  setTimeout(() => document.addEventListener('click', close), 0);
  _unreg = registerMenuDismiss(teardown);
  dd._dismiss = teardown;

  let _swipeStart = null;
  let _swipeDy = 0;
  dd.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1) return;
    _swipeStart = { x: e.touches[0].clientX, y: e.touches[0].clientY };
    _swipeDy = 0;
    dd.style.transition = '';
  }, { passive: true });
  dd.addEventListener('touchmove', (e) => {
    if (!_swipeStart || e.touches.length !== 1) return;
    const dx = e.touches[0].clientX - _swipeStart.x;
    const dy = e.touches[0].clientY - _swipeStart.y;
    if (Math.abs(dy) < Math.abs(dx)) { _swipeStart = null; return; }
    if (dy > 0) {
      _swipeDy = dy;
      dd.style.transform = 'translateY(' + dy + 'px)';
      dd.style.opacity = String(Math.max(0.3, 1 - dy / 240));
    }
  }, { passive: true });
  dd.addEventListener('touchend', () => {
    if (!_swipeStart) return;
    _swipeStart = null;
    if (_swipeDy > 60) {
      dd.style.transition = 'transform 0.15s ease, opacity 0.15s ease';
      dd.style.transform = 'translateY(120px)';
      dd.style.opacity = '0';
      _unreg();
      _unreg = () => {};
      document.removeEventListener('click', close);
      setTimeout(() => dd.remove(), 160);
    } else {
      dd.style.transition = 'transform 0.18s ease, opacity 0.18s ease';
      dd.style.transform = '';
      dd.style.opacity = '';
    }
  });
}
