// Per-chat execution policy: Plan / Ask / Auto / YOLO.
//
// The server owns the policy. This control only reads it and asks the owner's
// policy route to change it; the active grant, its scope and its expiry are
// always shown from the server's answer, never from local state.

import { getCurrentSessionId } from './sessions.js';
import uiModule from './ui.js?v=20261231release104';
import { getWorkspace } from './workspace.js?v=20261231release104';
import { loadAuthStatus } from './authStatus.js';

const el = (id) => document.getElementById(id);
const LABELS = { plan: 'Plan', ask: 'Ask', auto: 'Auto', yolo: 'YOLO' };
let current = { mode: 'ask', grant: null, server_time: 0 };
let revision = 0;
let draft = null;
let workspaceEligible = false;
let receivedAt = 0;
let expiryTimer;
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

function remaining(ms) {
  const m = Math.ceil(ms / 60000);
  return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m left` : `${m}m left`;
}

function render() {
  const select = el('execution-policy-select');
  const status = el('execution-policy-status');
  const actions = el('execution-policy-actions');
  const ready = !!loadedSession && sessionId() === loadedSession;
  const autonomous = current.mode === 'auto' || current.mode === 'yolo';
  // A failed refresh disables editing but does not revoke the last confirmed grant.
  const ms = current.session === sessionId() && autonomous && current.grant?.status === 'active'
    ? (current.grant.expires_at - current.server_time) * 1000 - (performance.now() - receivedAt)
    : 0;
  const grant = ms > 0 ? current.grant : null;
  // An expired grant returns to Ask, even between polls or while editing a draft.
  clearTimeout(expiryTimer);
  if (grant) expiryTimer = setTimeout(render, Math.ceil(ms));
  const mode = autonomous && !grant ? 'ask' : current.mode;
  const label = grant ? LABELS[mode] : '';
  const indicator = el('chat-context-policy');
  if (indicator && indicator.textContent !== label) {
    indicator.hidden = !grant;
    indicator.textContent = label;
  }
  select.disabled = !ready || busy;
  select.value = draft?.mode || mode;
  el('execution-policy').dataset.mode = mode;
  status.hidden = !!draft;
  actions.hidden = !ready || !grant || !!draft;
  for (const button of actions.querySelectorAll('button')) button.disabled = busy;
  if (ready && grant) {
    status.textContent = [
      `${label} · ${grant.permissions.join(', ')} · ${remaining(ms)}`,
      grant.workspace || 'No workspace', grant.project_id && `Project ${grant.project_id}`,
      grant.objective,
    ].filter(Boolean).join('\n');
  } else {
    status.textContent = !sessionId() ? 'Start a chat to change policy'
      : !ready ? (busy ? 'Loading policy' : 'Policy unavailable')
      : current.mode === 'plan' ? 'Investigate and propose only' : 'Approve gated actions';
  }
  window.__odysseusSetPlanMode?.(current.mode === 'plan');
}

function resetForm() {
  draft = null;
  el('execution-policy-form').hidden = true;
  el('execution-policy-objective').value = '';
}

function closeForm() {
  resetForm();
  render();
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
    current = { ...policy, session: sid };
    receivedAt = performance.now();
  } catch (error) {
    if (request !== revision || sid !== sessionId()) return;
    loadedSession = '';
    resetForm();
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

function refresh() {
  revision++;
  loadedSession = '';
  resetForm();
  current = { mode: 'ask', grant: null };
  busy = false;
  if (sessionId()) return update('GET');
  render();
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
    return closeForm();
  }
  const permissions = mode === 'yolo'
    ? Array.from(el('execution-policy-form').querySelectorAll('input[name="ep-perm"]:checked'), input => input.value)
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
  // Closing the chat settings drops a grant that was not confirmed.
  window.addEventListener('odysseus:chat-settings-closed', closeForm);
  select.addEventListener('change', () => choose(select.value));
  el('execution-policy-change').addEventListener('click', () => choose(current.mode));
  el('execution-policy-cancel').addEventListener('click', closeForm);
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
