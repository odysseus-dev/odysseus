// Per-chat execution policy: Plan / Ask / Auto / YOLO.
//
// The server owns the policy. This control only reads it and asks the owner's
// policy route to change it; the active grant, its scope and its expiry are
// always shown from the server's answer, never from local state.

import { getCurrentSessionId, preparePolicySession } from './sessions.js';
import uiModule from './ui.js?v=20260916largetoolscroll1';
import { getWorkspace } from './workspace.js';
import { loadAuthStatus } from './authStatus.js';

const el = (id) => document.getElementById(id);
const LABELS = { plan: 'Plan', ask: 'Ask', auto: 'Auto', yolo: 'YOLO' };
let current = { mode: 'ask', grant: null, server_time: 0 };
let revision = 0;
let draft = null;
let workspaceEligible = false;
let receivedAt = 0;
const panel = () => el('execution-policy-panel');
const toggle = () => el('execution-policy-toggle');
let busy = false;
let loadedSession = '';
let opening = false;

function sessionId() {
  try { return getCurrentSessionId() || ''; } catch (_) { return ''; }
}

async function call(method, path, body) {
  const sid = sessionId();
  if (!sid) throw new Error('Start the chat first');
  const res = await fetch(`/api/sessions/${encodeURIComponent(sid)}/execution-policy${path || ''}`, {
    method, credentials: 'same-origin',
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = {};
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
  return data;
}

function remaining(grant) {
  if (!grant) return '';
  const ms = (grant.expires_at - current.server_time) * 1000 - (performance.now() - receivedAt);
  if (ms <= 0) return 'expired';
  const m = Math.ceil(ms / 60000);
  return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m left` : `${m}m left`;
}

// The top layer escapes composer clipping. Keep the panel inside the visible
// viewport when the on-screen keyboard or zoom changes its size.
function positionPanel() {
  const box = panel();
  if (!box.matches(':popover-open')) return;
  const anchor = toggle().getBoundingClientRect();
  const viewport = window.visualViewport;
  const left = viewport?.offsetLeft || 0;
  const top = viewport?.offsetTop || 0;
  const width = viewport?.width || innerWidth;
  const height = viewport?.height || innerHeight;
  const above = anchor.top - top - 18;
  const below = top + height - anchor.bottom - 18;
  box.style.maxWidth = `${width - 24}px`;
  box.style.maxHeight = `${Math.max(above, below)}px`;
  box.style.left = `${Math.max(left + 12, Math.min(anchor.right, left + width - 12) - box.offsetWidth)}px`;
  box.style.top = `${above >= below ? anchor.top - 6 - box.offsetHeight : anchor.bottom + 6}px`;
}

function render() {
  const select = el('execution-policy-select');
  const status = el('execution-policy-status');
  const actions = el('execution-policy-actions');
  const ready = !!loadedSession && sessionId() === loadedSession;
  const label = ready || !sessionId() ? LABELS[current.mode] : 'Policy';
  toggle().disabled = opening || (!ready && busy);
  toggle().setAttribute('aria-label', `Execution policy, ${label}`);
  el('execution-policy-label').textContent = label;
  select.disabled = !ready || busy;
  select.value = draft?.mode || current.mode;
  const grant = ready && current.grant?.status === 'active' ? current.grant : null;
  el('execution-policy').dataset.mode = current.mode;
  status.hidden = !!draft;
  actions.hidden = !grant || !!draft;
  for (const button of actions.querySelectorAll('button')) button.disabled = busy;
  if (grant) {
    status.textContent = [
      `${label} · ${grant.permissions.join(', ')} · ${remaining(grant)}`,
      grant.workspace || 'No workspace', grant.project_id && `Project ${grant.project_id}`,
      grant.objective,
    ].filter(Boolean).join('\n');
  } else {
    status.textContent = !sessionId() ? 'Choose permissions before the first message'
      : !ready ? (busy ? 'Loading policy' : 'Policy unavailable')
      : current.mode === 'plan' ? 'Investigate and propose only' : 'Approve gated actions';
  }
  toggle().title = status.textContent;
  window.__odysseusSetPlanMode?.(current.mode === 'plan');
  positionPanel();
}

function resetForm() {
  draft = null;
  el('execution-policy-form').hidden = true;
  el('execution-policy-objective').value = '';
}

async function update(method, path, body) {
  const request = ++revision;
  const sid = sessionId();
  busy = true;
  render();
  try {
    const policy = await call(method, path, body);
    if (request !== revision || sid !== sessionId()) return;
    if (!Object.hasOwn(LABELS, policy.mode)) throw new Error('Invalid policy response');
    loadedSession = sid;
    current = policy;
    receivedAt = performance.now();
    if (method !== 'GET') {
      panel().hidePopover();
      toggle().focus({ preventScroll: true });
    }
  } catch (error) {
    if (request !== revision || sid !== sessionId()) return;
    loadedSession = '';
    panel().hidePopover();
    if (method !== 'GET') {
      uiModule.showToast(`Could not update execution policy: ${error.message}`);
      return update('GET');
    }
  } finally {
    if (request === revision) {
      busy = false;
      render();
    }
  }
}

async function refresh(event) {
  const openAfterLoad = opening && event?.detail?.materialized === true;
  opening = false;
  revision++;
  loadedSession = '';
  resetForm();
  panel().hidePopover();
  current = { mode: 'ask', grant: null };
  busy = false;
  if (sessionId()) {
    const sid = sessionId();
    const load = update('GET');
    const token = revision;
    await load;
    if (openAfterLoad && token === revision && sessionId() === sid) showLoadedPolicy();
    return;
  }
  render();
}

function showLoadedPolicy() {
  if (loadedSession && loadedSession === sessionId()) panel().showPopover();
  else uiModule.showToast('Could not load permissions. Click again to retry.');
}

async function openPolicy(event) {
  if (loadedSession && sessionId() === loadedSession) return; // Native popover.
  event.preventDefault();
  if (opening || busy) return;
  if (sessionId()) {
    const sid = sessionId();
    await update('GET');
    if (sessionId() === sid) showLoadedPolicy();
    return;
  }
  const token = revision;
  opening = true;
  render();
  try {
    // The materialized session event loads the server policy before opening.
    await preparePolicySession();
  } catch (error) {
    if (token === revision) uiModule.showToast(`Could not start chat: ${error.message}`);
  } finally {
    if (token === revision) {
      opening = false;
      render();
    }
  }
}

function choose(mode) {
  if (busy || !loadedSession || loadedSession !== sessionId()) return render();
  resetForm();
  if (mode !== 'auto' && mode !== 'yolo') return update('PUT', '', { mode });
  const workspace = getWorkspace() || null;
  draft = { mode, workspace, session: loadedSession };
  const form = el('execution-policy-form');
  el('execution-policy-form-title').textContent = mode === 'yolo'
    ? 'Allow routine actions within this scope. Deletion, sending and commands still need approval.'
    : 'Allow workspace changes and isolated commands. Outside content can require approval.';
  el('execution-policy-yolo-perms').hidden = mode !== 'yolo';
  el('execution-policy-workspace').textContent = workspace || '(the chat’s saved workspace)';
  const previous = current.mode === mode ? current.grant : null;
  el('execution-policy-objective').value = previous?.objective || '';
  el('execution-policy-lifetime').value = '60';
  for (const input of form.querySelectorAll('input[name="ep-perm"]')) {
    const initial = input.value === 'workspace' ? !!workspace && workspaceEligible : input.defaultChecked;
    input.checked = previous ? previous.permissions.includes(input.value) : initial;
  }
  form.hidden = false;
  render();
  el('execution-policy-lifetime').focus();
}

function confirmGrant() {
  if (busy || !draft) return;
  const { mode, workspace, session } = draft;
  if (session !== sessionId() || session !== loadedSession) return refresh();
  if (workspace !== (getWorkspace() || null)) {
    uiModule.showToast('Workspace changed. Open the grant again to confirm its scope.');
    panel().hidePopover();
    return;
  }
  const permissions = mode === 'yolo'
    ? Array.from(panel().querySelectorAll('input[name="ep-perm"]:checked'), input => input.value)
    : ['workspace'];
  if (!permissions.length) return uiModule.showToast('Choose at least one permission.');
  const objective = el('execution-policy-objective').value.trim();
  const lifetime_minutes = Number(el('execution-policy-lifetime').value);
  resetForm();
  return update('PUT', '', { mode, workspace, permissions, objective, lifetime_minutes });
}

export async function initExecutionPolicy() {
  const bar = el('execution-policy');
  const select = el('execution-policy-select');
  if (!bar || !select || select._odysseusPolicy) return;
  select._odysseusPolicy = true;
  const auth = await loadAuthStatus().catch(() => null);
  if (auth?.auth_enabled !== true || auth.authenticated !== true) return;
  workspaceEligible = auth.is_admin === true && auth.privileges?.can_use_bash !== false;
  bar.hidden = false;
  toggle().addEventListener('click', openPolicy);
  panel().addEventListener('toggle', () => {
    const open = panel().matches(':popover-open');
    toggle().setAttribute('aria-expanded', String(open));
    if (open) {
      positionPanel();
      select.focus();
    } else {
      resetForm();
      render();
    }
  });
  window.addEventListener('resize', positionPanel);
  window.visualViewport?.addEventListener('resize', positionPanel);
  window.visualViewport?.addEventListener('scroll', positionPanel);
  select.addEventListener('change', () => choose(select.value));
  el('execution-policy-change').addEventListener('click', () => choose(current.mode));
  el('execution-policy-cancel').addEventListener('click', () => panel().hidePopover());
  el('execution-policy-confirm').addEventListener('click', confirmGrant);
  el('execution-policy-objective').addEventListener('keydown', event => {
    if (event.key === 'Enter') event.preventDefault();
  });
  el('execution-policy-revoke').addEventListener('click', () => update('DELETE'));
  el('execution-policy-complete').addEventListener('click', () => update('POST', '/complete'));
  window.addEventListener('odysseus:session-changed', refresh);
  window.addEventListener('odysseus:plan-mode', (event) => {
    const on = !!event.detail?.active;
    if (on && current.mode !== 'plan') choose('plan');
    else if (!on && current.mode === 'plan') choose('ask');
  });
  function sync() {
    if (!busy && !draft && sessionId() && !document.hidden) update('GET');
  }
  window.addEventListener('focus', sync);
  document.addEventListener('visibilitychange', sync);
  setInterval(sync, 30000);
  refresh();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initExecutionPolicy);
} else {
  initExecutionPolicy();
}

export default { initExecutionPolicy };
