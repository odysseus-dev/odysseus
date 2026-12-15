// static/js/settings.js - Settings entry point and coordinator (ES6)
//
// The panels live in ./settings/*. This module builds the shared services
// (access resolution, the endpoint catalog, the model-default plumbing), wires
// the shell and initializes the panels once, in a fixed order. It keeps the
// public API that app.js, admin.js and the other callers depend on.

import uiModule from './ui.js?v=20261121spacefix1';
import searchModule from './search.js';
import { byId } from './settings/dom.js';
import { esc } from './settings/html.js';
import { createSettingsAccess } from './settings/access.js';
import { createEndpointCatalog } from './settings/endpointCatalog.js';
import { createModelDefaultCards } from './settings/modelDefaultCards.js';
import { createSettingsShell } from './settings/shell.js';
import { applySettingsSectionScopes } from './settings/scope.js';
import { postSettings as _postSettings } from './settings/api.js';
import { initTtsSettings, initSttSettings } from './settings/speech.js?v=20261103ttsclean1';
import { initImageSettings } from './settings/imageModels.js?v=20261103imagefix1';
import { getSettingsRegistryIssues } from './settings/registry.js';
import { bindSettingsSearch } from './settings/search.js';
import { bindSettingsSidebar } from './settings/sidebar.js';
import { bindSettingsNavigation } from './settings/navigation.js';
import {
  bindSettingsDrag,
  bindSettingsClose,
  bindOpenPromptModalLink,
} from './settings/lifecycle.js';
import { bindSettingsPeekToggle } from './settings/peek.js';
import { handleSettingsOauthReturn } from './settings/oauthReturn.js';
import { initDefaultChat } from './settings/defaultChat.js';
import { initTeacherModel } from './settings/teacherModel.js';
import { initUtilityModel } from './settings/utilityModel.js';
import { initVisionSettings } from './settings/visionModel.js';
import { initSearchSettings, initResearchSearchSettings } from './settings/searchProviders.js';
import { initResearchSettings } from './settings/researchModel.js';
import { initAgentSettings } from './settings/agent.js?v=20261205fullaccess1';
import { initDocumentWritingStyle } from './settings/writingStyle.js';
import { initAppearance, syncAppearanceCheckboxes } from './settings/appearance.js';
import { initShortcuts } from './settings/shortcuts.js';
import { initAccount } from './settings/account.js';
import { initIntegrations } from './settings/integrations/legacy.js';
import { initEmailSettings, initEmailAccountsSettings } from './settings/email.js';
import { initReminderSettings } from './settings/reminders.js';
import {
  initUnifiedIntegrations as _initUnifiedIntegrations,
  refreshIntegrationsForAccess,
} from './settings/integrations/unified.js?v=20261202intggallery1';

let initialized = false;
let modalEl = null;

// Show the caller's access in the modal: offered panels and scope labels.
// Safe to repeat; scope labels are replaced, not added.
function _applySettingsAccess(access) {
  if (!modalEl) return;
  _shell.syncAdminVisibility();
  applySettingsSectionScopes(modalEl, access);
}

// What this caller may change (see settings/access.js). Unknown until
// /api/auth/status answers; the first answer is shown in the modal if it is
// already built. The model catalogs and defaults depend on it, so they are
// built on the same resolver.
const _access = createSettingsAccess({
  onResolved(access) {
    _applySettingsAccess(access);
    // A list built while the lookup was failing is filled in once, now.
    refreshIntegrationsForAccess().catch(function(error) {
      console.warn('Could not refresh integrations after access resolved', error);
    });
  },
});
const _catalog = createEndpointCatalog({ resolveAccess: _access.resolve });
const _cards = createModelDefaultCards({ resolveAccess: _access.resolve, catalog: _catalog });

/* ── Settings shell coordination ──
   Panel activation side effects, the admin handoff, admin-only visibility and
   the public open/close API live in ./settings/shell.js. This coordinator only
   supplies the panel-owned pieces the shell needs. */
const _shell = createSettingsShell({
  getModal: () => modalEl,
  ensureInitialized: () => {
    if (!initialized) initAll();
    // Reopening Settings asks again after a failed status lookup.
    else if (!_access.isResolved()) _access.resolve().catch(function() {});
  },
  syncAppearanceCheckboxes: () => syncAppearanceCheckboxes(modalEl),
  refreshAiModelEndpoints: () => refreshAiModelEndpoints(),
  isAdmin: () => _access.canManage(),
  accountsEnabled: () => _access.accountsEnabled(),
  accessKnown: () => _access.known(),
  getAdminModule: () => window.adminModule,
});

function initAll() {
  modalEl = byId('settings-modal');

  // Who may change what comes from the server. Until it answers, the
  // model-default cards stay read-only; their Retry (or reopening Settings)
  // asks again. Access may already be known (an endpoint refresh can run
  // before Settings is first opened), so apply it here as well.
  _access.resolve().then(_applySettingsAccess, function(error) {
    console.warn('Settings access is unknown until /api/auth/status answers', error);
  });

  bindSettingsNavigation(modalEl, {
    openAdminTab: _shell.openAdminTab,
    onPanelActivated: _shell.onPanelActivated,
  });

  bindSettingsSearch(modalEl, {
    isAdmin: () => _access.canManage(),
    accountsEnabled: () => _access.accountsEnabled(),
    openPanel(tab) {
      const button = modalEl.querySelector(`[data-settings-tab="${tab}"]`);
      if (button) button.click();
    },
  });

  bindSettingsSidebar(modalEl);

  const registryIssues = getSettingsRegistryIssues(modalEl);
  if (registryIssues.length) {
    console.warn('Settings registry/DOM mismatch:', registryIssues);
  }

  bindSettingsDrag(modalEl);

  bindSettingsClose(modalEl, {
    closeSettings: close,
    isTouchInsideModal: () => uiModule.isTouchInsideModal(),
  });

  bindOpenPromptModalLink({
    getModal: () => modalEl,
    closeSettings: close,
  });

  bindSettingsPeekToggle(modalEl);
  initialized = true;
  initDefaultChat({ catalog: _catalog, cards: _cards });
  initTeacherModel({ catalog: _catalog });
  initUtilityModel({ catalog: _catalog, cards: _cards });
  initImageSettings({ restricted: _access.restricted });
  initVisionSettings({ catalog: _catalog });
  initTtsSettings({ restricted: _access.restricted });
  initSttSettings({ restricted: _access.restricted });
  initSearchSettings();
  initResearchSettings({ catalog: _catalog, cards: _cards });
  initResearchSearchSettings();
  initAgentSettings();
  initAppearance(modalEl, { canManage: _access.canManage });
  initAdultBlockSetting();
  initBrowserSettings();
  initShortcuts();
  initAccount();
  initIntegrations();
  initEmailSettings({ restricted: _access.restricted });
  initEmailAccountsSettings({ openSettings: open });
  initReminderSettings(modalEl, { canManage: _access.canManage, restricted: _access.restricted });
  initUnifiedIntegrations();
  initDocumentWritingStyle();
  initAiDefaultsGallery();
  initSettingsGalleries();
}


function _enhanceSearchableSelect(select) {
  if (!select || select.dataset.searchableReady === '1') return;
  select.dataset.searchableReady = '1';
  const wrap = document.createElement('div');
  wrap.className = 'searchable-select';
  select.parentNode.insertBefore(wrap, select);
  wrap.appendChild(select);
  select.classList.add('searchable-select-native');
  select.setAttribute('tabindex', '-1');

  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'searchable-select-btn';
  btn.setAttribute('aria-haspopup', 'listbox');
  btn.setAttribute('aria-expanded', 'false');
  const valueEl = document.createElement('span');
  valueEl.className = 'searchable-select-value';
  const caret = document.createElement('span');
  caret.className = 'searchable-select-caret';
  caret.setAttribute('aria-hidden', 'true');
  caret.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';
  btn.append(valueEl, caret);

  const menu = document.createElement('div');
  menu.className = 'searchable-select-menu';
  menu.style.display = 'none';
  menu.innerHTML = '<div class="searchable-select-search-row"><input type="search" class="searchable-select-search" placeholder="Search…" autocomplete="off" aria-label="Search options"></div><div class="searchable-select-list" role="listbox"></div><div class="searchable-select-empty" hidden>No matches</div>';
  const input = menu.querySelector('.searchable-select-search');
  const list = menu.querySelector('.searchable-select-list');
  const empty = menu.querySelector('.searchable-select-empty');
  wrap.append(btn, menu);

  const syncValue = () => {
    const opt = select.options[select.selectedIndex];
    valueEl.textContent = opt ? (opt.textContent || '').trim() : '—';
    btn.disabled = !!select.disabled;
  };
  const close = () => {
    menu.style.display = 'none';
    btn.setAttribute('aria-expanded', 'false');
  };
  const setActive = (el) => {
    list.querySelectorAll('.kb-active').forEach(n => n.classList.remove('kb-active'));
    if (el) { el.classList.add('kb-active'); el.scrollIntoView({ block: 'nearest' }); }
  };
  const choose = (index) => {
    const opt = select.options[index];
    if (!opt || opt.disabled) return;
    select.value = opt.value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    syncValue();
    close();
    btn.focus();
  };
  const renderList = () => {
    const q = input.value.trim().toLowerCase();
    list.innerHTML = '';
    let shown = 0;
    Array.from(select.options).forEach((opt, index) => {
      const label = (opt.textContent || '').trim();
      if (!q || `${label} ${opt.value}`.toLowerCase().includes(q)) {
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'searchable-select-option' + (opt.value === select.value ? ' selected' : '');
        item.setAttribute('role', 'option');
        item.setAttribute('aria-selected', opt.value === select.value ? 'true' : 'false');
        item.dataset.index = String(index);
        item.disabled = !!opt.disabled;
        item.textContent = label || '—';
        item.addEventListener('click', () => choose(index));
        list.appendChild(item);
        shown++;
      }
    });
    empty.hidden = shown > 0;
  };
  const openMenu = () => {
    if (select.disabled) return;
    input.value = '';
    renderList();
    menu.style.display = '';
    btn.setAttribute('aria-expanded', 'true');
    btn.classList.add('open');
    requestAnimationFrame(() => {
      if (window.innerWidth < 768) input.focus({ preventScroll: true });
      const selected = list.querySelector('.searchable-select-option.selected');
      if (selected) setActive(selected);
    });
  };
  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    if (menu.style.display === 'none') openMenu();
    else close();
  });
  btn.addEventListener('keydown', (e) => {
    if (['Enter', ' ', 'ArrowDown'].includes(e.key)) { e.preventDefault(); openMenu(); }
    else if (e.key === 'Escape') close();
  });
  menu.addEventListener('click', (e) => e.stopPropagation());
  input.addEventListener('input', renderList);
  menu.addEventListener('keydown', (e) => {
    const items = Array.from(list.querySelectorAll('.searchable-select-option:not(:disabled)'));
    const cur = items.findIndex(n => n.classList.contains('kb-active'));
    if (e.key === 'Escape') { e.preventDefault(); close(); btn.focus(); }
    else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!items.length) return;
      const next = e.key === 'ArrowDown'
        ? (cur < items.length - 1 ? cur + 1 : 0)
        : (cur > 0 ? cur - 1 : items.length - 1);
      setActive(items[next]);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const active = items.find(n => n.classList.contains('kb-active')) || items[0];
      if (active) active.click();
    }
  });
  document.addEventListener('click', (e) => { if (!wrap.contains(e.target)) close(); });
  select.addEventListener('change', syncValue);
  new MutationObserver(syncValue).observe(select, { childList: true, subtree: true, attributes: true, attributeFilter: ['disabled'] });
  syncValue();
}

function enhanceAiDefaultSelects(panel) {
  panel.querySelectorAll('select.settings-select:not([data-searchable-ready])').forEach(_enhanceSearchableSelect);
}

function initAiDefaultsGallery() {
  const panel = modalEl?.querySelector('[data-settings-panel="ai"]');
  if (!panel || panel.dataset.aiGalleryReady === '1') return;
  const cards = Array.from(panel.querySelectorAll(':scope > .admin-card'));
  const byKey = new Map();
  cards.forEach(card => {
    const text = (card.querySelector('h2')?.textContent || '').trim();
    const config = AI_DEFAULT_CONFIG.find(item => item.match.test(text));
    if (config && !byKey.has(config.key)) byKey.set(config.key, card);
  });
  if (!byKey.size) return;

  const home = document.createElement('div');
  home.className = 'admin-card ai-defaults-home';
  home.innerHTML = `<h2><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:5px;opacity:0.6"><path d="M12 3l1.9 4.6L18.5 9l-4.6 1.9L12 15.5l-1.9-4.6L5.5 9l4.6-1.4L12 3z"/><path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15z"/></svg>AI Defaults</h2><div class="admin-toggle-sub" style="margin-bottom:8px">Choose a role to configure the model or behavior it uses.</div><div id="ai-defaults-gallery" class="intg-grid"></div>`;
  panel.insertBefore(home, cards[0] || null);
  const grid = home.querySelector('#ai-defaults-gallery');
  const items = AI_DEFAULT_CONFIG.map(config => {
    const card = byKey.get(config.key);
    if (!card) return null;
    card.classList.add('ai-default-role');
    card.hidden = true;
    const back = document.createElement('button');
    back.type = 'button';
    back.className = 'gallery-back-btn ai-default-back';
    back.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>All defaults';
    back.addEventListener('click', showHome);
    card.prepend(back);
    return { ...config, card };
  }).filter(Boolean);

  function refresh() {
    grid.innerHTML = items.map(item => {
      const state = aiDefaultState(item.key);
      return `<article class="intg-card intg-tile ai-default-tile" role="button" tabindex="0" data-ai-default-key="${item.key}" aria-label="Configure ${esc(item.title)}">
        <div class="intg-tile-top"><span class="intg-logo">${AI_DEFAULT_LOGOS[item.key] || ''}</span><div class="intg-tile-title"><div class="intg-name">${esc(item.title)}</div><div class="intg-cat">${esc(item.category)}</div></div></div>
        <div class="intg-summary" title="${esc(state.detail || state.value)}">${esc(state.value)}</div>
        <div class="intg-tile-foot"><span class="intg-status intg-status-${state.tone}"><span class="intg-status-dot"></span>${esc(state.status)}</span><span class="intg-manage">Configure <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span></div>
      </article>`;
    }).join('');
  }

  function showHome() {
    items.forEach(item => { item.card.hidden = true; });
    home.hidden = false;
    refresh();
    setTimeout(() => home.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
  }

  function showCard(key) {
    const item = items.find(entry => entry.key === key);
    if (!item) return;
    home.hidden = true;
    items.forEach(entry => { entry.card.hidden = entry.key !== key; });
    setTimeout(() => item.card.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
  }

  grid.addEventListener('click', event => {
    const tile = event.target.closest('[data-ai-default-key]');
    if (tile) showCard(tile.dataset.aiDefaultKey);
  });
  grid.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const tile = event.target.closest('[data-ai-default-key]');
    if (!tile) return;
    event.preventDefault();
    showCard(tile.dataset.aiDefaultKey);
  });
  panel.addEventListener('change', refresh);
  panel.addEventListener('input', refresh);
  new MutationObserver(() => {
    if (!panel.classList.contains('hidden')) refresh();
  }).observe(panel, { attributes: true, attributeFilter: ['class'] });
  [0, 500, 1500].forEach(delay => setTimeout(refresh, delay));
  enhanceAiDefaultSelects(panel);
  new MutationObserver(() => enhanceAiDefaultSelects(panel)).observe(panel, { childList: true, subtree: true });
  panel.dataset.aiGalleryReady = '1';
  refresh();
}

function aiDefaultSelectText(id) {
  const select = el(id);
  if (!select || !select.value) return '';
  return (select.selectedOptions?.[0]?.textContent || '').trim();
}

function aiDefaultState(key) {
  if (key === 'chat') {
    const model = aiDefaultSelectText('set-defaultModelSelect');
    const endpoint = aiDefaultSelectText('set-defaultEpSelect');
    return model
      ? { value: model, detail: endpoint, status: 'Configured', tone: 'ok' }
      : { value: 'App default', detail: 'Uses the app-wide default endpoint and model', status: 'App default', tone: 'muted' };
  }
  if (key === 'utility') {
    const model = aiDefaultSelectText('set-utilityModelSelect');
    const endpoint = aiDefaultSelectText('set-utilityEpSelect');
    return model
      ? { value: model, detail: endpoint, status: 'Configured', tone: 'ok' }
      : { value: 'Same as chat', detail: 'Background tasks use the chat model', status: 'Inherited', tone: 'muted' };
  }
  if (key === 'vision') {
    const enabled = el('set-visionEnabledToggle')?.checked !== false;
    if (!enabled) return { value: 'Off', detail: 'Image understanding is disabled', status: 'Off', tone: 'muted' };
    const model = aiDefaultSelectText('set-vlModelSelect');
    return model
      ? { value: model, detail: 'Vision model', status: 'Configured', tone: 'ok' }
      : { value: 'Auto-detect', detail: 'Automatically picks a vision model', status: 'Automatic', tone: 'muted' };
  }
  if (key === 'research') {
    const model = aiDefaultSelectText('set-researchModel');
    const endpoint = aiDefaultSelectText('set-researchEndpoint');
    return model
      ? { value: model, detail: endpoint, status: 'Configured', tone: 'ok' }
      : { value: 'Same as chat', detail: 'Deep Research uses the chat model', status: 'Inherited', tone: 'muted' };
  }
  if (key === 'image') {
    const enabled = el('set-imgEnabledToggle')?.checked === true;
    if (!enabled) return { value: 'Off', detail: 'Image generation is disabled', status: 'Off', tone: 'muted' };
    const model = aiDefaultSelectText('set-imgModelSelect') || 'Auto-detect';
    const quality = aiDefaultSelectText('set-imgQualitySelect');
    return { value: model, detail: quality, status: 'Enabled', tone: 'ok' };
  }
  if (key === 'speech') {
    if (el('set-ttsEnabledToggle')?.checked === false) {
      return { value: 'Off', detail: 'Read-aloud is disabled', status: 'Off', tone: 'muted' };
    }
    const providerSelect = el('set-ttsProviderSelect');
    const provider = providerSelect?.value || '';
    const providerLabel = aiDefaultSelectText('set-ttsProviderSelect');
    if (provider === 'disabled') return { value: 'Off', detail: 'Read-aloud is disabled', status: 'Off', tone: 'muted' };
    if (provider === 'browser') return { value: 'Browser voice', detail: 'Uses the browser speech engine', status: 'Browser', tone: 'ok' };
    if (provider === 'custom') {
      const model = (el('set-ttsModelInput')?.value || '').trim() || aiDefaultSelectText('set-ttsModelSelect') || 'Default model';
      return { value: model, detail: 'Custom OpenAI-compatible endpoint', status: 'Custom', tone: 'ok' };
    }
    const model = (el('set-ttsModelInput')?.value || '').trim() || aiDefaultSelectText('set-ttsModelSelect');
    return {
      value: model || 'Endpoint voice',
      detail: providerLabel || 'TTS endpoint',
      status: 'Enabled',
      tone: 'ok',
    };
  }
  if (key === 'writing') {
    const style = (el('set-document-style')?.value || '').trim();
    if (!style) return { value: 'Default style', detail: 'No custom writing style', status: 'Default', tone: 'muted' };
    const firstLine = style.split('\n')[0].trim();
    return {
      value: firstLine.length > 72 ? `${firstLine.slice(0, 69)}...` : firstLine,
      detail: 'Custom writing style',
      status: 'Custom',
      tone: 'ok',
    };
  }
  return { value: 'Default', detail: '', status: 'Default', tone: 'muted' };
}

const el = byId;

function syncAdultBlockCheckboxes(enabled) {
  var chk = el('settings-block-adult');
  if (chk) chk.checked = enabled === true;
}

async function initAdultBlockSetting() {
  var chk = el('settings-block-adult');
  if (!chk) return;
  var card = chk.closest('.admin-card');
  if (card) card.style.display = 'none';

  var admin = !!window._isAdmin;
  if (!admin) {
    try {
      var status = await fetch('/api/auth/status', { credentials: 'same-origin' });
      var info = status.ok ? await status.json() : null;
      window._isAdmin = admin = !!(info && info.is_admin);
    } catch (_) {}
  }
  if (!admin) return;
  if (card) card.style.display = '';

  if (chk.dataset.adultBound === '1') return;
  chk.dataset.adultBound = '1';

  fetch('/api/prefs/browser_block_adult', { credentials: 'same-origin' })
    .then(function(res) { return res.ok ? res.json() : null; })
    .then(function(data) { if (data) syncAdultBlockCheckboxes(data.value === true); })
    .catch(function() {});

  chk.addEventListener('change', async function() {
    var enabled = chk.checked;
    chk.disabled = true;
    try {
      var res = await fetch('/api/prefs/browser_block_adult', {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ value: enabled }),
      });
      if (!res.ok) throw new Error('save failed');
      syncAdultBlockCheckboxes(enabled);
      if (uiModule && uiModule.showToast) {
        uiModule.showToast(enabled
          ? 'Adult and gambling sites are blocked in Browser.'
          : 'Adult and gambling site blocking is off.');
      }
    } catch (_) {
      syncAdultBlockCheckboxes(!enabled);
      if (uiModule && uiModule.showToast) {
        uiModule.showToast('Could not save that setting.');
      }
    } finally {
      chk.disabled = false;
    }
  });
}

/* ── Browser tab: home page and browsing data ── */
function syncClearOnCloseCheckbox(enabled) {
  var chk = el('settings-browser-clear-close');
  if (chk) chk.checked = enabled === true;
}

function initBrowserSettings() {
  var home = el('settings-browser-home');
  var saveBtn = el('settings-browser-home-save');
  var resetBtn = el('settings-browser-home-reset');
  var homeMsg = el('settings-browser-home-msg');
  var clearClose = el('settings-browser-clear-close');
  var blockAds = el('settings-block-ads');
  var clearNow = el('settings-browser-clear-now');
  var restartBtn = el('settings-browser-restart');
  var restartMsg = el('settings-browser-restart-msg');

  function setRestartMsg(text, isError) {
    if (!restartMsg) return;
    restartMsg.textContent = text;
    restartMsg.style.color = isError
      ? 'var(--red)'
      : 'color-mix(in srgb, var(--fg) 55%, transparent)';
  }

  function setHomeMsg(text, isError) {
    if (!homeMsg) return;
    homeMsg.textContent = text;
    homeMsg.style.color = isError
      ? 'var(--red)'
      : 'color-mix(in srgb, var(--fg) 55%, transparent)';
  }

  async function loadBrowserPrefs() {
    try {
      var res = await fetch('/api/prefs', { credentials: 'same-origin' });
      if (!res.ok) return;
      var prefs = await res.json();
      if (!prefs || typeof prefs !== 'object') return;
      if (home && home.dataset.touched !== '1') {
        home.value = typeof prefs.browser_home_url === 'string' ? prefs.browser_home_url : '';
      }
      syncClearOnCloseCheckbox(prefs.browser_clear_on_close === true);
      if (blockAds) blockAds.checked = prefs.browser_block_ads !== false;
    } catch (_) {}
  }

  async function saveHome(value) {
    if (!home || !saveBtn) return;
    saveBtn.disabled = true;
    setHomeMsg('Saving…', false);
    try {
      var res = await fetch('/api/prefs/browser_home_url', {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ value: value }),
      });
      var data = await res.json().catch(function() { return {}; });
      if (!res.ok) throw new Error(data.detail || 'Could not save that home page.');
      home.value = typeof data.value === 'string' ? data.value : '';
      delete home.dataset.touched;
      setHomeMsg(home.value ? 'Saved. New tabs open this page.' : 'Using the default search page.', false);
      if (uiModule && uiModule.showToast) uiModule.showToast('Browser home page saved.');
    } catch (error) {
      setHomeMsg(error.message || 'Could not save that home page.', true);
      if (uiModule && uiModule.showToast) uiModule.showToast(error.message || 'Could not save that home page.');
      if (home) home.focus();
    } finally {
      saveBtn.disabled = false;
    }
  }

  if (home && home.dataset.browserHomeBound !== '1') {
    home.dataset.browserHomeBound = '1';
    home.addEventListener('input', function() { home.dataset.touched = '1'; });
    home.addEventListener('keydown', function(event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        saveHome(home.value.trim());
      }
    });
  }
  if (saveBtn && saveBtn.dataset.browserHomeBound !== '1') {
    saveBtn.dataset.browserHomeBound = '1';
    saveBtn.addEventListener('click', function() { saveHome(home ? home.value.trim() : ''); });
  }
  if (resetBtn && resetBtn.dataset.browserHomeBound !== '1') {
    resetBtn.dataset.browserHomeBound = '1';
    resetBtn.addEventListener('click', function() {
      if (home) home.value = '';
      saveHome('');
    });
  }

  if (blockAds && blockAds.dataset.browserAdsBound !== '1') {
    blockAds.dataset.browserAdsBound = '1';
    blockAds.addEventListener('change', async function() {
      var enabled = blockAds.checked;
      blockAds.disabled = true;
      try {
        var res = await fetch('/api/prefs/browser_block_ads', {
          method: 'PUT',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ value: enabled }),
        });
        if (!res.ok) throw new Error('save failed');
        if (uiModule && uiModule.showToast) {
          uiModule.showToast(enabled
            ? 'Ad and tracker blocking is on for Browser.'
            : 'Ad and tracker blocking is off for Browser.');
        }
      } catch (_) {
        blockAds.checked = !enabled;
        if (uiModule && uiModule.showToast) {
          uiModule.showToast('Could not save that setting.');
        }
      } finally {
        blockAds.disabled = false;
      }
    });
  }

  if (clearClose && clearClose.dataset.browserClearBound !== '1') {
    clearClose.dataset.browserClearBound = '1';
    clearClose.addEventListener('change', async function() {
      var enabled = clearClose.checked;
      clearClose.disabled = true;
      try {
        var res = await fetch('/api/prefs/browser_clear_on_close', {
          method: 'PUT',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ value: enabled }),
        });
        if (!res.ok) throw new Error('save failed');
        syncClearOnCloseCheckbox(enabled);
        if (uiModule && uiModule.showToast) {
          uiModule.showToast(enabled
            ? 'Browser data will be cleared when it closes.'
            : 'Browser data will be kept when it closes.');
        }
      } catch (_) {
        syncClearOnCloseCheckbox(!enabled);
        if (uiModule && uiModule.showToast) uiModule.showToast('Could not save that setting.');
      } finally {
        clearClose.disabled = false;
      }
    });
  }

  if (clearNow && clearNow.dataset.browserClearBound !== '1') {
    clearNow.dataset.browserClearBound = '1';
    clearNow.addEventListener('click', async function() {
      if (!window.confirm('Clear all Browser data? This closes the browser and deletes cookies, history, cache, and logins.')) return;
      clearNow.disabled = true;
      var label = clearNow.textContent;
      clearNow.textContent = 'Clearing…';
      try {
        var res = await fetch('/api/live-browser/clear-data', {
          method: 'POST',
          credentials: 'same-origin',
        });
        var data = await res.json().catch(function() { return {}; });
        if (!res.ok) throw new Error(data.detail || 'Could not clear browser data.');
        if (uiModule && uiModule.showToast) {
          uiModule.showToast(data.cleared ? 'Browser data cleared.' : 'Browser data was already clear.');
        }
      } catch (error) {
        if (uiModule && uiModule.showToast) uiModule.showToast(error.message || 'Could not clear browser data.');
      } finally {
        clearNow.disabled = false;
        clearNow.textContent = label;
      }
    });
  }

  if (restartBtn && restartBtn.dataset.browserRestartBound !== '1') {
    restartBtn.dataset.browserRestartBound = '1';
    restartBtn.addEventListener('click', async function() {
      var label = restartBtn.textContent;
      restartBtn.disabled = true;
      restartBtn.textContent = 'Restarting…';
      setRestartMsg('', false);
      try {
        var statusRes = await fetch('/api/live-browser/status', { credentials: 'same-origin' });
        var status = await statusRes.json().catch(function() { return {}; });
        if (!statusRes.ok) throw new Error(status.detail || 'Could not read browser status.');
        if (!status.running) {
          setRestartMsg('Browser is not running.', true);
          if (uiModule && uiModule.showToast) uiModule.showToast('Browser is not running.');
          return;
        }
        if (!window.confirm('Restart the Browser? Open tabs will close, but your logins stay.')) {
          setRestartMsg('', false);
          return;
        }
        var stopRes = await fetch('/api/live-browser/stop', {
          method: 'POST',
          credentials: 'same-origin',
        });
        if (!stopRes.ok) {
          var stopData = await stopRes.json().catch(function() { return {}; });
          throw new Error(stopData.detail || 'Could not stop Browser.');
        }
        var target = typeof status.url === 'string' && status.url && status.url !== 'about:blank' ? status.url : '';
        var startRes = await fetch('/api/live-browser/start', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: target }),
        });
        var startData = await startRes.json().catch(function() { return {}; });
        if (!startRes.ok) throw new Error(startData.detail || 'Could not restart Browser.');
        setRestartMsg('Restarted.', false);
        if (uiModule && uiModule.showToast) uiModule.showToast('Browser restarted.');
      } catch (error) {
        setRestartMsg(error.message || 'Could not restart Browser.', true);
        if (uiModule && uiModule.showToast) uiModule.showToast(error.message || 'Could not restart Browser.');
      } finally {
        restartBtn.disabled = false;
        restartBtn.textContent = label;
      }
    });
  }

  loadBrowserPrefs();
  initRemoteBlocklistSetting();
}

function initRemoteBlocklistSetting() {
  var card = el('settings-browser-blocklist-card');
  var input = el('settings-browser-blocklist-url');
  var saveBtn = el('settings-browser-blocklist-save');
  var resetBtn = el('settings-browser-blocklist-reset');
  var msg = el('settings-browser-blocklist-msg');
  if (!card || !input || !saveBtn) return;

  function setMsg(text, isError) {
    if (!msg) return;
    msg.textContent = text;
    msg.style.color = isError
      ? 'var(--red)'
      : 'color-mix(in srgb, var(--fg) 55%, transparent)';
  }

  async function requireAdmin() {
    if (window._isAdmin) return true;
    try {
      var res = await fetch('/api/auth/status', { credentials: 'same-origin' });
      var data = res.ok ? await res.json() : null;
      window._isAdmin = !!(data && data.is_admin);
    } catch (_) {}
    return !!window._isAdmin;
  }

  async function save(value) {
    saveBtn.disabled = true;
    setMsg('Saving…', false);
    try {
      var res = await fetch('/api/auth/settings', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ browser_blocklist_url: value }),
      });
      var data = await res.json().catch(function() { return {}; });
      if (!res.ok) throw new Error(data.detail || 'Could not save that blocklist URL.');
      input.value = typeof data.browser_blocklist_url === 'string' ? data.browser_blocklist_url : '';
      delete input.dataset.touched;
      setMsg(input.value
        ? 'Saved. Applies to every user\'s Browser.'
        : 'Remote blocklist disabled.', false);
      if (uiModule && uiModule.showToast) {
        uiModule.showToast(input.value ? 'Custom blocklist URL saved.' : 'Custom blocklist disabled.');
      }
    } catch (error) {
      setMsg(error.message || 'Could not save that blocklist URL.', true);
      if (uiModule && uiModule.showToast) uiModule.showToast(error.message || 'Could not save that blocklist URL.');
      if (input) input.focus();
    } finally {
      saveBtn.disabled = false;
    }
  }

  (async function init() {
    var admin = await requireAdmin();
    card.style.display = admin ? '' : 'none';
    if (!admin) return;
    try {
      var res = await fetch('/api/auth/settings', { credentials: 'same-origin' });
      if (res.ok) {
        var settings = await res.json();
        if (settings && typeof settings.browser_blocklist_url === 'string' && input.dataset.touched !== '1') {
          input.value = settings.browser_blocklist_url;
        }
      }
    } catch (_) {}
  })();

  if (input.dataset.browserBlocklistBound !== '1') {
    input.dataset.browserBlocklistBound = '1';
    input.addEventListener('input', function() { input.dataset.touched = '1'; });
    input.addEventListener('keydown', function(event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        save(input.value.trim());
      }
    });
  }
  if (saveBtn.dataset.browserBlocklistBound !== '1') {
    saveBtn.dataset.browserBlocklistBound = '1';
    saveBtn.addEventListener('click', function() { save(input.value.trim()); });
  }
  if (resetBtn && resetBtn.dataset.browserBlocklistBound !== '1') {
    resetBtn.dataset.browserBlocklistBound = '1';
    resetBtn.addEventListener('click', function() {
      input.value = '';
      save('');
    });
  }
}

/* ═══════════════════════════════════════════
   SHORTCUTS TAB
   ═══════════════════════════════════════════ */

const SHORTCUT_DEFAULTS = {
  search:         'ctrl+k',
  toggle_sidebar: 'ctrl+alt+b',
  new_session:    'ctrl+alt+n',
  fav_session:    'ctrl+alt+f',
  delete_session: 'ctrl+alt+d',
  cancel:         'escape',
  tts:            'alt+shift+t',
  incognito:      'ctrl+alt+i',
  settings:       'ctrl+,',
  focus_input:    'ctrl+/',
  // Open-tool shortcuts. Calendar is bound by default; the rest are
  // unbound (empty) so the user can assign their own in the panel.
  open_calendar:  'ctrl+alt+c',
  open_compare:   '',
  open_cookbook:  '',
  open_research:  '',
  open_gallery:   '',
  open_library:   '',
  open_memory:    '',
  open_skills:    '',
  open_notes:     '',
  open_tasks:     '',
  open_theme:     '',
};

const SHORTCUT_ICONS = {
  search:         '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><circle cx="10" cy="10" r="7"/><path d="M21 21l-4.35-4.35"/></svg>',
  toggle_sidebar: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>',
  new_session:    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>',
  fav_session:    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>',
  delete_session: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>',
  cancel:         '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
  tts:            '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>',
  incognito:      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><line x1="8" y1="16" x2="16" y2="8"/><line x1="8" y1="8" x2="16" y2="16"/></svg>',
  settings:       '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>',
  focus_input:    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
  open_calendar:  '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>',
  open_compare:   '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="7" height="16" rx="1.5"/><rect x="14" y="4" width="7" height="16" rx="1.5"/><path d="M10 8h4"/><path d="M10 16h4"/></svg>',
  open_cookbook:  '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>',
  open_research:  '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>',
  open_gallery:   '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>',
  open_library:   '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>',
  open_memory:    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2a7 7 0 0 1 7 7c0 2.4-1.2 4.5-3 5.7V17a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2v-2.3C6.2 13.5 5 11.4 5 9a7 7 0 0 1 7-7z"/><line x1="10" y1="22" x2="14" y2="22"/></svg>',
  open_skills:    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>',
  open_notes:     '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 3h10l4 4v14H5z"/><path d="M15 3v5h5"/><path d="M8 17.5 15.5 10l2.5 2.5L10.5 20H8z"/></svg>',
  open_tasks:     '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/><path d="M9 16l2 2 4-4"/></svg>',
  open_theme:     '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 2a10 10 0 0 0 0 20 5 5 0 0 0 5-5 3 3 0 0 0-3-3h-2a3 3 0 0 1-3-3 5 5 0 0 1 5-5"/></svg>',
};

const SHORTCUT_LABELS = {
  search:         'Search conversations',
  toggle_sidebar: 'Toggle sidebar',
  new_session:    'New session',
  fav_session:    'Favorite session',
  delete_session: 'Delete session',
  cancel:         'Cancel / close',
  tts:            'Play/stop TTS',
  incognito:      'Toggle incognito',
  settings:       'Toggle Window',
  focus_input:    'Focus chat input',
  open_calendar:  'Open Calendar',
  open_compare:   'Open Compare',
  open_cookbook:  'Open Cookbook',
  open_research:  'Open Deep Research',
  open_gallery:   'Open Gallery',
  open_library:   'Open Library',
  open_memory:    'Open Memory',
  open_skills:    'Open Skills',
  open_notes:     'Open Notes',
  open_tasks:     'Open Tasks',
  open_theme:     'Open Theme',
};

const SHORTCUT_CATEGORIES = [
  { name: 'Navigation', keys: ['search', 'toggle_sidebar', 'focus_input', 'settings'] },
  { name: 'Sessions', keys: ['new_session', 'fav_session', 'delete_session'] },
  { name: 'Tools', keys: ['incognito', 'tts', 'cancel'] },
  { name: 'Open Tools', keys: ['open_calendar', 'open_compare', 'open_cookbook', 'open_research', 'open_gallery', 'open_library', 'open_memory', 'open_skills', 'open_notes', 'open_tasks', 'open_theme'] },
];


/* ═══════════════════════════════════════════
   AI DEFAULTS + SETTINGS GALLERIES
   ═══════════════════════════════════════════ */
const _intgTile = (content, bg) => `<svg viewBox="0 0 40 40" width="40" height="40" aria-hidden="true" focusable="false"><rect width="40" height="40" rx="10" fill="${bg}"/>${content}</svg>`;
const _intgGlyph = (glyph, bg) => _intgTile(`<g transform="translate(8 8)" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${glyph}</g>`, bg);

const _intgThemeGlyph = (glyph) => `<svg viewBox="0 0 40 40" width="40" height="40" aria-hidden="true" focusable="false"><rect width="40" height="40" rx="10" fill="var(--accent, var(--red))" opacity="0.14"/><g transform="translate(8 8)" fill="none" stroke="var(--accent, var(--red))" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${glyph}</g></svg>`;

const _intgLetter = (letter, bg) => _intgTile(`<text x="20" y="26" text-anchor="middle" font-family="system-ui,-apple-system,sans-serif" font-size="18" font-weight="700" fill="#fff">${letter}</text>`, bg);

const AI_DEFAULT_LOGOS = {
  chat: _intgThemeGlyph('<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>'),
  utility: _intgThemeGlyph('<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>'),
  vision: _intgThemeGlyph('<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8S1 12 1 12z"/><circle cx="12" cy="12" r="3"/>'),
  research: _intgThemeGlyph('<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.35-4.35"/><path d="M11 8v6M8 11h6"/>'),
  image: _intgThemeGlyph('<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/>'),
  speech: _intgThemeGlyph('<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/>'),
  writing: _intgThemeGlyph('<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>'),
};

const AI_DEFAULT_CONFIG = [
  { key: 'chat', title: 'Chat', category: 'Core', match: /default chat model/i },
  { key: 'utility', title: 'Utility', category: 'Core', match: /utility model/i },
  { key: 'vision', title: 'Vision', category: 'Understanding', match: /^vision/i },
  { key: 'research', title: 'Research', category: 'Understanding', match: /research model/i },
  { key: 'image', title: 'Image Generation', category: 'Creation', match: /image generation/i },
  { key: 'speech', title: 'Text to Speech', category: 'Creation', match: /text to speech/i },
  { key: 'writing', title: 'Writing Style', category: 'Writing', match: /writing style/i },
];

const SETTINGS_GALLERY_GLYPHS = {
  search: '<circle cx="11" cy="11" r="7"/><line x1="20" y1="20" x2="16" y2="16"/>',
  research: '<circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/>',
  sidebar: '<rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/>',
  chat: '<path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H8l-5 3 1.9-5.7A8.5 8.5 0 1 1 21 11.5z"/>',
  chatbar: '<line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="15" y2="18"/>',
  bell: '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.7 21a2 2 0 0 1-3.4 0"/>',
  sparkle: '<path d="M12 2l2.2 7.8L22 12l-7.8 2.2L12 22l-2.2-7.8L2 12l7.8-2.2L12 2z"/>',
  link: '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>',
  keyboard: '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M8 13h.01M12 13h.01M16 13h.01M7 16h10"/>',
  user: '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
  lock: '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
  shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/>',
  tools: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.8-3.8a6 6 0 0 1-7.9 7.9l-6.9 6.9a2.1 2.1 0 0 1-3-3l6.9-6.9a6 6 0 0 1 7.9-7.9l-3.8 3.8z"/>',
  grid: '<rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/>',
  users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.9"/><path d="M16 3.1a4 4 0 0 1 0 7.8"/>',
  userplus: '<path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="8.5" cy="7" r="4"/><line x1="20" y1="8" x2="20" y2="14"/><line x1="23" y1="11" x2="17" y2="11"/>',
  terminal: '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
  backup: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>',
  danger: '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
};

const SETTINGS_GALLERY_CONFIG = {
  search: {
    title: 'Search', subtitle: 'Web search and deep research.',
    entries: [
      { key: 'web-search', heading: 'Web Search', title: 'Web Search', category: 'Search', summary: 'Provider, result count, images, and fallbacks.', glyph: 'search' },
      { key: 'deep-research', heading: 'Deep Research', title: 'Deep Research', category: 'Research', summary: 'Runtime limits for long research runs.', glyph: 'research' },
    ],
  },
  appearance: {
    title: 'Appearance', subtitle: 'Choose a part of the interface to customise.',
    entries: [
      { key: 'sidebar', heading: 'Sidebar', title: 'Sidebar', category: 'Appearance', summary: 'Sidebar visibility and layout options.', glyph: 'sidebar' },
      { key: 'chat-area', heading: 'Chat Area', title: 'Chat Area', category: 'Appearance', summary: 'Messages, metadata, and chat layout.', glyph: 'chat' },
      { key: 'chat-bar', heading: 'Chat Bar', title: 'Chat Bar', category: 'Appearance', summary: 'Composer and input controls.', glyph: 'chatbar' },
    ],
  },
  reminders: {
    title: 'Reminders', subtitle: 'Delivery, AI writing, and links.',
    entries: [
      { key: 'delivery', heading: "How you're reminded", title: 'Delivery', category: 'Notifications', summary: 'Channels and test delivery.', glyph: 'bell' },
      { key: 'synthesis', heading: 'AI Synthesis', title: 'AI Synthesis', category: 'Automation', summary: 'Use the utility model for reminder wording.', glyph: 'sparkle' },
      { key: 'app-url', heading: 'Public App URL', title: 'Public App URL', category: 'Links', summary: 'Base URL used in reminder links.', glyph: 'link' },
    ],
  },
  shortcuts: {
    title: 'Shortcuts', subtitle: 'Keyboard navigation and controls.',
    entries: [
      { key: 'keyboard', heading: 'Keyboard Shortcuts', title: 'Keyboard Shortcuts', category: 'Navigation', summary: 'Browse and reset keyboard shortcuts.', glyph: 'keyboard' },
    ],
  },
  account: {
    title: 'Account', subtitle: 'Profile, password, and sign-in security.',
    entries: [
      { key: 'profile', heading: 'Account', title: 'Account', category: 'Account', summary: 'Profile, role, and sign out.', glyph: 'user' },
      { key: 'password', heading: 'Change Password', title: 'Change Password', category: 'Security', summary: 'Update your sign-in password.', glyph: 'lock' },
      { key: 'two-factor', heading: 'Two-Factor Authentication', title: 'Two-Factor Authentication', category: 'Security', summary: 'Add a second step to sign-in.', glyph: 'shield' },
    ],
  },
  tools: {
    title: 'Tools', subtitle: 'Agent limits and built-in tool access.',
    entries: [
      { key: 'agent', heading: 'Agent', title: 'Agent', category: 'Agent', summary: 'Tool call limits and step budget.', glyph: 'tools' },
      { key: 'builtin', heading: 'Built-in Tools', title: 'Built-in Tools', category: 'Tools', summary: 'Enable or disable built-in tools.', glyph: 'grid' },
    ],
  },
  users: {
    title: 'Users', subtitle: 'Registration, defaults, and accounts.',
    entries: [
      { key: 'registration', heading: 'Registration', title: 'Registration', category: 'Admin', summary: 'Control who can create accounts.', glyph: 'userplus' },
      { key: 'model-defaults', heading: 'Model Defaults', title: 'Model Defaults', category: 'Admin', summary: 'Default models for new users.', glyph: 'grid' },
      { key: 'user-list', heading: 'Users', title: 'Users', category: 'Users', summary: 'Manage existing accounts.', glyph: 'users' },
      { key: 'add-user', heading: 'Add User', title: 'Add User', category: 'Users', summary: 'Create a new account.', glyph: 'userplus' },
    ],
  },
  system: {
    title: 'System', subtitle: 'Logs, backups, and destructive actions.',
    entries: [
      { key: 'logs', heading: 'Logs', title: 'System Logs', category: 'System', summary: 'Terminal output and task notifications.', glyph: 'terminal' },
      { key: 'backup', heading: 'Data Backup', title: 'Data Backup', category: 'Backup', summary: 'Export or import app data.', glyph: 'backup' },
      { key: 'danger', heading: 'Danger Zone', title: 'Danger Zone', category: 'Danger', summary: 'Wipe or reset application data.', glyph: 'danger' },
    ],
  },
};

function settingsCardHeading(card) {
  const h = card.querySelector('h2');
  return h ? h.textContent.replace(/\s+/g, ' ').trim() : '';
}

function buildSettingsGalleryGroups(config, cards) {
  const used = new Set();
  const groups = [];
  config.entries.forEach(entry => {
    const matches = cards.filter(card => !used.has(card) && settingsCardHeading(card).startsWith(entry.heading));
    matches.forEach(card => used.add(card));
    if (matches.length) groups.push({ ...entry, cards: matches });
  });
  const leftovers = cards.filter(card => !used.has(card));
  if (leftovers.length && groups.length) groups[0].cards.push(...leftovers);
  return groups;
}

function renderSettingsGalleryTiles(panel) {
  const state = panel._settingsGallery;
  if (!state) return;
  const grid = state.home.querySelector('.settings-gallery-grid');
  const empty = state.home.querySelector('.settings-gallery-empty');
  if (!grid) return;
  const q = (panel.dataset.settingsGalleryQuery || '').trim().toLowerCase();
  const visible = state.groups.filter(group => {
    if (!q) return true;
    return `${group.title} ${group.category} ${group.summary}`.toLowerCase().includes(q);
  });
  grid.innerHTML = visible.map(group => `<article class="intg-card intg-tile settings-gallery-tile" role="button" tabindex="0" data-settings-gallery-key="${esc(group.key)}" aria-label="Open ${esc(group.title)}">
    <div class="intg-tile-top"><span class="intg-logo">${_intgThemeGlyph(SETTINGS_GALLERY_GLYPHS[group.glyph] || SETTINGS_GALLERY_GLYPHS.grid)}</span><div class="intg-tile-title"><div class="intg-name">${esc(group.title)}</div><div class="intg-cat">${esc(group.category)}</div></div></div>
    <div class="intg-summary">${esc(group.summary)}</div>
    <div class="intg-tile-foot"><span class="intg-status intg-status-muted"><span class="intg-status-dot"></span>Open</span><span class="intg-manage">Configure <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span></div>
  </article>`).join('');
  if (empty) empty.hidden = visible.length > 0;
}

function applySettingsGalleryView(panel) {
  const state = panel._settingsGallery;
  if (!state) return;
  const selected = panel.dataset.settingsGallerySelected || '';
  const active = state.groups.find(group => group.key === selected);
  if (selected && !active) delete panel.dataset.settingsGallerySelected;
  state.home.hidden = !!active;
  state.groups.forEach(group => {
    group.cards.forEach(card => { card.hidden = group.key !== (active ? active.key : ''); });
  });
}

function initSettingsGalleries() {
  const root = el('settings-modal');
  if (!root) return;
  Object.entries(SETTINGS_GALLERY_CONFIG).forEach(([panelKey, config]) => {
    const panel = root.querySelector(`[data-settings-panel="${panelKey}"]`);
    if (!panel || panel.dataset.settingsGalleryReady === '1') return;
    const cards = Array.from(panel.children).filter(card =>
      card.classList.contains('admin-card') &&
      !card.classList.contains('settings-gallery-home') &&
      !card.hidden &&
      !card.classList.contains('hidden')
    );
    if (!cards.length) return;
    const groups = buildSettingsGalleryGroups(config, cards);
    if (!groups.length) return;
    const home = document.createElement('div');
    home.className = 'admin-card settings-gallery-home';
    home.innerHTML = `<h2>${esc(config.title)}</h2><div class="admin-toggle-sub" style="margin-bottom:8px">${esc(config.subtitle)}</div><div class="intg-gallery-toolbar"><input class="intg-search" type="search" placeholder="Search ${esc(config.title.toLowerCase())}..." aria-label="Search ${esc(config.title)}"></div><div class="intg-grid settings-gallery-grid"></div><div class="intg-section-empty settings-gallery-empty" hidden>No matching settings.</div>`;
    cards[0].before(home);
    groups.forEach(group => {
      group.cards.forEach(card => {
        card.classList.add('settings-gallery-role');
        card.hidden = true;
      });
      const back = document.createElement('button');
      back.type = 'button';
      back.className = 'gallery-back-btn settings-gallery-back';
      back.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 18 9 12 15 6"/></svg> All settings';
      group.cards[0].prepend(back);
    });
    panel.dataset.settingsGalleryReady = '1';
    panel._settingsGallery = { config, groups, home };
    const search = home.querySelector('.intg-search');
    search.addEventListener('input', () => {
      panel.dataset.settingsGalleryQuery = search.value;
      renderSettingsGalleryTiles(panel);
    });
    panel.addEventListener('click', ev => {
      const back = ev.target.closest('.settings-gallery-back');
      if (back) {
        ev.preventDefault();
        delete panel.dataset.settingsGallerySelected;
        applySettingsGalleryView(panel);
        home.scrollIntoView({ block: 'nearest' });
        return;
      }
      const tile = ev.target.closest('[data-settings-gallery-key]');
      if (!tile) return;
      ev.preventDefault();
      panel.dataset.settingsGallerySelected = tile.dataset.settingsGalleryKey;
      applySettingsGalleryView(panel);
      const group = groups.find(item => item.key === panel.dataset.settingsGallerySelected);
      if (group) setTimeout(() => group.cards[0].scrollIntoView({ block: 'nearest' }), 120);
    });
    panel.addEventListener('keydown', ev => {
      if (ev.key !== 'Enter' && ev.key !== ' ') return;
      const tile = ev.target.closest('[data-settings-gallery-key]');
      if (!tile) return;
      ev.preventDefault();
      tile.click();
    });
    new MutationObserver(() => {
      if (panel.classList.contains('hidden')) delete panel.dataset.settingsGallerySelected;
      else applySettingsGalleryView(panel);
    }).observe(panel, { attributes: true, attributeFilter: ['class'] });
    renderSettingsGalleryTiles(panel);
    applySettingsGalleryView(panel);
  });
}

/* ═══════════════════════════════════════════
   PUBLIC API
   ═══════════════════════════════════════════ */
export function open(tab, options) { _shell.open(tab, options); }
export function close() { _shell.close(); }
export function refreshAiModelEndpoints() { return _catalog.refresh(); }
// The integrations entry points keep their no-argument contract; the unified
// panel is handed open() so it never imports this module back.
function initUnifiedIntegrations() {
  return _initUnifiedIntegrations({ openSettings: open, restricted: _access.restricted, accessKnown: _access.known });
}
function syncAdminVisibility() { _shell.syncAdminVisibility(); }

handleSettingsOauthReturn({ openSettings: open });

const settingsModule = { open, close, initIntegrations, initUnifiedIntegrations, syncAdminVisibility, refreshAiModelEndpoints };

export default settingsModule;
