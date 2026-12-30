/**
 * Searchable model dropdown for the image editor's AI settings.
 *
 * Wraps an existing <select> (which stays the source of truth for saving and
 * for the model loaders) and replaces its native popup with a small menu that
 * has a search box and a "Show all models" toggle. Models the capability
 * classifier didn't recognise are options tagged data-ge-extra="1"; they stay
 * hidden until Show all is enabled.
 */

import { topPortalZ } from '../toolWindowZOrder.js';

let _closeActive = null;

export function enhanceModelSelect(select) {
  if (!select || select._geModelEnhanced) return;

  select._geModelEnhanced = true;
  select.classList.add('ge-model-native');

  const field = document.createElement('div');
  field.className = 'ge-model-field';
  const trigger = document.createElement('button');
  trigger.type = 'button';
  trigger.className = 'ge-model-trigger';
  trigger.setAttribute('aria-haspopup', 'listbox');
  trigger.innerHTML = '<span class="ge-model-trigger-label"></span>'
    + '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>';
  select.parentNode.insertBefore(field, select);
  field.appendChild(trigger);
  field.appendChild(select);

  let panel = null;
  let showAll = false;
  let query = '';

  const isExtra = option => option?.dataset?.geExtra === '1';
  const isSentinel = option => option?.value === '__serve_cookbook__';
  const isSeparator = option => option?.disabled && !option.value && !isSentinel(option);

  function currentLabel() {
    const option = select.options[select.selectedIndex];
    const text = (option?.textContent || '').trim();
    return text && text !== '──────────' ? text : 'Choose a model';
  }

  function syncLabel() {
    const label = currentLabel();
    trigger.querySelector('.ge-model-trigger-label').textContent = label;
    trigger.title = label;
    if (panel) render();
  }

  select._geModelRefresh = syncLabel;

  function choose(option) {
    if (!option) return;
    select.value = option.value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    syncLabel();
    closePanel();
  }

  function render() {
    if (!panel) return;
    const list = panel.querySelector('.ge-model-list');
    const q = query.trim().toLowerCase();
    list.textContent = '';
    let shown = 0;

    for (const option of select.options) {
      if (isSeparator(option)) continue;
      if (isExtra(option) && !showAll) continue;
      const text = (option.textContent || '').trim();
      if (q && !text.toLowerCase().includes(q) && !String(option.value).toLowerCase().includes(q)) continue;

      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'ge-model-item';
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', option.value === select.value ? 'true' : 'false');
      if (option.value === select.value) item.classList.add('is-selected');
      if (isExtra(option)) {
        item.classList.add('is-extra');
        item.title = 'Not detected as an image model';
      }
      item.textContent = text;
      item.addEventListener('click', () => choose(option));
      list.appendChild(item);
      shown += 1;
    }

    if (!shown) {
      const empty = document.createElement('div');
      empty.className = 'ge-model-empty';
      empty.textContent = q ? 'No matching models' : 'No models available';
      list.appendChild(empty);
    }

    const toggle = panel.querySelector('.ge-model-showall');
    toggle.textContent = showAll ? 'Show recommended only' : 'Show all models';
    toggle.classList.toggle('is-on', showAll);
  }

  function position() {
    if (!panel) return;
    const rect = trigger.getBoundingClientRect();
    const margin = 8;
    const gap = 4;
    const width = Math.min(Math.max(260, rect.width), window.innerWidth - margin * 2);
    const availBelow = window.innerHeight - rect.bottom - gap - margin;
    const availAbove = rect.top - gap - margin;
    const below = availBelow >= Math.min(300, 200) || availBelow >= availAbove;
    const maxH = Math.max(140, Math.min(300, below ? availBelow : availAbove));
    panel.style.width = width + 'px';
    panel.style.left = Math.max(margin, Math.min(rect.left, window.innerWidth - width - margin)) + 'px';
    panel.style.maxHeight = maxH + 'px';
    panel.style.top = (below ? rect.bottom + gap : Math.max(margin, rect.top - gap - maxH)) + 'px';
    const list = panel.querySelector('.ge-model-list');
    list.style.maxHeight = Math.max(80, maxH - 82) + 'px';
  }

  function onDocDown(event) {
    if (!panel) return;
    if (panel.contains(event.target) || trigger.contains(event.target)) return;
    closePanel();
  }

  function onKey(event) {
    if (!panel) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closePanel();
      trigger.focus();
    }
  }

  function closePanel() {
    if (!panel) return;
    document.removeEventListener('mousedown', onDocDown, true);
    document.removeEventListener('keydown', onKey, true);
    panel.remove();
    panel = null;
    if (_closeActive === closePanel) _closeActive = null;
  }

  function openPanel() {
    if (panel) { closePanel(); return; }
    if (_closeActive) _closeActive();
    _closeActive = closePanel;

    panel = document.createElement('div');
    panel.className = 'ge-model-menu';
    panel.style.zIndex = String(Math.max(10060, topPortalZ()));
    panel.innerHTML = `
      <div class="ge-model-search">
        <input type="text" placeholder="Search models…" autocomplete="off" aria-label="Search models">
      </div>
      <div class="ge-model-list" role="listbox" aria-label="Models"></div>
      <div class="ge-model-foot">
        <button type="button" class="ge-model-showall">Show all models</button>
      </div>`;
    document.body.appendChild(panel);

    const input = panel.querySelector('input');
    input.addEventListener('input', () => { query = input.value; render(); });
    panel.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      closePanel();
      trigger.focus();
    });
    panel.querySelector('.ge-model-showall').addEventListener('click', () => {
      showAll = !showAll;
      render();
      input.focus();
    });

    render();
    position();
    document.addEventListener('mousedown', onDocDown, true);
    document.addEventListener('keydown', onKey, true);
    setTimeout(() => input.focus({ preventScroll: true }), 0);
  }

  trigger.addEventListener('click', (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (panel) closePanel();
    else openPanel();
  });

  new MutationObserver(() => syncLabel()).observe(select, { childList: true, subtree: true });
  syncLabel();
}
