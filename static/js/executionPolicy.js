// Per-chat execution policy: Plan / Ask / Auto / YOLO.
//
// The server owns the policy. This control only reads it and asks the owner's
// policy route to change it; the active grant, its scope and its expiry are
// always shown from the server's answer, never from local state.

import { getCurrentSessionId } from './sessions.js';
import uiModule from './ui.js?v=20260916largetoolscroll1';
import { getWorkspace } from './workspace.js';
import { loadAuthStatus } from './authStatus.js';

const el = (id) => document.getElementById(id);
const LABELS = { plan: 'Plan', ask: 'Ask', auto: 'Auto', yolo: 'YOLO' };
let current = { mode: 'ask', grant: null, server_time: 0 };
let revision = 0;
let cancelDialog = null;
let busy = false;
let loadedSession = '';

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
  const skew = (current.server_time || 0) * 1000 - Date.now();
  const ms = grant.expires_at * 1000 - (Date.now() + skew);
  if (ms <= 0) return 'expired';
  const m = Math.round(ms / 60000);
  return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m left` : `${m}m left`;
}

function render() {
  const select = el('execution-policy-select');
  const status = el('execution-policy-status');
  const actions = el('execution-policy-actions');
  if (!select || !status) return;
  const ready = !!loadedSession && sessionId() === loadedSession;
  select.disabled = !ready || busy;
  select.value = current.mode;
  for (const button of actions.querySelectorAll('button')) button.disabled = busy;
  const grant = current.grant && current.grant.status === 'active' && ['auto', 'yolo'].includes(current.mode)
    ? current.grant : null;
  const bar = el('execution-policy');
  if (bar) bar.dataset.mode = current.mode;
  if (grant) {
    const where = grant.workspace ? grant.workspace.split('/').filter(Boolean).slice(-2).join('/') : 'no workspace';
    status.textContent = `${LABELS[current.mode]} · ${grant.permissions.join(', ')} · ${where} · ${remaining(grant)}`;
    status.title = `Grant ${grant.grant_id}\nWorkspace: ${grant.workspace || '(none)'}`
      + (grant.objective ? `\nTask: ${grant.objective}` : '');
    if (actions) actions.hidden = false;
  } else {
    const ended = current.grant && current.grant.status !== 'active' ? ` (last grant ${current.grant.status})` : '';
    status.textContent = !sessionId() ? 'Start a chat to change policy'
      : !ready ? (busy ? 'Loading policy' : 'Policy unavailable')
      : current.mode === 'plan' ? 'Investigate and propose only'
      : `Approve gated actions${ended}`;
    status.title = '';
    if (actions) actions.hidden = true;
  }
  if (typeof window.__odysseusSetPlanMode === 'function') {
    window.__odysseusSetPlanMode(current.mode === 'plan');
  }
}

async function update(method, path, body) {
  const request = ++revision;
  const sid = sessionId();
  busy = true;
  render();
  try {
    const policy = await call(method, path, body);
    if (request === revision && sid === sessionId()) {
      loadedSession = sid;
      current = policy;
    }
  } catch (error) {
    if (request === revision && sid === sessionId()) {
      if (method !== 'GET') uiModule.showToast(`Could not update execution policy: ${error.message}`);
    }
  } finally {
    if (request === revision) {
      busy = false;
      render();
    }
  }
}

function refresh() {
  revision++;
  loadedSession = '';
  cancelDialog?.();
  current = { mode: 'ask', grant: null };
  busy = false;
  if (sessionId()) return update('GET');
  render();
}

function ask(mode) {
  const form = el('execution-policy-form');
  if (!form) return Promise.resolve(null);
  el('execution-policy-form-title').textContent = mode === 'yolo'
    ? 'YOLO: autonomous within the permissions below, even after web or mail content'
    : 'Auto: autonomous in this workspace; approval again after outside content';
  el('execution-policy-yolo-perms').hidden = mode !== 'yolo';
  el('execution-policy-workspace').textContent = getWorkspace() || '(the chat’s saved workspace)';
  el('execution-policy-objective').value = '';
  el('execution-policy-lifetime').value = '60';
  for (const input of form.querySelectorAll('input[name="ep-perm"]')) {
    input.checked = input.defaultChecked;
  }
  form.hidden = false;
  el('execution-policy-lifetime').focus();
  return new Promise((resolve) => {
    const done = (value) => {
      form.hidden = true;
      form.onkeydown = null;
      cancelDialog = null;
      resolve(value);
    };
    cancelDialog = () => done(null);
    form.onkeydown = (event) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        cancelDialog();
      }
    };
    el('execution-policy-cancel').onclick = cancelDialog;
    el('execution-policy-confirm').onclick = () => {
      const perms = mode === 'yolo'
        ? Array.from(form.querySelectorAll('input[name="ep-perm"]:checked')).map((i) => i.value)
        : ['workspace'];
      done({
        permissions: perms,
        lifetime_minutes: parseInt(el('execution-policy-lifetime').value, 10) || 60,
        objective: (el('execution-policy-objective').value || '').trim(),
      });
    };
  });
}

async function choose(mode) {
  if (busy || !loadedSession || loadedSession !== sessionId()) return render();
  if (mode !== 'auto' && mode !== 'yolo') return update('PUT', '', { mode });
  const start = revision;
  const workspace = getWorkspace() || null;
  busy = true;
  render();
  const details = await ask(mode);
  if (start !== revision) return;
  if (loadedSession !== sessionId()) return refresh();
  busy = false;
  render();
  el('execution-policy-select').focus();
  if (!details) return;
  if (workspace !== (getWorkspace() || null)) {
    uiModule.showToast('Workspace changed. Open the grant again to confirm its scope.');
    return;
  }
  return update('PUT', '', { mode, ...details, workspace });
}

export async function initExecutionPolicy() {
  const bar = el('execution-policy');
  const select = el('execution-policy-select');
  if (!bar || !select || select._odysseusPolicy) return;
  select._odysseusPolicy = true;
  const auth = await loadAuthStatus().catch(() => null);
  if (auth?.auth_enabled !== true || auth.authenticated !== true) return;
  bar.hidden = false;
  select.addEventListener('change', () => choose(select.value));
  el('execution-policy-revoke').addEventListener('click', () => update('DELETE'));
  el('execution-policy-complete').addEventListener('click', () => update('POST', '/complete'));
  window.addEventListener('odysseus:session-changed', refresh);
  window.addEventListener('odysseus:plan-mode', (event) => {
    const on = !!(event.detail && event.detail.active);
    if (on && current.mode !== 'plan') choose('plan');
    else if (!on && current.mode === 'plan') choose('ask');
  });
  setInterval(() => {
    if (!busy && sessionId() && (!loadedSession || current.grant?.status === 'active')) update('GET');
  }, 30000);
  refresh();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initExecutionPolicy);
} else {
  initExecutionPolicy();
}

export default { initExecutionPolicy };
