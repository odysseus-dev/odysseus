// Inline compare: ask a second model the same turn, as a real chat bubble.
import sessionModule from './sessions.js';
import uiModule from './ui.js?v=20261231release104';
import markdownModule from './markdown.js?v=20261231release104a';
import chatRenderer from './chatRenderer.js?v=20270102chatfollowups1';
import spinnerModule from './spinner.js';
import { providerLogo } from './providers.js';
import { SESSION_ENDED_EVENT } from './authStatus.js';

const STYLE_ID = 'inline-compare-styles';
export const STORE_KEY = 'odysseus-inline-compares-v1';
export const SIGNAL_KEY = 'odysseus-inline-compare-signal';
export const SESSION_DELETED_EVENT = 'odysseus:session-deleted';
export const MESSAGES_DELETED_EVENT = 'odysseus:messages-deleted';
export const STALE_TEMP_SESSION_MAX_AGE_MS = 10 * 60 * 1000;
const AUTH_USER_KEY = 'odysseus-auth-user';
let _openPicker = null;
let _openPickerAnchor = null;
let _pickerResolve = null;
let _active = null;
let _sessionEnded = false;

function _currentAuthUser() {
  try { return localStorage.getItem(AUTH_USER_KEY) || ''; } catch (_) { return ''; }
}
export function _storeAll() {
  try {
    const parsed = JSON.parse(localStorage.getItem(STORE_KEY) || '{}');
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch (_) {
    return {};
  }
}
function _writeStore(all) {
  try {
    if (!all || Object.keys(all).length === 0) {
      localStorage.removeItem(STORE_KEY);
    } else {
      localStorage.setItem(STORE_KEY, JSON.stringify(all));
    }
  } catch (err) { console.warn('[inline-compare] could not persist comparison:', err); }
}
function _storeKey(sessionId, dbId) { return `${sessionId}::${dbId}`; }
function _isStale(state) {
  if (!state || state.cancelled || Boolean(state.abort?.signal?.aborted) || _sessionEnded || _active !== state) {
    return true;
  }
  if (typeof state.owner === 'string' && _currentAuthUser() !== state.owner) {
    return true;
  }
  return false;
}
function _pickOriginalStats(meta) {
  if (!meta || typeof meta !== 'object') return null;
  const out = {};
  for (const field of ['response_time', 'output_tokens', 'tokens_per_second', 'cost_usd']) {
    const n = Number(meta[field]);
    if (Number.isFinite(n)) out[field] = n;
  }
  return Object.keys(out).length ? out : null;
}
function _deleteTempSession(sid) {
  if (!sid) return;
  try {
    fetch(`/api/session/${encodeURIComponent(sid)}`, {
      method: 'DELETE',
      credentials: 'same-origin',
      keepalive: true,
    }).catch(() => {});
  } catch (_) {}
}
function _persist(state) {
  if (_isStale(state)) return;
  const sid = state?.chatSessionId;
  const dbId = state?.reply?.dataset?.compareFor || state?.targetDbId;
  if (!sid || !dbId || !state.text) return;
  const owner = typeof state.owner === 'string' ? state.owner : _currentAuthUser();
  if (_currentAuthUser() !== owner) return;
  const all = _storeAll();
  all[_storeKey(sid, dbId)] = {
    sessionId: String(sid),
    targetDbId: String(dbId),
    owner,
    model: state.model,
    text: state.text,
    metrics: state.metrics || null,
    originalMeta: _pickOriginalStats(state.originalMeta),
    baseline: state.baseline || null,
    ttft: state.ttft ?? null,
    originalModelName: state.originalModelName || '',
    createdAt: Date.now(),
  };
  _writeStore(all);
}
function _forgetKey(sessionId, dbId) {
  if (!sessionId || !dbId) return;
  try {
    const all = _storeAll();
    const key = _storeKey(sessionId, dbId);
    if (key in all) {
      delete all[key];
      _writeStore(all);
    }
  } catch (_) {}
}
function _forget(state) {
  _forgetKey(state?.chatSessionId, state?.reply?.dataset?.compareFor || state?.targetDbId);
}

function _cancelActive() {
  const cur = _active;
  if (!cur) return;
  _active = null;
  cur.cancelled = true;
  if (cur.abort) { try { cur.abort.abort(); } catch (_) {} }
  if (cur.tempSessionId) {
    const sid = cur.tempSessionId;
    cur.tempSessionId = '';
    _deleteTempSession(sid);
  }
  _stopSpinner(cur);
  if (cur.reply?.isConnected) cur.reply.remove();
}

export function clearInlineComparesForSession(sessionId) {
  if (!sessionId) return 0;
  const sid = String(sessionId);
  if (_active && String(_active.chatSessionId) === sid) {
    _cancelActive();
  }
  let removed = 0;
  try {
    const all = _storeAll();
    let changed = false;
    for (const [key, entry] of Object.entries(all)) {
      if ((entry && String(entry.sessionId) === sid) || key.startsWith(`${sid}::`)) {
        delete all[key];
        removed++;
        changed = true;
      }
    }
    if (changed) _writeStore(all);
  } catch (_) {}
  return removed;
}

export function clearInlineCompare(sessionId, dbId) {
  if (!sessionId || !dbId) return;
  const sid = String(sessionId);
  const mid = String(dbId);
  if (_active && String(_active.chatSessionId) === sid && String(_active.targetDbId) === mid) {
    _cancelActive();
  }
  _forgetKey(sid, mid);
}

function _handleSessionEnded() {
  _sessionEnded = true;
  _closePicker();
  _cancelActive();
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener(SESSION_ENDED_EVENT, _handleSessionEnded);
  window.addEventListener('storage', (event) => {
    if (!event) return;
    if (event.key === SESSION_ENDED_EVENT && event.newValue !== null) {
      _handleSessionEnded();
      return;
    }
    if (event.key === AUTH_USER_KEY || event.key === null) {
      if (_active && _currentAuthUser() !== _active.owner) {
        _closePicker();
        _cancelActive();
      }
      return;
    }
    if (event.key === SIGNAL_KEY && event.newValue) {
      try {
        const msg = JSON.parse(event.newValue);
        if (msg?.type === 'session-deleted' && msg.sessionId) {
          clearInlineComparesForSession(msg.sessionId);
        } else if (msg?.type === 'messages-deleted' && msg.sessionId && Array.isArray(msg.msgIds)) {
          msg.msgIds.forEach((id) => clearInlineCompare(msg.sessionId, id));
        }
      } catch (_) {}
    }
  });
  window.addEventListener(SESSION_DELETED_EVENT, (event) => {
    const sid = event?.detail?.sessionId;
    if (sid) clearInlineComparesForSession(sid);
  });
  window.addEventListener(MESSAGES_DELETED_EVENT, (event) => {
    const sid = event?.detail?.sessionId;
    const ids = event?.detail?.msgIds;
    if (sid && Array.isArray(ids)) {
      ids.forEach((id) => clearInlineCompare(sid, id));
    }
  });
  window.addEventListener('pagehide', () => {
    if (_active) _cancelActive();
  });
}

const ICON = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="7" height="16" rx="1.5"/><rect x="14" y="4" width="7" height="16" rx="1.5"/><path d="M10 8h4"/><path d="M10 16h4"/></svg>';
const COPY_ICON = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';

function _ensureStyles() {
  if (document.getElementById(STYLE_ID)) return;
  const style = document.createElement('style');
  style.id = STYLE_ID;
  style.textContent = `
.inline-compare-reply{position:relative}
.inline-compare-reply .msg-footer{gap:0;flex-wrap:wrap;row-gap:4px}
.inline-compare-reply .metrics-divider{padding:0 5px}
.msg.msg-ai:has(+ .msg-ai.msg-continuation.inline-compare-reply)::after{content:'';position:absolute;left:20px;top:100%;width:2px;height:14px;background:color-mix(in srgb,var(--red) 55%,transparent);border-radius:1px;pointer-events:none;z-index:1}
@keyframes ic-blink{50%{opacity:0}}
.inline-compare-reply .ic-error{color:var(--color-error,#e5484d);font-size:12.5px}
.inline-compare-stats{display:inline-flex;flex-wrap:wrap;align-items:center;gap:2px 5px;font-size:11px;color:var(--color-muted-alt,#6b7280);white-space:normal;max-width:100%}
.inline-compare-stats .ic-sep{opacity:.45}
.inline-compare-stats .ic-verdict{font-weight:600}
.inline-compare-stats .ic-faster{color:var(--green,#98c379)}
.inline-compare-stats .ic-slower{color:var(--color-muted-alt,#6b7280)}
.inline-compare-stats .ic-winner{color:var(--green,#98c379);font-weight:600}
.inline-compare-stats .ic-stat{font-variant-numeric:tabular-nums}
.inline-compare-action{display:inline-flex;align-items:center;justify-content:center;min-width:20px;height:20px;padding:0 4px;border:none;background:none;color:inherit;cursor:pointer;opacity:.55;border-radius:4px;font-size:12px;line-height:1}
.inline-compare-action:hover{opacity:1;background:color-mix(in srgb,var(--fg) 8%,transparent)}
/* Reuse the standard model-picker skin, but anchor it to the message. */
.model-picker-menu.inline-compare-pick{position:fixed;bottom:auto;right:auto;z-index:10050;width:300px;max-width:min(340px,calc(100vw - 16px));max-height:360px;overflow:hidden;animation:none;transform-origin:top left;box-shadow:0 12px 40px rgba(0,0,0,.35)}
.inline-compare-pick .model-picker-list{max-height:318px;overflow-y:auto}
`;
  document.head.appendChild(style);
}

export function _chatModels(items) {
  const out = [];
  const skip = /(^tts-|whisper|embedding|moderation|dall-e|gpt-image|chatgpt-image|imagine|sora|flux|sdxl|stable-diffusion|video)/i;
  for (const item of items || []) {
    const lists = [
      [item.models || [], item.models_display || item.models || []],
      [item.models_extra || [], item.models_extra_display || item.models_extra || []],
    ];
    for (const [ids, names] of lists) {
      ids.forEach((mid, i) => {
        if (!mid || skip.test(mid)) return;
        if (out.some(m => m.id === mid && m.endpointId === (item.endpoint_id || null))) return;
        out.push({
          id: mid,
          name: String(names[i] || mid).split('/').pop(),
          url: item.url || '',
          endpointId: item.endpoint_id || null,
          endpointName: item.endpoint_name || '',
        });
      });
    }
  }
  return out;
}

async function _fetchModels(signal) {
  const res = await fetch('/api/models?background=false', { credentials: 'same-origin', signal });
  if (!res.ok) throw new Error('Could not load models');
  const data = await res.json();
  return _chatModels(data.items);
}

function _modelKey(v) { return String(v || '').split('/').pop().toLowerCase(); }

export function _matchOriginalModel(models, meta) {
  if (!Array.isArray(models) || !models.length || !meta || typeof meta !== 'object') return null;

  const actualWanted = [meta.model, meta.actual_model, meta.answered_by]
    .filter(Boolean).map(String);
  const requestedWanted = [meta.requested_model, meta.selected_model]
    .filter(Boolean).map(String);
  const wanted = actualWanted.length ? actualWanted : requestedWanted;
  if (!wanted.length) return null;

  const actualEndpointId = meta.endpoint_id ? String(meta.endpoint_id) : '';
  const requestedEndpointId = meta.requested_endpoint_id ? String(meta.requested_endpoint_id) : '';

  // Prefer the recorded actual endpoint. Use requested_endpoint_id only when
  // no actual endpoint was recorded and the answering model did not switch
  // away from the requested model.
  let targetEndpointId = actualEndpointId;
  if (!targetEndpointId && requestedEndpointId) {
    const modelSwitched = actualWanted.length > 0
      && requestedWanted.length > 0
      && _modelKey(actualWanted[0]) !== _modelKey(requestedWanted[0]);
    if (!modelSwitched) {
      targetEndpointId = requestedEndpointId;
    }
  }

  const pool = targetEndpointId
    ? models.filter(m => String(m.endpointId || '') === targetEndpointId)
    : models;
  if (!pool.length) return null;

  for (const w of wanted) {
    const exact = pool.filter(m => m.id === w || m.name === w);
    if (exact.length === 1) return exact[0];
    if (exact.length > 1) return null;
  }
  const keys = wanted.map(_modelKey);
  for (const k of keys) {
    const loose = pool.filter(m => _modelKey(m.id) === k || _modelKey(m.name) === k);
    if (loose.length === 1) return loose[0];
    if (loose.length > 1) return null;
  }
  return null;
}

function _closePicker(value = null) {
  if (_pickerResolve) { const r = _pickerResolve; _pickerResolve = null; r(value); }
  if (!_openPicker) return;
  _openPicker.remove();
  _openPicker = null;
  _openPickerAnchor = null;
  document.removeEventListener('mousedown', _onDocDown, true);
  document.removeEventListener('keydown', _onKey, true);
}
function _onDocDown(e) {
  if (!_openPicker || _openPicker.contains(e.target)) return;
  if (_openPickerAnchor && _openPickerAnchor.contains(e.target)) return;
  _closePicker();
}
function _onKey(e) { if (e.key === 'Escape') _closePicker(); }

const _GROUP_NAMES = { xai: 'xAI', openai: 'OpenAI', anthropic: 'Anthropic', google: 'Google', deepseek: 'DeepSeek', moonshot: 'Moonshot', meta: 'Meta', mistral: 'Mistral', qwen: 'Qwen', groq: 'Groq', openrouter: 'OpenRouter', together: 'Together', local: 'Local' };
const _collapsedProviders = new Set();

export function _providerKey(m) {
  const i = m.id.indexOf('/');
  const prefix = i > 0 ? m.id.slice(0, i) : '';
  const low = m.id.toLowerCase();
  if (prefix) return prefix;
  if (/^(grok|xai)/.test(low)) return 'xai';
  if (/^(gpt|chatgpt|openai|o[1-4](?:-|$))/.test(low)) return 'openai';
  if (/^deepseek/.test(low)) return 'deepseek';
  if (/^(claude|anthropic)/.test(low)) return 'anthropic';
  if (/^(gemini|google|gemma)/.test(low)) return 'google';
  if (/^qwen/.test(low)) return 'qwen';
  if (/^(llama|meta)/.test(low)) return 'meta';
  if (/^mistral/.test(low)) return 'mistral';
  if (/^(kimi|moonshot)/.test(low)) return 'moonshot';
  if (/^(glm|zhipu)/.test(low)) return 'zhipu';
  return 'other';
}
function _groupName(k) { return _GROUP_NAMES[k] || (k.charAt(0).toUpperCase() + k.slice(1)); }
function _loadFavs() { try { return JSON.parse(localStorage.getItem('odysseus-model-favorites') || '[]'); } catch (_) { return []; } }
function _saveFavs(v) { try { localStorage.setItem('odysseus-model-favorites', JSON.stringify(v)); } catch (_) {} }

function _pickModel(anchor) {
  _ensureStyles();
  _closePicker();
  return new Promise((resolve) => {
    _pickerResolve = resolve;
    const box = document.createElement('div');
    box.className = 'model-picker-menu inline-compare-pick';
    box.innerHTML = `
      <div class="model-picker-search-row">
        <div class="model-picker-search-wrap">
          <input type="text" placeholder="Search models..." autocomplete="off" aria-label="Search models">
          <button type="button" class="model-picker-refresh-btn" title="Refresh model list" aria-label="Refresh model list">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
          </button>
        </div>
        <button type="button" class="model-picker-action-btn primary" title="Model settings" aria-label="Model settings">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
        </button>
      </div>
      <div class="model-picker-list"><div class="model-switch-empty">Loading models…</div></div>`;
    document.body.appendChild(box);
    _openPicker = box;
    _openPickerAnchor = anchor;
    const rect = anchor.getBoundingClientRect();
    box.style.left = Math.max(8, Math.min(window.innerWidth - 308, rect.left - 120)) + 'px';
    const position = () => {
      const margin = 8, gap = 6;
      const availBelow = window.innerHeight - rect.bottom - gap - margin;
      const availAbove = rect.top - gap - margin;
      const natural = 360;
      let top, maxH;
      if (availBelow >= Math.min(natural, 220) || availBelow >= availAbove) {
        maxH = Math.max(80, Math.min(360, availBelow));
        top = rect.bottom + gap;
      } else {
        maxH = Math.max(80, Math.min(360, availAbove));
        top = rect.top - gap - maxH;
        if (top < margin) {
          top = margin;
          maxH = Math.max(80, rect.top - gap - margin);
        }
      }
      box.style.maxHeight = maxH + 'px';
      const list = box.querySelector('.model-picker-list');
      if (list) list.style.maxHeight = Math.max(60, maxH - 42) + 'px';
      box.style.top = top + 'px';
    };
    position();
    document.addEventListener('mousedown', _onDocDown, true);
    document.addEventListener('keydown', _onKey, true);

    const input = box.querySelector('input');
    const list = box.querySelector('.model-picker-list');
    const refreshBtn = box.querySelector('.model-picker-refresh-btn');
    const settingsBtn = box.querySelector('.model-picker-action-btn');
    let models = [];
    let filtered = [];
    let dupNames = new Set();

    const finish = (m) => { const r = _pickerResolve; _pickerResolve = null; _closePicker(); (r || resolve)(m); };
    const syncSearchState = () => box.querySelector('.model-picker-search-row').classList.toggle('searching', !!input.value.trim());

    const addRow = (m, inGroup) => {
      const row = document.createElement('div');
      row.className = 'model-switch-item';
      const logo = providerLogo(m.id);
      if (logo) { const s = document.createElement('span'); s.className = 'provider-logo'; s.style.opacity = '0.6'; s.innerHTML = logo; row.appendChild(s); }
      const name = document.createElement('span');
      name.className = 'mp-model-name';
      name.textContent = m.name;
      name.title = m.name;
      row.appendChild(name);
      const ep = document.createElement('span');
      ep.className = 'model-switch-ep';
      const showEp = (!inGroup || dupNames.has(String(m.name || '').toLowerCase())) && m.endpointName;
      ep.textContent = showEp ? m.endpointName : '';
      row.appendChild(ep);
      const favs = _loadFavs();
      const fav = document.createElement('button');
      fav.type = 'button';
      fav.className = 'mp-fav-dot' + (favs.includes(m.id) ? ' active' : '');
      const star = (on) => `<svg width="13" height="13" viewBox="0 0 24 24" fill="${on ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`;
      fav.innerHTML = star(favs.includes(m.id));
      fav.title = favs.includes(m.id) ? 'Remove from favorites' : 'Add to favorites';
      fav.setAttribute('aria-label', fav.title);
      fav.addEventListener('click', (e) => {
        e.stopPropagation();
        const cur = _loadFavs();
        const on = !cur.includes(m.id);
        _saveFavs(on ? [...cur, m.id] : cur.filter(x => x !== m.id));
        render();
      });
      row.appendChild(fav);
      row.addEventListener('click', () => finish(m));
      return row;
    };

    const addSection = (label) => {
      const el = document.createElement('div');
      el.className = 'mp-section-label';
      el.textContent = label;
      list.appendChild(el);
    };

    const renderGroup = (provider, items, collapsible) => {
      if (!items.length) return;
      const collapsed = collapsible && _collapsedProviders.has(provider);
      const header = document.createElement('div');
      header.className = 'mp-provider-header';
      header.innerHTML = `<svg class="mp-provider-chevron${collapsed ? ' collapsed' : ''}" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`;
      const nm = document.createElement('span');
      nm.className = 'mp-provider-name';
      nm.textContent = _groupName(provider);
      header.appendChild(nm);
      const ct = document.createElement('span');
      ct.className = 'mp-provider-count';
      ct.textContent = `${items.length} model${items.length === 1 ? '' : 's'}`;
      header.appendChild(ct);
      if (collapsible) {
        header.addEventListener('click', (e) => {
          e.stopPropagation();
          if (_collapsedProviders.has(provider)) _collapsedProviders.delete(provider);
          else _collapsedProviders.add(provider);
          render();
        });
      }
      list.appendChild(header);
      if (collapsed) return;
      const group = document.createElement('div');
      group.className = 'mp-provider-group';
      items.forEach(m => group.appendChild(addRow(m, true)));
      list.appendChild(group);
    };

    const render = () => {
      syncSearchState();
      const q = input.value.trim().toLowerCase();
      filtered = q ? models.filter(m => `${m.name} ${m.id} ${m.endpointName}`.toLowerCase().includes(q)) : models;
      const nameCounts = new Map();
      for (const m of models) {
        const k = String(m.name || '').toLowerCase();
        nameCounts.set(k, (nameCounts.get(k) || 0) + 1);
      }
      dupNames = new Set([...nameCounts.entries()].filter(([, c]) => c > 1).map(([k]) => k));
      list.innerHTML = '';
      if (!filtered.length) {
        const empty = document.createElement('div');
        empty.className = 'model-switch-empty';
        empty.textContent = models.length ? 'No matching models' : 'No models available';
        list.appendChild(empty);
        return;
      }
      if (!q) {
        const favs = _loadFavs();
        const favModels = models.filter(m => favs.includes(m.id));
        if (favModels.length) {
          addSection('Favorites');
          favModels.forEach(m => list.appendChild(addRow(m, false)));
        }
      }
      const groups = new Map();
      filtered.forEach(m => { const k = _providerKey(m); if (!groups.has(k)) groups.set(k, []); groups.get(k).push(m); });
      groups.forEach((items, provider) => renderGroup(provider, items, !q));
    };

    const load = async () => {
      refreshBtn.disabled = true;
      refreshBtn.classList.add('spinning');
      try {
        models = await _fetchModels();
        render();
        position();
      } catch (err) {
        list.innerHTML = '';
        const empty = document.createElement('div');
        empty.className = 'model-switch-empty';
        empty.textContent = err.message || 'Failed to load models';
        list.appendChild(empty);
      } finally {
        refreshBtn.disabled = false;
        refreshBtn.classList.remove('spinning');
      }
    };

    input.addEventListener('input', render);
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && filtered[0]) finish(filtered[0]);
    });
    refreshBtn.addEventListener('click', (e) => { e.stopPropagation(); load(); });
    settingsBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      _closePicker();
      document.getElementById('model-picker-add-models-btn')?.click();
    });
    box.addEventListener('mousedown', (e) => e.stopPropagation());
    setTimeout(() => input.focus(), 0);
    load();
  });
}

async function _responseError(res, fallback) {
  let detail = `${fallback} (HTTP ${res.status})`;
  try {
    const j = await res.json();
    if (j && typeof j.detail === 'string' && j.detail.trim()) {
      detail = j.detail.trim();
    }
  } catch (_) {}
  const err = new Error(detail);
  err.status = res.status;
  return err;
}

async function _history(sessionId, signal) {
  const res = await fetch(`/api/history/${encodeURIComponent(sessionId)}`, { credentials: 'same-origin', signal });
  if (!res.ok) throw await _responseError(res, 'Could not load conversation');
  const data = await res.json();
  return data.history || [];
}

async function _createTempSession(model, signal) {
  const fd = new FormData();
  fd.append('name', '[CMP] Inline compare');
  fd.append('endpoint_url', model.url || '');
  fd.append('model', model.id);
  if (model.endpointId) fd.append('endpoint_id', model.endpointId);
  fd.append('skip_validation', 'true');
  const res = await fetch('/api/session', { method: 'POST', body: fd, credentials: 'same-origin', signal });
  if (!res.ok) throw await _responseError(res, 'Could not start compare');
  const data = await res.json();
  if (!data.id) throw new Error('Could not start compare');
  return data.id;
}

async function _seed(sessionId, messages, signal) {
  if (!messages.length) return;
  const res = await fetch(`/api/session/${encodeURIComponent(sessionId)}/inject_messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'same-origin',
    signal,
    body: JSON.stringify({ messages }),
  });
  if (!res.ok) throw await _responseError(res, 'Could not copy the conversation context');
}

function _attachReplyBubble(state, msgElement) {
  _ensureStyles();
  const dbId = String(msgElement.dataset.dbId || state.targetDbId || '');
  const existing = msgElement.nextElementSibling;
  if (existing?.classList?.contains('inline-compare-reply') && existing.dataset.compareFor === dbId) {
    _forgetKey(state.chatSessionId, dbId);
    existing.remove();
  }
  const reply = document.createElement('div');
  reply.className = 'msg msg-ai msg-continuation inline-compare-reply streaming';
  reply.dataset.compareFor = dbId;

  const role = document.createElement('div');
  role.className = 'role';
  role.title = `Comparison reply from ${state.model.name}`;
  role.textContent = state.model.name;
  try { chatRenderer.applyModelColor(role, state.model.name); } catch (_) {}
  role.appendChild(chatRenderer.roleTimestamp());
  reply.appendChild(role);

  const body = document.createElement('div');
  body.className = 'body';
  const spinner = spinnerModule.create('Thinking', 'right', 'wave');
  body.appendChild(spinner.createElement());
  spinner.start();
  reply.appendChild(body);

  msgElement.insertAdjacentElement('afterend', reply);
  state.reply = reply;
  state.role = role;
  state.body = body;
  state.spinner = spinner;
}

function _stopSpinner(state) {
  if (state?.spinner) { try { state.spinner.destroy(); } catch (_) {} state.spinner = null; }
}

export function _copyableText(rawText) {
  const raw = String(rawText || '');
  const stripped = typeof chatRenderer.stripToolBlocks === 'function'
    ? chatRenderer.stripToolBlocks(raw)
    : raw;
  if (typeof markdownModule.extractThinkingBlocks === 'function') {
    const { content } = markdownModule.extractThinkingBlocks(stripped);
    return content || stripped || raw;
  }
  return stripped || raw;
}

export function _cleanStreamingText(rawText) {
  let s = String(rawText || '');
  if (typeof chatRenderer.stripToolBlocks === 'function') {
    s = chatRenderer.stripToolBlocks(s);
  }
  // Hide incomplete / unclosed tool blocks while streaming so raw tool markup
  // never flashes inside the bubble before the closing tag arrives.
  s = s
    .replace(/<(?:[\w]+:)?(?:tool_call|function_call)\b[\s\S]*$/i, '')
    .replace(/<invoke\b[\s\S]*$/i, '')
    .replace(/\[TOOL_CALL\][\s\S]*$/i, '')
    .replace(/<\s*[｜|]+\s*DSML\s*[｜|]+\s*tool_calls[\s\S]*$/i, '');
  const jsonStarts = ['[{"function"', '[\n{"function"', '{"function"'];
  let idx = -1;
  for (const marker of jsonStarts) idx = Math.max(idx, s.lastIndexOf(marker));
  if (idx >= 0) {
    const tail = s.slice(idx);
    if (!/"type"\s*:\s*"function"/.test(tail) || !/\}\s*\]?\s*(?:<\/?\|(?:assistant|assistan|user|system|tool)\|>?)?\s*$/i.test(tail)) {
      s = s.slice(0, idx);
    }
  }
  return s.replace(/\n{3,}/g, '\n\n').trim();
}

export function _renderModelBody(body, rawText) {
  const stripped = typeof chatRenderer.stripToolBlocks === 'function'
    ? chatRenderer.stripToolBlocks(rawText || '')
    : String(rawText || '');
  const cleaned = markdownModule.squashOutsideCode(stripped);
  if (typeof markdownModule.replaceWithProcessedMarkdown === 'function') {
    markdownModule.replaceWithProcessedMarkdown(body, cleaned);
  } else {
    body.textContent = cleaned;
  }
  if (typeof window !== 'undefined' && window.hljs) {
    try {
      body.querySelectorAll('pre code:not(.hljs)').forEach((block) => {
        window.hljs.highlightElement(block);
      });
    } catch (_) {}
  }
}

function _showError(state, message) {
  if (!state?.reply || state.cancelled || _sessionEnded) return;
  state.text = '';
  _stopSpinner(state);
  const errEl = document.createElement('div');
  errEl.className = 'ic-error';
  errEl.textContent = message || 'Compare failed';
  state.body.replaceChildren(errEl);
  _appendErrorActions(state);
}

function _fmtSeconds(v) {
  const n = Number(v);
  return Number.isFinite(n) ? `${n.toFixed(2)}s` : '';
}
function _fmtTokens(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? `${Math.round(n)} tok` : '';
}
function _fmtTps(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? `${n.toFixed(n < 10 ? 1 : 0)} tok/s` : '';
}
function _fmtCost(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? `$${n < 0.01 ? n.toFixed(4) : n.toFixed(3)}` : '';
}

function _actionButtons(state) {
  const actions = document.createElement('span');
  actions.className = 'msg-actions';

  const copyBtn = document.createElement('button');
  copyBtn.type = 'button';
  copyBtn.className = 'footer-copy-btn';
  copyBtn.title = 'Copy comparison';
  copyBtn.setAttribute('aria-label', 'Copy comparison');
  copyBtn.innerHTML = COPY_ICON;
  copyBtn.addEventListener('click', () => {
    if (!state.text) return;
    uiModule.copyToClipboard(_copyableText(state.text));
    copyBtn.innerHTML = '✓';
    setTimeout(() => { copyBtn.innerHTML = COPY_ICON; }, 1400);
  });
  actions.appendChild(copyBtn);

  const againBtn = document.createElement('button');
  againBtn.type = 'button';
  againBtn.className = 'inline-compare-action';
  againBtn.title = 'Compare with another model';
  againBtn.setAttribute('aria-label', 'Compare with another model');
  againBtn.innerHTML = ICON;
  againBtn.addEventListener('click', () => {
    const target = state.reply.previousElementSibling;
    if (target) compareMessage(target);
  });
  actions.appendChild(againBtn);

  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'inline-compare-action';
  closeBtn.title = 'Remove comparison';
  closeBtn.setAttribute('aria-label', 'Remove comparison');
  closeBtn.textContent = '×';
  closeBtn.addEventListener('click', () => {
    if (_active === state) {
      _cancelActive();
      _forget(state);
      return;
    }
    _forget(state);
    state.reply.remove();
  });
  actions.appendChild(closeBtn);
  return actions;
}

function _appendErrorActions(state) {
  const footer = document.createElement('div');
  footer.className = 'msg-footer';
  footer.appendChild(_actionButtons(state));
  state.reply.appendChild(footer);
  state.reply.classList.remove('streaming');
}

function _appendStats(state) {
  const { reply, metrics, originalMeta: orig, baseline, startedAt, ttft } = state;
  const footer = document.createElement('div');
  footer.className = 'msg-footer';
  const stats = document.createElement('span');
  stats.className = 'inline-compare-stats';

  const newTime = Number(metrics?.response_time ?? (startedAt ? (performance.now() - startedAt) / 1000 : NaN));
  const oldTime = Number(baseline?.metrics?.response_time ?? baseline?.wall ?? orig?.response_time);
  const newTok = Number(metrics?.output_tokens ?? 0);
  const oldTok = Number(baseline?.metrics?.output_tokens ?? orig?.output_tokens ?? 0);
  const newTps = Number(metrics?.tokens_per_second) || (newTime > 0 && newTok > 0 ? newTok / newTime : NaN);
  const oldTps = Number(baseline?.metrics?.tokens_per_second) || (oldTime > 0 && oldTok > 0 ? oldTok / oldTime : NaN);
  const newCost = Number(metrics?.cost_usd);
  const oldCost = Number(baseline?.metrics?.cost_usd ?? orig?.cost_usd);

  const parts = [];
  const timeText = [newTime, oldTime].every(Number.isFinite)
    ? `${_fmtSeconds(newTime)} vs ${_fmtSeconds(oldTime)}`
    : _fmtSeconds(newTime);
  if (timeText) parts.push(`<span class="ic-stat">${timeText}</span>`);

  if (Number.isFinite(newTime) && newTime > 0 && Number.isFinite(oldTime) && oldTime > 0) {
    const faster = newTime < oldTime;
    const ratio = faster ? oldTime / newTime : newTime / oldTime;
    const delta = Math.abs(oldTime - newTime);
    const winner = faster ? state.model.name : (state.originalModelName || 'Original model');
    const winLabel = `${uiModule.esc(winner)} ${ratio >= 1.05 ? `${ratio.toFixed(1)}×` : `${delta.toFixed(2)}s`} faster`;
    parts.push(`<span class="ic-verdict ic-faster"><span class="ic-winner" data-winner="${uiModule.esc(winner)}">${winLabel}</span></span>`);
  }

  const tokText = newTok && oldTok ? `${Math.round(newTok)} vs ${Math.round(oldTok)} tok` : _fmtTokens(newTok || oldTok);
  if (tokText) parts.push(`<span class="ic-stat">${tokText}</span>`);
  const tpsText = Number.isFinite(newTps) && Number.isFinite(oldTps) ? `${_fmtTps(newTps).replace(' tok/s', '')} vs ${_fmtTps(oldTps)}` : _fmtTps(newTps);
  if (tpsText) parts.push(`<span class="ic-stat">${tpsText}</span>`);
  const costText = newCost > 0 && oldCost > 0 ? `${_fmtCost(newCost)} vs ${_fmtCost(oldCost)}` : _fmtCost(newCost);
  if (costText) parts.push(`<span class="ic-stat">${costText}</span>`);

  stats.innerHTML = parts.join('<span class="ic-sep">·</span>');
  const winEl = stats.querySelector('.ic-winner');
  if (winEl) winEl.style.color = chatRenderer.modelColor?.(winEl.dataset.winner) || '';
  const oldLabel = baseline ? 'Original model (same-prompt re-run)' : 'Original (stored; conditions differ)';
  stats.title = [
    baseline ? 'Fair comparison: both models ran with the same prompt, context, and options.' : '',
    `Compare: ${_fmtSeconds(newTime)} · ${newTok ? `${Math.round(newTok)} tokens` : 'tokens n/a'} · ${_fmtTps(newTps) || 'speed n/a'}${ttft ? ` · first token ${ttft.toFixed(2)}s` : ''}`,
    `${oldLabel}: ${_fmtSeconds(oldTime) || 'time n/a'} · ${oldTok ? `${Math.round(oldTok)} tokens` : 'tokens n/a'} · ${_fmtTps(oldTps) || 'speed n/a'}${baseline?.ttft ? ` · first token ${baseline.ttft.toFixed(2)}s` : ''}`,
  ].filter(Boolean).join('\n');
  footer.appendChild(stats);

  const divider = document.createElement('span');
  divider.className = 'metrics-divider';
  divider.textContent = ' | ';
  divider.style.color = 'var(--color-muted-alt)';
  divider.style.pointerEvents = 'none';
  footer.appendChild(divider);

  footer.appendChild(_actionButtons(state));
  reply.appendChild(footer);
  reply.classList.remove('streaming');
}

export function _parseSSE(buffer, onEvent) {
  const lines = buffer.split('\n');
  const rest = lines.pop() || '';
  for (const line of lines) {
    if (!line.startsWith('data: ')) continue;
    const raw = line.slice(6);
    if (raw === '[DONE]') continue;
    try { onEvent(JSON.parse(raw)); } catch (_) {}
  }
  return rest;
}

async function _measure(state, model, userText, seed) {
  const signal = state.abort.signal;
  let sid = '';
  const startedAt = performance.now();
  let text = '';
  let failed = '';
  let ttft = null;
  let metrics = null;
  try {
    sid = await _createTempSession(model, signal);
    state.tempSessionId = sid;
    if (_isStale(state)) return null;
    await _seed(sid, seed, signal);
    if (_isStale(state)) return null;
    const fd = new FormData();
    fd.append('session', sid);
    fd.append('message', userText);
    fd.append('mode', 'chat');
    fd.append('compare_mode', 'true');
    fd.append('use_rag', 'false');
    fd.append('no_memory', 'true');
    const res = await fetch('/api/chat_stream', {
      method: 'POST', body: fd, credentials: 'same-origin', signal,
    });
    if (_isStale(state)) return null;
    if (!res.ok) throw await _responseError(res, 'Original model failed');
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { done, value } = await reader.read();
      if (_isStale(state)) return null;
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      buffer = _parseSSE(buffer, (d) => {
        if (d.type === 'metrics' && d.data) metrics = d.data;
        if (d.error) failed = typeof d.error === 'string' ? d.error : 'Original model failed';
        const delta = d.delta || d.content || '';
        if (delta) {
          if (ttft == null) ttft = (performance.now() - startedAt) / 1000;
          text += delta;
        }
      });
    }
    if (_isStale(state)) return null;
    if (failed) throw new Error(failed);
    if (!text.trim()) throw new Error('No response from the original model');
  } finally {
    if (sid && state.tempSessionId === sid) {
      state.tempSessionId = '';
      _deleteTempSession(sid);
    }
  }
  return { metrics, ttft, wall: (performance.now() - startedAt) / 1000 };
}

async function _run(state, userText, seed) {
  const { body } = state;
  const signal = state.abort.signal;
  let sid = '';
  try {
    if (_isStale(state)) return;
    sid = await _createTempSession(state.model, signal);
    state.tempSessionId = sid;
    if (_isStale(state)) return;
    await _seed(sid, seed, signal);
    if (_isStale(state)) return;

    const fd = new FormData();
    fd.append('session', sid);
    fd.append('message', userText);
    fd.append('mode', 'chat');
    fd.append('compare_mode', 'true');
    fd.append('use_rag', 'false');
    fd.append('no_memory', 'true');

    state.startedAt = performance.now();
    let text = '';
    let failed = '';
    const res = await fetch('/api/chat_stream', {
      method: 'POST', body: fd, credentials: 'same-origin', signal,
    });
    if (_isStale(state)) return;
    if (!res.ok) throw await _responseError(res, 'Compare failed');
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { done, value } = await reader.read();
      if (_isStale(state)) return;
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      buffer = _parseSSE(buffer, (d) => {
        if (d.type === 'metrics' && d.data) state.metrics = d.data;
        if (d.error) failed = typeof d.error === 'string' ? d.error : 'Compare failed';
        const delta = d.delta || d.content || '';
        if (delta) {
          if (state.ttft == null) state.ttft = (performance.now() - state.startedAt) / 1000;
          text += delta;
          state.text = text;
          const visible = _cleanStreamingText(text);
          if (visible) {
            if (state.spinner) { _stopSpinner(state); body.textContent = ''; }
            body.textContent = visible;
          }
        }
      });
    }
    if (_isStale(state)) return;
    if (failed) throw new Error(failed);
    if (!text.trim()) throw new Error('No response from that model');
    try {
      _renderModelBody(body, text);
    } catch (_) { body.textContent = text; }
    _appendStats(state);
    _persist(state);
  } catch (err) {
    if ((err && err.name === 'AbortError') || _isStale(state)) return;
    _showError(state, err?.message || 'Compare failed');
  } finally {
    if (sid && state.tempSessionId === sid) {
      state.tempSessionId = '';
      _deleteTempSession(sid);
    }
  }
}

function _buildStoredReply(target, entry) {
  const reply = document.createElement('div');
  reply.className = 'msg msg-ai msg-continuation inline-compare-reply';
  reply.dataset.compareFor = entry.targetDbId;

  const role = document.createElement('div');
  role.className = 'role';
  const model = entry.model || { name: 'Compare' };
  role.textContent = model.name || 'Compare';
  role.title = `Comparison reply from ${model.name || 'model'}`;
  try { chatRenderer.applyModelColor(role, model.name); } catch (_) {}
  const ts = chatRenderer.roleTimestamp();
  if (entry.createdAt) {
    try { ts.textContent = new Date(entry.createdAt).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }); } catch (_) {}
  }
  role.appendChild(ts);
  reply.appendChild(role);

  const body = document.createElement('div');
  body.className = 'body';
  try {
    _renderModelBody(body, entry.text || '');
  } catch (_) { body.textContent = entry.text || ''; }
  reply.appendChild(body);

  target.insertAdjacentElement('afterend', reply);
  const state = {
    reply, role, body, model, originalMeta: entry.originalMeta || {}, baseline: entry.baseline || null,
    spinner: null, originalModelName: entry.originalModelName || '', text: entry.text || '',
    metrics: entry.metrics || null, tempSessionId: '', chatSessionId: entry.sessionId,
    targetDbId: entry.targetDbId, owner: entry.owner || '', abort: null, cancelled: false,
    startedAt: 0, ttft: entry.ttft ?? null, restored: true,
  };
  _appendStats(state);
}

function _parseSessionTimestampMs(raw) {
  if (typeof raw === 'number' && Number.isFinite(raw)) return raw;
  const s = String(raw || '').trim();
  if (!s) return NaN;
  const normalized = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(s)
    ? s.replace(' ', 'T') + 'Z'
    : s;
  return Date.parse(normalized);
}

export async function cleanupStaleTempSessions(sessionList, { nowMs = Date.now(), maxAgeMs = STALE_TEMP_SESSION_MAX_AGE_MS } = {}) {
  if (!Array.isArray(sessionList) || _sessionEnded) return [];
  const activeTempId = String(_active?.tempSessionId || '');
  const staleIds = [];
  for (const s of sessionList) {
    if (!s || !s.id) continue;
    const sid = String(s.id);
    if (sid === activeTempId) continue;
    const name = String(s.name || '').trim();
    const folder = String(s.folder || '').trim();
    if (name !== '[CMP] Inline compare' || folder.startsWith('Compare:')) continue;
    const ts = _parseSessionTimestampMs(s.updated_at || s.last_message_at || s.created_at);
    if (!Number.isFinite(ts) || (nowMs - ts) < maxAgeMs) continue;
    staleIds.push(sid);
  }
  const deleted = [];
  await Promise.all(staleIds.map(async (sid) => {
    try {
      const res = await fetch(`/api/session/${encodeURIComponent(sid)}`, {
        method: 'DELETE',
        credentials: 'same-origin',
      });
      if (res && res.ok) deleted.push(sid);
    } catch (_) {}
  }));
  return deleted;
}

export function pruneInlineComparesForSessions(existingSessionIds) {
  if (!Array.isArray(existingSessionIds) && !(existingSessionIds instanceof Set)) return 0;
  const liveIds = new Set(Array.from(existingSessionIds, id => String(id)));
  if (_active && _active.chatSessionId && !liveIds.has(String(_active.chatSessionId))) {
    _cancelActive();
  }
  const all = _storeAll();
  const currentUser = _currentAuthUser();
  let removed = 0;
  let dirty = false;
  for (const [key, entry] of Object.entries(all)) {
    if (!entry || !entry.sessionId || !entry.targetDbId) {
      delete all[key];
      removed++;
      dirty = true;
      continue;
    }
    const entryOwner = typeof entry.owner === 'string' ? entry.owner : '';
    if ((currentUser && entryOwner !== currentUser) || (!currentUser && entryOwner)) {
      delete all[key];
      removed++;
      dirty = true;
      continue;
    }
    if (!liveIds.has(String(entry.sessionId))) {
      delete all[key];
      removed++;
      dirty = true;
    }
  }
  if (dirty) _writeStore(all);
  const currentSid = sessionModule?.getCurrentSessionId?.();
  if (currentSid && !liveIds.has(String(currentSid))) {
    const box = document.getElementById('chat-history');
    box?.querySelectorAll('.inline-compare-reply').forEach(el => el.remove());
  }
  return removed;
}

export function restoreInlineCompares(sessionId, { allLoaded = false } = {}) {
  if (!sessionId || _sessionEnded) return 0;
  _ensureStyles();
  const box = document.getElementById('chat-history');
  if (!box) return 0;
  const all = _storeAll();
  const currentUser = _currentAuthUser();
  const targetsById = new Map();
  for (const el of box.querySelectorAll('.msg-ai[data-db-id]')) {
    if (el.dataset.dbId) targetsById.set(String(el.dataset.dbId), el);
  }
  let restored = 0;
  let dirty = false;
  for (const [key, entry] of Object.entries(all)) {
    if (!entry || !entry.targetDbId) continue;
    const entryOwner = typeof entry.owner === 'string' ? entry.owner : '';
    if ((currentUser && entryOwner !== currentUser) || (!currentUser && entryOwner)) {
      delete all[key];
      dirty = true;
      continue;
    }
    if (String(entry.sessionId) !== String(sessionId)) continue;
    const target = targetsById.get(String(entry.targetDbId));
    if (!target) {
      if (allLoaded) {
        delete all[key];
        dirty = true;
      }
      continue;
    }
    const next = target.nextElementSibling;
    if (next?.classList?.contains('inline-compare-reply') && next.dataset.compareFor === String(entry.targetDbId)) continue;
    try { _buildStoredReply(target, entry); restored++; } catch (err) { console.warn('[inline-compare] restore failed:', err); }
  }
  if (dirty) _writeStore(all);
  return restored;
}

export async function compareMessage(msgElement) {
  let state = null;
  try {
    if (_sessionEnded) return;
    _ensureStyles();
    const dbId = msgElement?.dataset?.dbId;
    const sessionId = sessionModule?.getCurrentSessionId?.();
    if (!dbId || !sessionId) { uiModule.showToast('Wait for the message to finish saving'); return; }

    const startOwner = _currentAuthUser();
    const anchor = msgElement.querySelector('[data-action="compare"]')
      || msgElement.querySelector('.msg-more-btn')
      || msgElement;
    if (_openPicker && _openPickerAnchor === anchor) { _closePicker(); return; }
    const model = await _pickModel(anchor);
    if (!model || _sessionEnded || _currentAuthUser() !== startOwner) return;

    // Cancel any prior in-flight compare without touching completed bubbles.
    _cancelActive();
    state = {
      reply: null,
      role: null,
      body: null,
      model,
      originalMeta: {},
      baseline: null,
      spinner: null,
      originalModelName: '',
      text: '',
      metrics: null,
      tempSessionId: '',
      chatSessionId: String(sessionId),
      targetDbId: String(dbId),
      owner: startOwner,
      abort: new AbortController(),
      cancelled: false,
      startedAt: 0,
      ttft: null,
    };
    _active = state;

    const history = await _history(sessionId, state.abort.signal);
    if (_isStale(state)) return;
    const idx = history.findIndex(m => m?.metadata?._db_id === dbId);
    if (idx < 0) throw new Error('Could not locate this message');
    let userIdx = idx - 1;
    while (userIdx >= 0 && history[userIdx].role !== 'user') userIdx--;
    if (userIdx < 0) throw new Error('No prompt found for this reply');
    const userText = String(history[userIdx].content || '').trim();
    if (!userText) throw new Error('That prompt has no text to compare');
    const seed = history.slice(0, userIdx)
      .filter(m => (m.role === 'user' || m.role === 'assistant') && typeof m.content === 'string' && m.content.trim())
      .map(m => ({ role: m.role, content: m.content }));

    const meta = history[idx].metadata || {};
    state.originalMeta = meta;
    _attachReplyBubble(state, msgElement);
    state.spinner?.updateMessage('Running original model for a fair baseline…');

    const models = await _fetchModels(state.abort.signal);
    if (_isStale(state)) return;
    const origModel = _matchOriginalModel(models, meta);
    if (origModel) {
      state.originalModelName = origModel.name || origModel.id || '';
      try {
        state.baseline = await _measure(state, origModel, userText, seed);
        if (_isStale(state)) return;
      } catch (err) {
        if ((err && err.name === 'AbortError') || _isStale(state)) return;
        if (err && (err.status === 403 || err.status === 400 || err.status === 404)) {
          // Original model is disallowed or unavailable for this account;
          // fall back to stored original metrics and still run the chosen model.
          state.baseline = null;
        } else {
          _showError(state, err?.message || 'Could not run the original model');
          return;
        }
      }
    } else {
      state.originalModelName = _modelKey(meta?.model || meta?.requested_model || meta?.answered_by || '');
    }
    if (_isStale(state)) return;
    state.spinner?.updateMessage('Thinking…');
    await _run(state, userText, seed);
  } catch (err) {
    if ((err && err.name === 'AbortError') || (state && _isStale(state))) return;
    console.error('[inline-compare]', err);
    if (state?.reply) {
      _showError(state, err?.message || 'Compare failed');
    } else {
      uiModule.showError?.(err?.message || 'Compare failed');
    }
  } finally {
    if (state && _active === state) {
      _active = null;
    }
  }
}

export default {
  compareMessage,
  restoreInlineCompares,
  pruneInlineComparesForSessions,
  cleanupStaleTempSessions,
  clearInlineComparesForSession,
  clearInlineCompare,
};
