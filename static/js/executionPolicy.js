// Per-chat execution policy: Plan / Ask / Auto / YOLO.
//
// The server owns the policy. This control only reads it and asks the owner's
// policy route to change it; the active grant, its scope and its expiry are
// always shown from the server's answer, never from local state.

import { getCurrentSessionId } from './sessions.js';
import { getWorkspace } from './workspace.js';
import { loadAuthStatus } from './authStatus.js';

const el = (id) => document.getElementById(id);
const LABELS = { plan: 'Plan', ask: 'Ask', auto: 'Auto', yolo: 'YOLO' };
let current = { mode: 'ask', grant: null, server_time: 0 };
let timer = null;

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
  select.value = current.mode;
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
    status.textContent = current.mode === 'plan' ? 'Investigate and propose only'
      : `Approve gated actions${ended}`;
    status.title = '';
    if (actions) actions.hidden = true;
  }
  if (typeof window.__odysseusSetPlanMode === 'function') {
    window.__odysseusSetPlanMode(current.mode === 'plan');
  }
}

async function refresh() {
  if (!sessionId()) { current = { mode: 'ask', grant: null }; render(); return; }
  try { current = await call('GET'); } catch (_) { current = { mode: 'ask', grant: null }; }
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
  form.hidden = false;
  return new Promise((resolve) => {
    const done = (value) => { form.hidden = true; resolve(value); };
    el('execution-policy-cancel').onclick = () => done(null);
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
  try {
    let body = { mode };
    if (mode === 'auto' || mode === 'yolo') {
      const details = await ask(mode);
      if (!details) { render(); return; }
      body = { ...body, ...details, workspace: getWorkspace() || null };
    }
    current = await call('PUT', '', body);
  } catch (error) {
    alert(`Could not change the execution policy: ${error.message}`);
  }
  render();
}

export async function initExecutionPolicy() {
  const bar = el('execution-policy');
  const select = el('execution-policy-select');
  if (!bar || !select || select._odysseusPolicy) return;
  select._odysseusPolicy = true;
  const auth = await loadAuthStatus().catch(() => null);
  if (auth?.auth_enabled !== true || auth.authenticated !== true) return;
  bar.hidden = false;
  bar.style.display = 'flex';
  select.addEventListener('change', () => choose(select.value));
  const revoke = el('execution-policy-revoke');
  if (revoke) revoke.addEventListener('click', async () => {
    try { current = await call('DELETE'); } catch (e) { alert(e.message); }
    render();
  });
  const complete = el('execution-policy-complete');
  if (complete) complete.addEventListener('click', async () => {
    try { current = await call('POST', '/complete'); } catch (e) { alert(e.message); }
    render();
  });
  window.addEventListener('odysseus:session-changed', refresh);
  window.addEventListener('odysseus:plan-mode', (event) => {
    const on = !!(event.detail && event.detail.active);
    if (on && current.mode !== 'plan') choose('plan');
    else if (!on && current.mode === 'plan') choose('ask');
  });
  clearInterval(timer);
  timer = setInterval(() => { if (current.grant && current.grant.status === 'active') refresh(); }, 30000);
  refresh();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initExecutionPolicy);
} else {
  initExecutionPolicy();
}

export default { initExecutionPolicy };
