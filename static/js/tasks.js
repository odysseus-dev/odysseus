/**
 * Tasks Module — scheduled recurring LLM prompts.
 */

import uiModule from './ui.js?v=20261231release104';
import markdownModule from './markdown.js?v=20261231release104a';
import * as spinnerModule from './spinner.js';
import { makeWindowDraggable } from './windowDrag.js';
import { topPortalZ } from './toolWindowZOrder.js';
import { sortModelIds } from './modelSort.js';
import { ordinalSuffix } from './util/ordinal.js';
import { escapeHtml as _escHtml } from './shared/domain/html.js';
import {
  bindMenuDismiss,
  dismissOrRemove,
  bindExpandedCardDismiss,
  unbindExpandedCardDismiss,
} from './escMenuStack.js';
import { getSettings, invalidateSettings } from './appConfig.js';
import { orderActionMenuItems, actionMenuRank, SELECT_MENU_ICON } from './actionMenuOrder.js';

const API_BASE = window.location.origin;
let _open = false;
let _tasksCascadeNext = false;   // play the domino-in entrance on the next render
let _tasks = [];
let _tasksFetched = false;   // first-fetch sentinel — `false` → show loading row instead of "No tasks yet"
let _escHandler = null;
let _viewingRuns = null; // task id when viewing run history
let _clockInterval = null;
let _taskFailurePending = false;
let _taskCompletionPending = false;
let _taskBulkDeleting = false;
let _pendingFocusAction = null;

const DAYS_OF_WEEK = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];

function _setTaskFailurePending(active) {
  _taskFailurePending = !!active;
  document.getElementById('tool-tasks-btn')?.classList.toggle('task-failure-pending', _taskFailurePending);
  document.getElementById('rail-tasks')?.classList.toggle('task-failure-pending', _taskFailurePending);
}

function _setTaskCompletionPending(active) {
  _taskCompletionPending = !!active;
  document.getElementById('tool-tasks-btn')?.classList.toggle('task-completion-pending', _taskCompletionPending);
  document.getElementById('rail-tasks')?.classList.toggle('task-completion-pending', _taskCompletionPending);
}

// ---- API ----

async function _fetchTasks() {
  try {
    const res = await fetch(`${API_BASE}/api/tasks?include_last_run=true`, { credentials: 'same-origin' });
    const data = await res.json();
    _tasks = data.tasks || [];
  } catch (e) {
    console.error('Failed to fetch tasks:', e);
    _tasks = [];
  }
  _tasksFetched = true;
  const tabCount = document.getElementById('tasks-tab-count');
  if (tabCount) tabCount.textContent = _tasks.length;
  _renderPermissionNote();
}

async function _runFirstOpenOnboarding() {
  try {
    const res = await fetch(`${API_BASE}/api/tasks/onboarding`, { credentials: 'same-origin' });
    if (!res.ok) return;
    const state = await res.json();
    if (state.opened) return;

    await fetch(`${API_BASE}/api/tasks/onboarding`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: false }),
    });
  } catch (e) {
    console.warn('Tasks onboarding failed:', e);
  }
}

async function _createTask(data) {
  const res = await fetch(`${API_BASE}/api/tasks`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  if (!res.ok) throw new Error('Failed to create task');
  return await res.json();
}

async function _updateTask(id, data) {
  const res = await fetch(`${API_BASE}/api/tasks/${id}`, {
    method: 'PUT',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  if (!res.ok) throw new Error('Failed to update task');
  return await res.json();
}

async function _deleteTask(id) {
  const res = await fetch(`${API_BASE}/api/tasks/${id}`, {
    method: 'DELETE', credentials: 'same-origin',
  });
  if (!res.ok) throw new Error('Failed to delete task');
}

function _taskCardById(id) {
  if (!window.CSS?.escape) return null;
  return document.querySelector(`.task-card[data-id="${CSS.escape(String(id))}"]`);
}

function _animateTaskRemoval(ids) {
  const cards = ids.map(_taskCardById).filter(Boolean);
  if (!cards.length) return Promise.resolve();
  for (const card of cards) {
    card.style.maxHeight = `${Math.max(card.getBoundingClientRect().height, card.scrollHeight)}px`;
    card.classList.add('memory-tidy-removing');
  }
  return new Promise(resolve => setTimeout(resolve, 520));
}

function _setTaskCardsDeleting(ids, active) {
  for (const id of ids) {
    const card = _taskCardById(id);
    if (!card) continue;
    card.classList.toggle('task-card-deleting', !!active);
    const existing = card.querySelector('.task-card-delete-busy');
    if (!active) {
      existing?.remove();
      continue;
    }
    if (!existing) {
      const badge = document.createElement('span');
      badge.className = 'task-card-delete-busy';
      badge.innerHTML = '<span class="task-card-delete-busy-label">Deleting</span><span class="task-card-delete-busy-spin" aria-hidden="true"></span>';
      card.appendChild(badge);
    }
  }
}

async function _pauseTask(id) {
  const res = await fetch(`${API_BASE}/api/tasks/${id}/pause`, {
    method: 'POST', credentials: 'same-origin',
  });
  if (!res.ok) throw new Error('Failed to pause task');
}

async function _resumeTask(id) {
  const res = await fetch(`${API_BASE}/api/tasks/${id}/resume`, {
    method: 'POST', credentials: 'same-origin',
  });
  if (!res.ok) throw new Error('Failed to resume task');
}

async function _allowTask({ id, permission_revision }) {
  const res = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(id)}/allow`, {
    headers: { 'If-Match': `"${permission_revision}"` },
    method: 'POST', credentials: 'same-origin',
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not allow the task');
  }
}

async function _runNow(id, force = false) {
  const res = await fetch(`${API_BASE}/api/tasks/${id}/run${force ? '?force=true' : ''}`, {
    method: 'POST', credentials: 'same-origin',
  });
  if (!res.ok) {
    // Surface the backend's actual reason — 409 means "already running",
    // 404 task missing, etc. Previously every error rendered as the same
    // generic "Failed to trigger task", which hid the cause.
    let msg = `Failed to trigger task (${res.status})`;
    try {
      const data = await res.json();
      if (data && data.detail) msg = data.detail;
    } catch (_) {}
    if (res.status === 409) msg = 'Task is already running';
    throw new Error(msg);
  }
}

async function _stopTask(id) {
  const res = await fetch(`${API_BASE}/api/tasks/${id}/stop`, {
    method: 'POST',
    credentials: 'same-origin',
  });
  if (!res.ok) {
    let msg = `Failed to stop task (${res.status})`;
    try {
      const data = await res.json();
      if (data && data.detail) msg = data.detail;
    } catch (_) {}
    throw new Error(msg);
  }
}

async function _fetchRuns(taskId, limit = 10) {
  const res = await fetch(`${API_BASE}/api/tasks/${taskId}/runs?limit=${limit}`, {
    credentials: 'same-origin',
  });
  if (!res.ok) return [];
  const data = await res.json();
  return data.runs || [];
}

let _outputTargets = null;
async function _fetchOutputTargets() {
  if (_outputTargets) return _outputTargets;
  try {
    const res = await fetch(`${API_BASE}/api/tasks/meta/output-targets`, { credentials: 'same-origin' });
    const data = await res.json();
    _outputTargets = data.targets || [];
  } catch (e) {
    _outputTargets = [{ value: 'session', label: 'Session' }];
  }
  return _outputTargets;
}

let _builtinActions = null;
async function _fetchActions() {
  if (_builtinActions) return _builtinActions;
  try {
    const res = await fetch(`${API_BASE}/api/tasks/meta/actions`, { credentials: 'same-origin' });
    const data = await res.json();
    _builtinActions = data.actions || [];
  } catch (e) {
    _builtinActions = [];
  }
  return _builtinActions;
}

async function _fetchUrgentEmailSettings() {
  try {
    return await getSettings();
  } catch (e) {
    return { urgent_email_prompt: '' };
  }
}

async function _saveUrgentEmailSettings(prompt) {
  try {
    await fetch('/api/auth/settings', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        urgent_email_prompt: prompt || '',
      }),
    });
  } finally {
    // The shared snapshot still carries the old prompt — drop it so the next
    // read (here or in any other module) sees what was just written. In a
    // `finally` because a request that throws on the way back may still have
    // been applied.
    invalidateSettings();
  }
}

const _EMAIL_ACCOUNT_ACTIONS = new Set([
  'summarize_emails',
  'draft_email_replies',
  'email_auto_translate',
  'extract_email_events',
  'check_email_urgency',
]);

let _emailAccounts = null;
async function _fetchEmailAccountsForTasks() {
  if (_emailAccounts) return _emailAccounts;
  try {
    const res = await fetch(`${API_BASE}/api/email/accounts`, { credentials: 'same-origin' });
    const data = await res.json();
    _emailAccounts = Array.isArray(data.accounts) ? data.accounts : [];
  } catch (e) {
    _emailAccounts = [];
  }
  return _emailAccounts;
}

function _taskPromptConfig(prompt) {
  const raw = (prompt || '').trim();
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch (_) {
    const cfg = {};
    for (const line of raw.split(/\r?\n/)) {
      const idx = line.indexOf('=');
      if (idx <= 0) continue;
      const key = line.slice(0, idx).trim();
      const val = line.slice(idx + 1).trim();
      if (key) cfg[key] = val;
    }
    return cfg;
  }
}

function _parseTaskEmailOutputTarget(output) {
  const raw = String(output || '').trim();
  if (!raw) return { enabled: false, to: '', accountId: '' };
  if (raw === 'email') return { enabled: true, to: '', accountId: '' };
  if (/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(raw)) return { enabled: true, to: raw, accountId: '' };
  if (!raw.startsWith('email:')) return { enabled: false, to: '', accountId: '' };
  let payload = raw.slice('email:'.length).trim();
  let accountId = '';
  const marker = '|account=';
  const markerIdx = payload.indexOf(marker);
  if (markerIdx >= 0) {
    accountId = payload.slice(markerIdx + marker.length).trim();
    payload = payload.slice(0, markerIdx).trim();
  }
  return {
    enabled: true,
    to: payload && payload !== 'self' ? payload : '',
    accountId,
  };
}

function _buildTaskEmailOutputTarget(to, accountId) {
  const cleanTo = String(to || '').trim();
  const cleanAccount = String(accountId || '').trim();
  const base = `email:${cleanTo || 'self'}`;
  return cleanAccount ? `${base}|account=${cleanAccount}` : (cleanTo ? base : 'email');
}

async function _renderEmailActionOptions(action, existing, extra) {
  if (!_EMAIL_ACCOUNT_ACTIONS.has(action)) return;
  const accounts = (await _fetchEmailAccountsForTasks()).filter(a => a && a.enabled !== false);
  const cfg = _taskPromptConfig(existing?.prompt || '');
  const current = String(cfg.account_id || cfg.email_account_id || '');
  const options = [
    `<option value="" ${current ? '' : 'selected'}>All accounts</option>`,
    ...accounts.map(a => {
      const id = String(a.id || '');
      const label = a.name || a.from_address || a.imap_user || id.slice(0, 8);
      const suffix = a.is_default ? ' (default)' : '';
      return `<option value="${_escHtml(id)}" ${id === current ? 'selected' : ''}>${_escHtml(label + suffix)}</option>`;
    }),
  ].join('');
  extra.insertAdjacentHTML('afterbegin', `
    <label class="task-form-label">Email account</label>
    <select id="task-form-email-account" class="task-form-input">${options}</select>
  `);
}

let _triggerEvents = null;
async function _fetchEvents() {
  if (_triggerEvents) return _triggerEvents;
  try {
    const res = await fetch(`${API_BASE}/api/tasks/meta/events`, { credentials: 'same-origin' });
    const data = await res.json();
    _triggerEvents = data.events || [];
  } catch (e) {
    _triggerEvents = [];
  }
  return _triggerEvents;
}

// ---- Helpers ----

function _scheduleLabel(task) {
  const tt = task.trigger_type || 'schedule';
  if (tt === 'event') {
    const evtName = (task.trigger_event || 'event').replace(/_/g, ' ');
    const n = task.trigger_count || 1;
    return `Every ${n} ${evtName}${n > 1 ? 's' : ''}`;
  }
  if (tt === 'webhook') return 'Webhook';
  const t = task.scheduled_time || '00:00';
  if (task.schedule === 'cron') return `Cron: ${task.cron_expression || '?'} (${task.timezone || 'UTC'})`;
  if (task.schedule === 'once') {
    if (task.scheduled_date) {
      const d = new Date(task.scheduled_date);
      return `Once on ${d.toLocaleDateString()} at ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
    }
    return 'Once';
  }
  // Without a zone the time is in UTC; shift weekly/monthly days when crossing midnight locally.
  const utcLocal = task.timezone ? null : _utcTimeToLocalParts(t);
  const localTime = task.timezone === _browserZone() ? t
    : task.timezone ? `${t} (${task.timezone})` : utcLocal.label;
  const dayDelta = utcLocal ? utcLocal.dayDelta : 0;
  if (task.schedule === 'daily') return `Daily at ${localTime}`;
  if (task.schedule === 'weekly') {
    const dayIdx = _shiftScheduleDay('weekly', task.scheduled_day ?? 0, dayDelta);
    const day = DAYS_OF_WEEK[dayIdx];
    return `Weekly on ${day} at ${localTime}`;
  }
  if (task.schedule === 'monthly') {
    const d = _shiftScheduleDay('monthly', task.scheduled_day ?? 1, dayDelta);
    const suffix = ordinalSuffix(d);
    return `Monthly on ${d}${suffix} at ${localTime}`;
  }
  return task.schedule || '—';
}

function _browserZone() {
  return Intl.DateTimeFormat().resolvedOptions().timeZone;
}

function _parseClockHm(hhmm) {
  const m = /^(\d{1,2}):(\d{2})$/.exec(String(hhmm || '').trim());
  if (!m) return [0, 0];
  const h = Number(m[1]);
  const min = Number(m[2]);
  if (!Number.isInteger(h) || !Number.isInteger(min) || h < 0 || h > 23 || min < 0 || min > 59) {
    return [0, 0];
  }
  return [h, min];
}

function _shiftScheduleDay(schedule, day, dayDelta) {
  const delta = Number.isInteger(dayDelta) ? dayDelta : 0;
  const base = Number.isInteger(day) ? day : (schedule === 'monthly' ? 1 : 0);
  if (schedule === 'weekly') {
    return (((base + delta) % 7) + 7) % 7;
  }
  if (schedule === 'monthly') {
    // Bijective 1..31 wrap aligns with compute_next_run's last-day-of-month clamping for day 31.
    return ((((base - 1 + delta) % 31) + 31) % 31) + 1;
  }
  return base;
}

function _utcTimeToLocalParts(hhmm) {
  const [uh, um] = _parseClockHm(hhmm);
  const d = new Date();
  d.setUTCHours(uh, um, 0, 0);
  const utcDay = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
  const localDay = Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  const dayDelta = Math.round((localDay - utcDay) / 86400000);
  return {
    hours: d.getHours(),
    minutes: d.getMinutes(),
    dayDelta,
    label: d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
  };
}

function _utcTimeToLocal(hhmm) {
  return _utcTimeToLocalParts(hhmm).label;
}

function _localTimeToUtcParts(hhmm) {
  const [h, m] = _parseClockHm(hhmm);
  const d = new Date();
  d.setHours(h, m, 0, 0);
  const localDay = Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  const utcDay = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
  const dayDelta = Math.round((utcDay - localDay) / 86400000);
  const uh = String(d.getUTCHours()).padStart(2, '0');
  const um = String(d.getUTCMinutes()).padStart(2, '0');
  return { time: `${uh}:${um}`, dayDelta };
}

function _localTimeToUtc(hhmm) {
  return _localTimeToUtcParts(hhmm).time;
}

function _relativeTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '';
  const now = Date.now();
  const diff = d - now;
  const abs = Math.abs(diff);
  const past = diff < 0;
  if (abs < 60000) return past ? 'just now' : 'in a moment';
  if (abs < 3600000) {
    const m = Math.round(abs / 60000);
    return past ? `${m}m ago` : `in ${m}m`;
  }
  if (abs < 86400000) {
    const h = Math.round(abs / 3600000);
    return past ? `${h}h ago` : `in ${h}h`;
  }
  const days = Math.round(abs / 86400000);
  return past ? `${days}d ago` : `in ${days}d`;
}

// Absolute local time — unique per second. Used in run history so clustered
// runs don't all read as "just now".
function _absoluteTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '';
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  if (sameDay) return `${hh}:${mm}:${ss}`;
  const mo = String(d.getMonth() + 1).padStart(2, '0');
  const da = String(d.getDate()).padStart(2, '0');
  return `${mo}/${da} ${hh}:${mm}`;
}

function _statusDot(status) {
  const colors = { active: '#4caf50', paused: '#ff9800', completed: '#888', error: '#f44336', failed: '#f44336' };
  const c = colors[status] || '#888';
  return `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${c};box-shadow:0 0 6px ${c}, 0 0 3px ${c};flex-shrink:0;position:relative;top:4px;"></span>`;
}

const _TASK_ICONS = {
  // Chats
  tidy_sessions:       '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
  // Documents
  tidy_documents:      '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/>',
  // Memory (brain)
  consolidate_memory:  '<path d="M12 2a4 4 0 0 0-4 4v2H6a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V10a2 2 0 0 0-2-2h-2V6a4 4 0 0 0-4-4z"/>',
  // Research (magnifying glass)
  tidy_research:       '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
  // Calendar
  tidy_calendar:       '<rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>',
  // Email
  summarize_emails:    '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>',
  draft_email_replies: '<polyline points="9 17 4 12 9 7"/><path d="M20 18v-2a4 4 0 0 0-4-4H4"/>',
  email_auto_translate:'<path d="M5 8h9"/><path d="M9 4v4"/><path d="M4 13c2.2-.2 4.2-1.1 5.5-2.8"/><path d="M10.5 13c-1.1-.6-2-1.5-2.7-2.8"/><path d="M14 20l4-9 4 9"/><path d="M15.4 17h5.2"/>',
  extract_email_events:'<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/><path d="M7 14h5"/><path d="M7 18h8"/>',
  classify_events:    '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/><path d="M8 15h.01M12 15h.01M16 15h.01"/>',
  learn_sender_signatures:'<path d="M20 6 9 17l-5-5"/><path d="M14 6h6v6"/>',
  check_email_urgency: '<path d="M13.73 21a2 2 0 0 1-3.46 0"/><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/>',
  // Skills
  test_skills:         '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>',
  audit_skills:        '<path d="M9 11l3 3L22 4"/><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M4 4.5A2.5 2.5 0 0 1 6.5 2H20v15H6.5A2.5 2.5 0 0 0 4 19.5z"/>',
  // Assistant
  daily_brief:         '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
  // Generic action fallback (gear)
  _action_default:     '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
  // LLM task fallback (chat bubble)
  _llm_default:        '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
};

function _taskIcon(task) {
  const action = task.action;
  let path = _TASK_ICONS[action];
  if (!path) {
    path = task.task_type === 'action' ? _TASK_ICONS._action_default : _TASK_ICONS._llm_default;
  }
  return `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.4;flex-shrink:0;">${path}</svg>`;
}

const _MODEL_BACKED_ACTIONS = new Set([
  'summarize_emails',
  'draft_email_replies',
  'email_auto_translate',
  'extract_email_events',
  'classify_events',
  'learn_sender_signatures',
  'check_email_urgency',
  'test_skills',
  'audit_skills',
  'consolidate_memory',
]);

function _taskAiMark(task) {
  const kind = task?.task_type || task?.kind || '';
  const action = task?.action || '';
  const aiAction = _MODEL_BACKED_ACTIONS.has(action);
  if (!(kind === 'llm' || kind === 'research' || task?.model || task?.endpointUrl || aiAction)) return '';
  return '<svg class="task-ai-mark" width="10" height="10" viewBox="0 0 24 24" fill="currentColor" aria-label="Uses model" title="Uses model"><path d="M12 0L14.59 8.41L23 12L14.59 15.59L12 24L9.41 15.59L1 12L9.41 8.41Z"/></svg>';
}

// ---- Custom pickers ----

function _buildTimePicker(containerId, hour, minute) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  wrap.innerHTML = '';

  const hourSel = document.createElement('select');
  hourSel.className = 'task-form-input task-time-select';
  hourSel.id = containerId + '-hour';
  for (let h = 0; h < 24; h++) {
    const opt = document.createElement('option');
    opt.value = h;
    opt.textContent = String(h).padStart(2, '0');
    if (h === hour) opt.selected = true;
    hourSel.appendChild(opt);
  }

  const sep = document.createElement('span');
  sep.className = 'task-time-sep';
  sep.textContent = ':';

  const minSel = document.createElement('select');
  minSel.className = 'task-form-input task-time-select';
  minSel.id = containerId + '-min';
  for (let m = 0; m < 60; m += 5) {
    const opt = document.createElement('option');
    opt.value = m;
    opt.textContent = String(m).padStart(2, '0');
    if (m === minute || (m <= minute && m + 5 > minute)) opt.selected = true;
    minSel.appendChild(opt);
  }

  wrap.appendChild(hourSel);
  wrap.appendChild(sep);
  wrap.appendChild(minSel);
}

function _getTimePickerValue(containerId) {
  const h = parseInt(document.getElementById(containerId + '-hour')?.value ?? '9', 10);
  const m = parseInt(document.getElementById(containerId + '-min')?.value ?? '0', 10);
  return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
}

function _buildDatePicker(containerId, initialDate) {
  const wrap = document.getElementById(containerId);
  if (!wrap) return;
  wrap.innerHTML = '';

  const now = initialDate || new Date();
  const year = now.getFullYear();
  const month = now.getMonth();
  const day = now.getDate();

  // Year select
  const yearSel = document.createElement('select');
  yearSel.className = 'task-form-input task-date-select';
  yearSel.id = containerId + '-year';
  for (let y = year; y <= year + 2; y++) {
    const opt = document.createElement('option');
    opt.value = y;
    opt.textContent = y;
    if (y === year) opt.selected = true;
    yearSel.appendChild(opt);
  }

  // Month select
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const monthSel = document.createElement('select');
  monthSel.className = 'task-form-input task-date-select';
  monthSel.id = containerId + '-month';
  MONTHS.forEach((name, i) => {
    const opt = document.createElement('option');
    opt.value = i;
    opt.textContent = name;
    if (i === month) opt.selected = true;
    monthSel.appendChild(opt);
  });

  // Day select
  const daySel = document.createElement('select');
  daySel.className = 'task-form-input task-date-select';
  daySel.id = containerId + '-day';
  function populateDays() {
    const y = parseInt(yearSel.value, 10);
    const m = parseInt(monthSel.value, 10);
    const daysInMonth = new Date(y, m + 1, 0).getDate();
    const cur = parseInt(daySel.value, 10) || day;
    daySel.innerHTML = '';
    for (let d = 1; d <= daysInMonth; d++) {
      const opt = document.createElement('option');
      opt.value = d;
      opt.textContent = String(d).padStart(2, '0');
      if (d === Math.min(cur, daysInMonth)) opt.selected = true;
      daySel.appendChild(opt);
    }
  }
  populateDays();
  yearSel.addEventListener('change', populateDays);
  monthSel.addEventListener('change', populateDays);

  wrap.appendChild(yearSel);
  wrap.appendChild(monthSel);
  wrap.appendChild(daySel);
}

function _getDatePickerValue(containerId) {
  const y = parseInt(document.getElementById(containerId + '-year')?.value, 10);
  const m = parseInt(document.getElementById(containerId + '-month')?.value, 10);
  const d = parseInt(document.getElementById(containerId + '-day')?.value, 10);
  return new Date(y, m, d);
}

// ---- Render ----

const _CATEGORY_MAP = {
  // action -> category
  tidy_sessions:        'Chats',
  tidy_documents:       'Documents',
  consolidate_memory:   'Memory',
  tidy_research:        'Research',
  tidy_calendar:        'Calendar',
  classify_events:      'Calendar',
  ping_events:          'Calendar',
  extract_email_events: 'Calendar',
  summarize_emails:           'Email',
  draft_email_replies:        'Email',
  email_auto_translate:       'Email',
  learn_sender_signatures:    'Email',
  check_email_urgency:        'Email',
  daily_brief:                'Assistant',
  test_skills:                'Skills',
  audit_skills:               'Skills',
  ssh_command:          'System',
  run_script:           'System',
  run_local:            'System',
  cookbook_serve:       'Cookbook',
};
// Cookbook serves listed FIRST so a just-saved schedule shows at the
// top instead of scrolling off the bottom of the list. The remaining
// order is preserved for backwards-compatibility with users who've
// learned where things are.
const _CATEGORY_ORDER = ['Calendar', 'Email', 'Chats', 'Documents', 'Memory', 'Research', 'Skills', 'Assistant', 'Cookbook', 'System', 'Other'];
const _CATEGORY_ICONS = {
  Calendar:  '<rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>',
  Email:     '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>',
  Chats:     '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
  Documents: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/>',
  Memory:    '<path d="M12 2a4 4 0 0 0-4 4v2H6a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V10a2 2 0 0 0-2-2h-2V6a4 4 0 0 0-4-4z"/>',
  Research:  '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
  Skills:    '<path d="M9 11l3 3L22 4"/><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M4 4.5A2.5 2.5 0 0 1 6.5 2H20v15H6.5A2.5 2.5 0 0 0 4 19.5z"/>',
  Assistant: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="10" r="3"/><path d="M7 18a5 5 0 0 1 10 0"/>',
  System:    '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
  // Cookbook icon matches the recipe-book glyph used on the sidebar.
  Cookbook:  '<path d="M12 7v14"/><path d="M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z"/>',
  Other:     '<circle cx="12" cy="12" r="3"/>',
};

function _categoryFor(task) {
  if (task.task_type === 'action' && task.action) {
    return _CATEGORY_MAP[task.action] || 'Other';
  }
  if (task.task_type === 'research') return 'Research';
  // LLM tasks get a best-effort area from their title/prompt so custom
  // "follow up on email" tasks don't all collapse into Other.
  if (task.task_type === 'llm' || !task.task_type) {
    const text = `${task.name || ''} ${task.prompt || ''}`.toLowerCase();
    const keywordCategories = [
      ['Email', /\b(e-?mail|inbox|mail|newsletter|reply|draft)\b/],
      ['Calendar', /\b(calendar|meeting|event|appointment)\b/],
      ['Chats', /\b(chat|conversation|session|thread)\b/],
      ['Documents', /\b(document|file|pdf|note)\b/],
      ['Memory', /\b(memory|memories|remember)\b/],
      ['Research', /\b(research|sources)\b/],
      ['Skills', /\b(skill|skills)\b/],
      ['Cookbook', /\b(cookbook|recipe|workflow)\b/],
    ];
    for (const [category, pattern] of keywordCategories) {
      if (pattern.test(text)) return category;
    }
    return task.crew_member_id ? 'Assistant' : 'Other';
  }
  return 'Other';
}

// ---- Multi-select mode (mirrors the library's Select / bulk-bar) ----
function _taskEnterSelect() {
  _taskSelectMode = true; _taskSelected.clear();
  document.getElementById('tasks-bulk-bar')?.classList.remove('hidden');
  const _sb = document.getElementById('tasks-select-btn');
  if (_sb) { _sb.classList.add('active'); _sb.textContent = 'Cancel'; }
  _taskUpdateBulkCount();
  _renderList();
}
function _taskEnterSelectWith(taskId) {
  _taskSelectMode = true;
  _taskSelected.clear();
  _taskSelected.add(taskId);
  document.getElementById('tasks-bulk-bar')?.classList.remove('hidden');
  const selectButton = document.getElementById('tasks-select-btn');
  if (selectButton) { selectButton.classList.add('active'); selectButton.textContent = 'Cancel'; }
  _taskUpdateBulkCount();
  _renderList();
}
function _taskExitSelect() {
  _taskSelectMode = false; _taskSelected.clear();
  document.getElementById('tasks-bulk-bar')?.classList.add('hidden');
  const _sb = document.getElementById('tasks-select-btn');
  if (_sb) { _sb.classList.remove('active'); _sb.textContent = 'Select'; }
  const sa = document.getElementById('tasks-select-all'); if (sa) sa.checked = false;
  _renderList();
}
function _taskIsShown(task) {
  const q = _taskSearch.trim().toLowerCase();
  if (_taskStatusFilter && String(task.status || '').toLowerCase() !== _taskStatusFilter) return false;
  if (_taskFilter && _categoryFor(task) !== _taskFilter) return false;
  if (_activeTaskGroup && _categoryFor(task) !== _activeTaskGroup) return false;
  return !q || `${task.name} ${task.prompt || ''} ${task.action || ''}`.toLowerCase().includes(q);
}
function _taskToggleSelectAll() {
  const sa = document.getElementById('tasks-select-all');
  if (!sa) return;
  _taskSelected.clear();
  // Only what is on the page: a task in another group must not be deleted unseen.
  if (sa.checked) _tasks.filter(_taskIsShown).forEach(t => _taskSelected.add(t.id));
  _taskUpdateBulkCount();
  _renderList();
}
function _taskUpdateBulkCount() {
  const c = document.getElementById('tasks-selected-count');
  if (c) c.textContent = `${_taskSelected.size} Selected`;
  const del = document.getElementById('tasks-bulk-delete');
  if (del) del.disabled = _taskSelected.size === 0;
}
async function _taskBulkDelete() {
  const ids = [..._taskSelected];
  if (!ids.length || _taskBulkDeleting) return;
  const ok = uiModule?.styledConfirm
    ? await uiModule.styledConfirm(`Delete ${ids.length} task${ids.length > 1 ? 's' : ''}? This cannot be undone.`, { confirmText: 'Delete', danger: true })
    : confirm(`Delete ${ids.length} task(s)?`);
  if (!ok) return;
  _taskBulkDeleting = true;
  const countEl = document.getElementById('tasks-selected-count');
  const deleteBtn = document.getElementById('tasks-bulk-delete');
  const cancelBtn = document.getElementById('tasks-bulk-cancel');
  const selectAll = document.getElementById('tasks-select-all');
  const originalDeleteHtml = deleteBtn?.innerHTML || '';
  let busySpinner = null;
  if (deleteBtn) {
    deleteBtn.disabled = true;
    deleteBtn.classList.add('tasks-bulk-loading');
    deleteBtn.innerHTML = '<span class="tasks-bulk-loading-label">Deleting</span>';
    busySpinner = spinnerModule.create('', 'clean', 'whirlpool');
    const spEl = busySpinner.createElement();
    spEl.classList.add('tasks-bulk-whirlpool');
    deleteBtn.appendChild(spEl);
    busySpinner.start();
  }
  if (cancelBtn) cancelBtn.disabled = true;
  if (selectAll) selectAll.disabled = true;
  if (countEl) countEl.textContent = `Deleting 0/${ids.length}…`;
  _setTaskCardsDeleting(ids, true);
  const deletedIds = [];
  let finished = 0;
  try {
    const results = await Promise.allSettled(ids.map(async (id) => {
      try {
        await _deleteTask(id);
        deletedIds.push(id);
      } finally {
        finished += 1;
        if (countEl) countEl.textContent = `Deleting ${finished}/${ids.length}…`;
      }
    }));
    const failed = results.filter(r => r.status === 'rejected').length;
    await _animateTaskRemoval(deletedIds);
    if (uiModule) {
      const msg = failed
        ? `Deleted ${deletedIds.length}, failed ${failed}`
        : `Deleted ${deletedIds.length} task${deletedIds.length > 1 ? 's' : ''}`;
      uiModule.showToast(msg);
    }
    await _fetchTasks();
  } finally {
    _setTaskCardsDeleting(ids, false);
    if (busySpinner) busySpinner.destroy();
    if (deleteBtn) {
      deleteBtn.classList.remove('tasks-bulk-loading');
      deleteBtn.innerHTML = originalDeleteHtml || deleteBtn.innerHTML;
    }
    if (cancelBtn) cancelBtn.disabled = false;
    if (selectAll) selectAll.disabled = false;
    _taskBulkDeleting = false;
    _taskExitSelect();  // clears selection + re-renders the fresh list
  }
}

// Keep the filter chips on one swipeable row. Mouse users can drag the row
// sideways; touch users get native horizontal scrolling.
function _enableTaskChipDragScroll(bar) {
  if (!bar || bar.dataset.dragScrollReady) return;
  bar.dataset.dragScrollReady = '1';
  let down = false, dragged = false, startX = 0, startLeft = 0, pointerId = 0;
  bar.addEventListener('pointerdown', (e) => {
    if (e.pointerType !== 'mouse' || e.button !== 0) return;
    down = true;
    dragged = false;
    startX = e.clientX;
    startLeft = bar.scrollLeft;
    pointerId = e.pointerId;
    bar.classList.add('is-dragging');
  });
  bar.addEventListener('pointermove', (e) => {
    if (!down || e.pointerId !== pointerId) return;
    const dx = e.clientX - startX;
    if (!dragged && Math.abs(dx) > 4) {
      dragged = true;
      bar.setPointerCapture?.(e.pointerId);
    }
    if (dragged) {
      bar.scrollLeft = startLeft - dx;
      e.preventDefault();
    }
  });
  const end = (e) => {
    if (!down) return;
    down = false;
    bar.classList.remove('is-dragging');
    try { bar.releasePointerCapture?.(e.pointerId); } catch (_) {}
    if (dragged) {
      const blockClick = (ev) => { ev.stopPropagation(); ev.preventDefault(); };
      bar.addEventListener('click', blockClick, { capture: true, once: true });
      setTimeout(() => bar.removeEventListener('click', blockClick, true), 60);
    }
  };
  bar.addEventListener('pointerup', end);
  bar.addEventListener('pointercancel', end);
  bar.addEventListener('pointerleave', () => { if (!dragged) end(); });
}

// Category filter chips (library-style tags) — solo-select: click one to
// show only that category, click it again to clear. Hidden if ≤1 category.
function _renderTaskChips() {
  const bar = document.getElementById('tasks-filter-chips');
  if (!bar) return;
  const counts = {};
  for (const t of _tasks) { const c = _categoryFor(t); counts[c] = (counts[c] || 0) + 1; }
  const _taskStatus = (t) => String(t?.status || '').toLowerCase();
  const activeCount = _tasks.filter(t => _taskStatus(t) === 'active').length;
  const pausedCount = _tasks.filter(t => _taskStatus(t) === 'paused').length;
  const cats = Object.keys(counts).sort((a, b) => {
    const ia = _CATEGORY_ORDER.indexOf(a), ib = _CATEGORY_ORDER.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
  if (_taskFilter && !counts[_taskFilter]) _taskFilter = null;
  if (_taskStatusFilter && !({ active: activeCount, paused: pausedCount })[_taskStatusFilter]) _taskStatusFilter = null;
  bar.innerHTML = '';
  bar.style.display = _tasks.length ? 'flex' : 'none';
  // Integration-style filter pills: an "all (N)" chip, then one per category
  // and active/paused with counts. Clicking "all" clears the filter.
  const mkChip = (label, value, active, kind = 'category') => {
    const b = document.createElement('button');
    b.className = 'intg-filter task-filter-chip' + (kind === 'status' ? ' task-status-filter-chip' : '') + (active ? ' active' : '');
    b.textContent = label;
    b.addEventListener('click', () => {
      if (kind === 'status') {
        _taskStatusFilter = _taskStatusFilter === value ? null : value;
        _taskFilter = null;
      } else if (_activeTaskGroup) {
        _activeTaskGroup = value || null;
        _taskFilter = null;
        _taskStatusFilter = null;
        _renderList();
        return;
      } else {
        _taskFilter = value;
        _taskStatusFilter = null;
      }
      _renderList();
    });
    bar.appendChild(b);
  };
  mkChip(`all (${_tasks.length})`, null, !_taskFilter && !_taskStatusFilter && !_activeTaskGroup);
  mkChip(`active (${activeCount})`, 'active', _taskStatusFilter === 'active', 'status');
  mkChip(`paused (${pausedCount})`, 'paused', _taskStatusFilter === 'paused', 'status');
  for (const c of cats) mkChip(`${c} (${counts[c]})`, c, _taskFilter === c || _activeTaskGroup === c);
}

const _needsPermission = (task) => !!task?.needs_permission;

/** Tasks from an earlier version carry no permission, so nothing they do can run until their owner allows it. */
function _renderPermissionNote() {
  const note = document.getElementById('tasks-permission-note');
  if (!note) return;
  const waiting = _tasks.filter(_needsPermission);
  note.hidden = !waiting.length;
  note.textContent = '';
  if (!waiting.length) return;
  const text = document.createElement('p');
  text.textContent = waiting.length === 1
    ? 'One task was saved by an earlier version and needs your permission before it can run.'
    : `${waiting.length} tasks were saved by an earlier version and need your permission before they can run.`;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'memory-toolbar-btn';
  button.textContent = waiting.length === 1 ? 'Allow' : `Allow all ${waiting.length}`;
  button.addEventListener('click', () => _reviewTasks(waiting, button));
  note.append(text, button);
}

async function _reviewTasks(tasks, button) {
  // Capture the same revisions for the dialog and the subsequent requests.
  const approvals = tasks.map(({ id, permission_revision }) => ({ id, permission_revision }));
  const lines = tasks.map(task => {
    const target = task.output_target || 'session';
    const recipient = target.startsWith('mcp__') ? ' (configured From address or task owner)'
      : /^(email|email:(self)?(\|account=.*)?)$/.test(target) ? ' (configured From address or SMTP user)' : '';
    const when = task.trigger_type === 'event'
      ? `event ${task.trigger_event} every ${task.trigger_count ?? 1}`
      : task.trigger_type === 'webhook' ? 'webhook'
      : [task.schedule, task.cron_expression, task.scheduled_date, task.scheduled_time,
         task.scheduled_day == null ? null : `day ${task.scheduled_day} (weekly starts Monday at 0)`,
         task.schedule === 'once' ? 'UTC' : task.timezone || 'UTC']
        .filter(Boolean).join(' ');
    return [
      `${task.name || 'Untitled task'} (${task.id})`,
      `Operation: ${task.task_type || 'llm'} ${task.action || ''}`,
      `Instructions: ${JSON.stringify(task.prompt || '')}`,
      `Trigger: ${when}`,
      `Delivery: ${target}${recipient}`,
      task.session_id && `Chat: ${task.session_id}`,
      task.then_task_id && `Next task: ${task.then_task_id}`,
      task.model && `Model: ${task.model}`,
      task.endpoint_url && `Endpoint: ${task.endpoint_url}`,
      task.crew_member_id && `Crew member: ${task.crew_member_id}`,
      task.character_id && `Character: ${task.character_id} (email results: ${!!task.email_results})`,
      task.max_steps != null && `Step limit: ${task.max_steps}`,
      `Notifications: ${task.notifications_enabled ? 'on' : 'off'}`,
    ].filter(Boolean).join('\n');
  });
  const single = tasks.length === 1;
  if (await uiModule.styledConfirm(lines.join('\n\n'), {
    title: single ? 'Allow this task?' : `Allow ${tasks.length} tasks?`,
    confirmText: single ? 'Allow' : 'Allow all', details: true,
  })) await _doAllow(approvals, button);
}

async function _doAllow(approvals, button) {
  if (button) button.disabled = true;
  let allowed = 0;
  let failure = null;
  for (const approval of approvals) {
    try { await _allowTask(approval); allowed += 1; } catch (e) { failure = e; }
  }
  await _fetchTasks();
  if (_activeTab === 'tasks') _renderMainView();
  if (failure) uiModule?.showError(allowed ? `${allowed} of ${approvals.length} tasks allowed. ${failure.message}` : failure.message);
  else uiModule?.showToast(allowed === 1 ? 'Task allowed' : `${allowed} tasks allowed`);
}

function _renderCompletedTaskStatusShortcuts() {
  const bar = document.getElementById('tasks-completed-status-chips');
  if (!bar) return;
  const statusOf = (t) => String(t?.status || '').toLowerCase();
  const activeCount = _tasks.filter(t => statusOf(t) === 'active').length;
  const pausedCount = _tasks.filter(t => statusOf(t) === 'paused').length;
  if (!_tasks.length) {
    bar.innerHTML = '';
    bar.style.display = 'none';
    return;
  }
  bar.style.display = 'flex';
  const mkShortcut = (label, value) => {
    const b = document.createElement('button');
    b.className = 'memory-cat-chip task-filter-chip task-status-filter-chip';
    b.textContent = label;
    b.addEventListener('click', () => {
      _taskStatusFilter = value;
      _switchTab('tasks');
    });
    bar.appendChild(b);
  };
  bar.innerHTML = '';
  mkShortcut(`active (${activeCount})`, 'active');
  mkShortcut(`paused (${pausedCount})`, 'paused');
}

const _TASK_CACHE_LABELS = {
  summarize_emails: 'email summaries',
  draft_email_replies: 'AI reply drafts',
  email_auto_translate: 'email translations',
  extract_email_events: 'email calendar cache',
  learn_sender_signatures: 'sender signatures',
  check_email_urgency: 'email tags',
};

function _taskClearCacheLabel(taskOrEntry) {
  return _TASK_CACHE_LABELS[taskOrEntry?.action || ''] || '';
}

function _renderList() {
  const list = document.getElementById('tasks-list');
  if (!list) return;
  list.innerHTML = '';
  // Sync the count badges (tab + header).
  const _tabCount = document.getElementById('tasks-tab-count');
  if (_tabCount) _tabCount.textContent = _tasks.length;
  const _headCount = document.getElementById('tasks-head-count');
  if (_headCount) _headCount.textContent = _tasks.length ? `${_tasks.length} task${_tasks.length !== 1 ? 's' : ''}` : '';

  if (_tasks.length === 0) {
    // Differentiate "still loading" from "really empty" so the first paint
    // shows the app whirlpool (matching the document library) rather than a
    // misleading "No tasks yet" message before the fetch completes.
    if (!_tasksFetched) {
      list.appendChild(spinnerModule.createLoadingRow('Loading…'));
    } else {
      list.innerHTML = '<div style="opacity:0.4;font-size:12px;text-align:center;padding:24px 0;">No tasks yet. Create one to get started.</div>';
    }
    return;
  }

  _renderTaskChips();

  // Filter by the active category tag + search query, then either show the
  // category gallery or a dedicated category page with its task list.
  const q = _taskSearch.trim().toLowerCase();
  const visible = _tasks.filter(t => {
    if (_taskStatusFilter && String(t.status || '').toLowerCase() !== _taskStatusFilter) return false;
    if (_taskFilter && _categoryFor(t) !== _taskFilter) return false;
    if (q && !(`${t.name} ${t.prompt || ''} ${t.action || ''}`.toLowerCase().includes(q))) return false;
    return true;
  });
  const _statusRank = { active: 0, paused: 1, completed: 2 };
  visible.sort((a, b) => {
    if (_taskSort === 'name') return (a.name || '').localeCompare(b.name || '');
    if (_taskSort === 'status') {
      const sa = _statusRank[a.status] ?? 9, sb = _statusRank[b.status] ?? 9;
      if (sa !== sb) return sa - sb;
      return (a.name || '').localeCompare(b.name || '');
    }
    // 'recent' (default): category order, then name.
    const ia = _CATEGORY_ORDER.indexOf(_categoryFor(a)), ib = _CATEGORY_ORDER.indexOf(_categoryFor(b));
    if (ia !== ib) return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
    return (a.name || '').localeCompare(b.name || '');
  });
  if (visible.length === 0 && !_activeTaskGroup) {
    list.innerHTML = '<div class="intg-no-results">No matching tasks.</div>';
    _tasksCascadeNext = false;
    return;
  }

  const _groupKey = (task) => _categoryFor(task);
  const _groupRank = (key) => {
    const i = _CATEGORY_ORDER.indexOf(key);
    return i === -1 ? _CATEGORY_ORDER.length : i;
  };
  let _taskListTarget = null;
  let _tasksForPage = [];

  if (_activeTaskGroup) {
    const groupTasks = visible.filter(t => _groupKey(t) === _activeTaskGroup);
    _tasksForPage = groupTasks;
    const activeCount = groupTasks.filter(t => String(t.status || '').toLowerCase() === 'active').length;
    const pausedCount = groupTasks.filter(t => String(t.status || '').toLowerCase() === 'paused').length;
    const nextTask = groupTasks
      .filter(t => t.status === 'active' && t.next_run)
      .sort((a, b) => new Date(a.next_run) - new Date(b.next_run))[0];
    const summary = [
      activeCount ? `${activeCount} active` : '',
      pausedCount ? `${pausedCount} paused` : '',
      nextTask ? `Next ${_relativeTime(nextTask.next_run)}` : '',
    ].filter(Boolean).join(' · ') || 'No active runs';
    const iconPath = _CATEGORY_ICONS[_activeTaskGroup] || _CATEGORY_ICONS.Other;
    const icon = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${iconPath}</svg>`;
    const page = document.createElement('div');
    page.className = 'tasks-group-page';
    page.dataset.taskGroup = _activeTaskGroup;
    page.innerHTML = `
      <div class="tasks-group-page-head">
        <div class="tasks-group-page-title">
          <span class="intg-logo task-group-logo">${icon}</span>
          <div>
            <div class="tasks-group-page-name">${_esc(_activeTaskGroup)}</div>
            <div class="intg-cat">${groupTasks.length} task${groupTasks.length !== 1 ? 's' : ''}</div>
          </div>
        </div>
        <button type="button" class="tasks-group-back" id="tasks-group-back" title="Back to all tasks" aria-label="Back to all tasks">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>
          All tasks
        </button>
      </div>
      <div class="tasks-group-page-summary">${_esc(summary)}</div>
    `;
    const groupList = document.createElement('div');
    groupList.className = 'tasks-group-page-list';
    page.appendChild(groupList);
    list.appendChild(page);
    _taskListTarget = groupList;
    page.querySelector('#tasks-group-back')?.addEventListener('click', () => {
      _activeTaskGroup = null;
      if (_taskSelectMode) _taskExitSelect();
      else _renderList();
    });
    if (groupTasks.length === 0) {
      groupList.innerHTML = '<div class="intg-no-results">No tasks in this group match the current filters.</div>';
    }
  } else {
    const _groupKeys = [...new Set(visible.map(_groupKey))]
      .sort((a, b) => _groupRank(a) - _groupRank(b) || a.localeCompare(b));
    const _gallery = document.createElement('div');
    _gallery.className = 'intg-grid tasks-group-grid';
    list.appendChild(_gallery);
    for (const key of _groupKeys) {
      const groupTasks = visible.filter(t => _groupKey(t) === key);
      const activeCount = groupTasks.filter(t => String(t.status || '').toLowerCase() === 'active').length;
      const pausedCount = groupTasks.filter(t => String(t.status || '').toLowerCase() === 'paused').length;
      const nextTask = groupTasks
        .filter(t => t.status === 'active' && t.next_run)
        .sort((a, b) => new Date(a.next_run) - new Date(b.next_run))[0];
      const summary = [
        activeCount ? `${activeCount} active` : '',
        pausedCount ? `${pausedCount} paused` : '',
        nextTask ? `Next ${_relativeTime(nextTask.next_run)}` : '',
      ].filter(Boolean).join(' · ') || 'No active runs';
      const statusTone = activeCount ? 'ok' : 'muted';
      const statusLabel = activeCount ? 'Active' : pausedCount ? 'Paused' : 'Done';
      const iconPath = _CATEGORY_ICONS[key] || _CATEGORY_ICONS.Other;
      const icon = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${iconPath}</svg>`;
      const card = document.createElement('article');
      card.className = 'intg-tile task-group-card';
      card.dataset.taskGroup = key;
      card.tabIndex = 0;
      card.setAttribute('role', 'button');
      card.innerHTML = `
        <div class="intg-tile-top">
          <span class="intg-logo task-group-logo">${icon}</span>
          <div class="intg-tile-title">
            <div class="intg-name">${_esc(key)}</div>
            <div class="intg-cat">${groupTasks.length} task${groupTasks.length !== 1 ? 's' : ''}</div>
          </div>
        </div>
        <div class="intg-summary">${_esc(summary)}</div>
        <div class="intg-tile-foot">
          <span class="intg-status intg-status-${statusTone}"><span class="intg-status-dot"></span>${statusLabel}</span>
          <span class="intg-manage">View ›</span>
        </div>
      `;
      const openGroup = () => {
        _activeTaskGroup = key;
        _taskFilter = null;
        _renderList();
      };
      card.addEventListener('click', openGroup);
      card.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openGroup();
        }
      });
      _gallery.appendChild(card);
    }
  }

  for (const task of _tasksForPage) {
    const card = document.createElement('div');
    card.className = 'memory-item task-card task-group-row' + (task.status === 'paused' ? ' task-paused' : '');
    card.dataset.id = task.id;

    // Title row: icon + name + actions. Status and built-in details live in
    // the meta line so the title gets the full tile width.
    const titleRow = document.createElement('div');
    titleRow.className = 'task-tile-title-row';
    titleRow.style.cssText = 'display:flex;align-items:flex-start;gap:6px;cursor:pointer;';
    const permissionBadge = _needsPermission(task)
      ? '<span class="task-builtin-badge modified">needs permission</span>'
      : '';
    titleRow.innerHTML = `${_taskIcon(task)}<span class="memory-item-title" title="${_escHtml(task.name)}">${_esc(task.name)}</span>${_taskAiMark(task)}${permissionBadge}<span style="flex:1;"></span>`;

    // ... menu button (hover to show)
    const actionsWrap = document.createElement('div');
    actionsWrap.className = 'memory-item-actions';
    const menuBtn = document.createElement('button');
    menuBtn.className = 'memory-item-btn';
    menuBtn.title = 'Actions';
    menuBtn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg>';
    menuBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      const items = [];
      // Run now stays in the kebab too for users coming from muscle-memory /
      // mobile long-press. The expanded card also shows it next to Edit.
      if (task.status !== 'completed') items.push({ label: 'Run now', icon: '<polyline points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>', action: () => _doRunNow(task.id) });
      items.push({ label: 'Edit', icon: '<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.12 2.12 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>', action: () => _showForm(task) });
      if (task.status === 'active') items.push({ label: 'Pause', icon: '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>', action: () => _doPause(task.id) });
      else if (task.status === 'paused') items.push({ label: 'Resume', icon: '<polygon points="5 3 19 12 5 21 5 3"/>', action: () => _doResume(task.id) });
      items.push({ label: 'History', icon: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>', action: () => _showRunHistory(task.id, task.name) });
      if (task.is_builtin && task.is_modified) {
        items.push({ label: 'Revert to default', icon: '<polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>', action: () => _doRevert(task.id) });
      }
      if (_taskClearCacheLabel(task)) {
        items.push({ label: 'Clear cache', icon: '<path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v5"/><path d="M14 11v5"/>', action: () => _doClearTaskCache(task.id, _taskClearCacheLabel(task)) });
      }
      items.push({
        label: 'Select',
        icon: SELECT_MENU_ICON.replace(/^<svg[^>]*>|<\/svg>$/g, ''),
        action: () => _taskEnterSelectWith(task.id),
      });
      items.push({ label: 'Delete', icon: '<polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/>', action: () => _doDelete(task.id), danger: true });
      _showTaskDropdown(menuBtn, items);
    });
    actionsWrap.appendChild(menuBtn);
    titleRow.appendChild(actionsWrap);

    // Content area
    const content = document.createElement('div');
    content.className = 'task-tile-content';
    content.style.cssText = 'flex:1;min-width:0;';

    content.appendChild(titleRow);

    const categoryLine = document.createElement('div');
    categoryLine.className = 'intg-cat task-tile-cat';
    categoryLine.textContent = _categoryFor(task);
    content.appendChild(categoryLine);

    // Slim meta line (always visible): schedule · next · status · run count.
    const metaParts = [_scheduleLabel(task)];
    if (task.next_run && task.status === 'active') metaParts.push('Next: ' + _relativeTime(task.next_run));
    if (task.run_count > 0) metaParts.push(task.run_count + ' run' + (task.run_count !== 1 ? 's' : ''));
    const meta = document.createElement('div');
    meta.className = 'memory-item-meta';
    meta.style.cssText = 'font-size:10px;';
    const statusKey = String(task.status || '').toLowerCase();
    const statusLabel = ({ active: 'Active', paused: 'Paused', completed: 'Done' })[statusKey];
    if (statusLabel) {
      const tag = document.createElement('span');
      tag.className = 'task-status-tag task-status-tag-' + statusKey;
      tag.title = statusLabel;
      tag.setAttribute('aria-label', statusLabel);
      const dot = document.createElement('span');
      dot.className = 'task-status-dot';
      tag.appendChild(dot);
      meta.appendChild(tag);
    }
    if (task.is_builtin) {
      if (meta.childNodes.length) meta.append(' · ');
      const tag = document.createElement('span');
      tag.className = 'task-builtin-tag';
      tag.textContent = 'Built-in';
      tag.title = 'Built-in task';
      meta.appendChild(tag);
    }
    if (metaParts.length) {
      if (meta.childNodes.length) meta.append(' · ');
      meta.append(document.createTextNode(metaParts.join(' · ')));
    }
    content.appendChild(meta);

    // Expandable detail (revealed on click) — like the library doc/chat cards:
    // extra meta + last-run result + description.
    const detail = document.createElement('div');
    detail.className = 'task-card-detail';
    detail.style.cssText = 'display:none;margin-top:7px;padding:8px 0 2px;border-top:1px solid var(--border);position:relative;';
    const detailActions = document.createElement('div');
    detailActions.style.cssText = 'display:flex;justify-content:flex-end;gap:6px;margin-top:7px;';
    if (_needsPermission(task)) {
      const allowBtn = document.createElement('button');
      allowBtn.type = 'button';
      allowBtn.className = 'memory-toolbar-btn task-detail-allow-btn';
      allowBtn.textContent = 'Allow';
      allowBtn.addEventListener('click', (e) => { e.stopPropagation(); _reviewTasks([task], allowBtn); });
      detailActions.appendChild(allowBtn);
    }
    if (task.status !== 'completed') {
      const runBtn = document.createElement('button');
      runBtn.className = 'memory-toolbar-btn task-detail-run-btn';
      runBtn.title = 'Run now';
      runBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><polyline points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>Run';
      runBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        _doRunNow(task.id);
      });
      detailActions.appendChild(runBtn);

      // A manually-triggered run can remain queued behind the interactive
      // model stream. Offer the existing force-run backend path directly in
      // the expanded task card so the user does not have to find the run in
      // Activity first.
      const waitingForIdle = /waiting\s+for\s+.*?to\s+be\s+idle|queued/i.test(
        String(task.last_run_result || '')
      );
      if (waitingForIdle) {
        const forceRunBtn = document.createElement('button');
        forceRunBtn.className = 'memory-toolbar-btn task-detail-force-run-btn';
        forceRunBtn.title = 'Run anyway, even while Odysseus is busy';
        forceRunBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor" style="vertical-align:-1px;margin-right:4px;"><polygon points="6 4 20 12 6 20 6 4"/></svg>Run anyway';
        forceRunBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          _doRunNow(task.id, true);
        });
        detailActions.appendChild(forceRunBtn);
      }
    }
    const editBtn = document.createElement('button');
    editBtn.className = 'memory-toolbar-btn task-detail-edit-btn';
    editBtn.title = 'Edit task';
    editBtn.innerHTML = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.12 2.12 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>Edit';
    editBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      _showForm(task);
    });
    detailActions.appendChild(editBtn);
    const extra = [];
    if (task.last_run) extra.push('Last: ' + _relativeTime(task.last_run));
    if (task.output_target && task.output_target !== 'session') extra.push('→ ' + task.output_target.replace(/^mcp__/, '').replace(/__/g, ' › '));
    if (task.model) extra.push('model: ' + (task.model.split('/').pop() || task.model));
    if (extra.length) {
      const ex = document.createElement('div');
      ex.style.cssText = 'font-size:10px;opacity:0.4;margin-bottom:6px;';
      ex.textContent = extra.join(' · ');
      detail.appendChild(ex);
    }
    if (task.last_run_status) {
      const isErr = task.last_run_status === 'error' || task.last_run_status === 'failed';
      const color = isErr ? 'var(--red,#e06c75)' : 'var(--green,#50fa7b)';
      const result = (task.last_run_result || '').trim();
      const prev = result.length > 200 ? result.slice(0, 200) + '…' : result;
      const lr = document.createElement('div');
      lr.style.cssText = `font-size:11px;margin-bottom:6px;padding:4px 8px;border-left:2px solid ${color};background:color-mix(in srgb, ${color} 8%, transparent);border-radius:2px;line-height:1.4;cursor:pointer;`;
      lr.innerHTML = `<span style="font-weight:600;color:${color};">${isErr ? '✗' : '✓'}</span> <span style="opacity:0.9;">${_esc(prev) || (isErr ? 'Failed (no detail)' : 'Success (no output)')}</span>`;
      lr.title = 'Open full history';
      lr.addEventListener('click', (e) => { e.stopPropagation(); _showRunHistory(task.id, task.name); });
      detail.appendChild(lr);
    }
    const taskType = task.task_type || 'llm';
    const p = task.prompt || '';
    if (p || taskType === 'action') {
      const desc = document.createElement('div');
      desc.style.cssText = 'font-size:11px;opacity:0.6;line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word;';
      if (taskType === 'action') {
        const am = (_builtinActions || []).find(a => a.name === task.action);
        desc.textContent = am?.description || task.action || '—';
      } else {
        desc.textContent = p;
      }
      detail.appendChild(desc);
    }
    detail.appendChild(detailActions);
    content.appendChild(detail);

    // Select-mode checkbox (mirrors the library's .memory-select-cb).
    if (_taskSelectMode) {
      if (_taskSelected.has(task.id)) card.classList.add('selected');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'memory-select-cb';
      cb.checked = _taskSelected.has(task.id);
      cb.addEventListener('click', (e) => e.stopPropagation());
      cb.addEventListener('change', () => {
        if (cb.checked) _taskSelected.add(task.id); else _taskSelected.delete(task.id);
        card.classList.toggle('selected', cb.checked);
        _taskUpdateBulkCount();
        const sa = document.getElementById('tasks-select-all');
        if (sa) sa.checked = _tasks.length > 0 && _tasks.every(t => _taskSelected.has(t.id));
      });
      titleRow.insertBefore(cb, titleRow.firstChild);
    }

    // Whole-tile click: in select mode toggle the checkbox; otherwise expand.
    // Interactive controls and the expanded detail keep their own behavior.
    content.addEventListener('click', (e) => {
      if (card._suppressNextClick) return;  // long-press just opened the menu
      if (e.target.closest('.memory-item-actions, .task-card-detail, button, a, input, select, textarea')) return;
      if (_taskSelectMode) {
        if (e.target.classList.contains('memory-select-cb')) return;
        const cb = titleRow.querySelector('.memory-select-cb');
        if (cb) { cb.checked = !cb.checked; cb.dispatchEvent(new Event('change')); }
        return;
      }
      const open = detail.style.display === 'none';
      detail.style.display = open ? '' : 'none';
      card.classList.toggle('expanded', open);
      if (open) {
        bindExpandedCardDismiss(card, () => {
          unbindExpandedCardDismiss(card);
          detail.style.display = 'none';
          card.classList.remove('expanded');
        }, 'expanded');
      } else {
        unbindExpandedCardDismiss(card);
      }
    });

    // Long-press (mobile) opens the ⋮ actions menu.
    _attachTaskLongPress(card, menuBtn);

    card.appendChild(content);
    _taskListTarget?.appendChild(card);
  }
  // Domino-in cascade on the first render-with-cards after opening — same
  // staggered entrance the gallery / document library uses. We consume the
  // flag here OR in the early-return branches above so subsequent re-renders
  // (search, filter, edit) don't replay it. Note: opening with 0 tasks AND
  // hitting the early-return ALSO clears the flag, so creating a first task
  // afterwards won't replay the cascade — keeps the entrance scoped to the
  // very first render of the panel.
  if (_tasksCascadeNext && list.querySelector('.task-card')) {
    list.classList.remove('tasks-just-opened');
    void list.offsetWidth;  // force reflow so the class re-fires on re-add
    list.classList.add('tasks-just-opened');
    setTimeout(() => list.classList.remove('tasks-just-opened'), 900);
  }
  _tasksCascadeNext = false;
}

function _esc(s) {
  const d = document.createElement('div');
  d.textContent = s;
  // innerHTML leaves quotes alone, and callers use this inside attributes.
  return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// Long-press a task card (mobile) to open its ⋮ actions menu. Hold 500ms;
// moving the finger >10px or releasing early cancels. Mirrors the library.
function _attachTaskLongPress(card, menuBtn) {
  let hold = null, start = null;
  const cancel = () => { if (hold) { clearTimeout(hold); hold = null; } start = null; };
  card.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.memory-item-actions, .memory-select-cb, button, a, input')) return;
    start = { x: e.clientX, y: e.clientY };
    hold = setTimeout(() => {
      hold = null;
      card._suppressNextClick = true;
      setTimeout(() => { card._suppressNextClick = false; }, 400);
      if (navigator.vibrate) { try { navigator.vibrate(15); } catch (_) {} }
      menuBtn.click();
    }, 500);
  });
  card.addEventListener('pointermove', (e) => {
    if (start && Math.hypot(e.clientX - start.x, e.clientY - start.y) > 10) cancel();
  });
  card.addEventListener('pointerup', cancel);
  card.addEventListener('pointercancel', cancel);
}

function _showTaskDropdown(anchor, items) {
  const existing = document.querySelector('.task-dropdown');
  if (existing && existing._anchor === anchor) {
    if (typeof existing._dismiss === 'function') existing._dismiss();
    else existing.remove();
    return;
  }
  document.querySelectorAll('.task-dropdown').forEach(d => {
    if (typeof d._dismiss === 'function') d._dismiss();
    else dismissOrRemove(d);
  });
  const dd = document.createElement('div');
  dd.className = 'dropdown session-dropdown-menu task-dropdown';
  dd._anchor = anchor;
  dd.style.cssText = `position:fixed;display:block;z-index:${topPortalZ()};`;
  let addedActionDivider = false;
  orderActionMenuItems(items).forEach((item, index, orderedItems) => {
    if (!addedActionDivider && index > 0 && actionMenuRank(item) >= 700) {
      const divider = document.createElement('div');
      divider.className = 'dropdown-divider';
      dd.appendChild(divider);
      addedActionDivider = true;
    }
    const btn = document.createElement('button');
    btn.className = 'dropdown-item-compact' + (item.danger ? ' dropdown-item-danger' : '');
    btn.style.cssText = 'width:100%;border:none;background:none;font-family:inherit;text-align:left;';
    if (item.icon) {
      btn.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.6;flex-shrink:0;">${item.icon}</svg><span>${item.label}</span>`;
    } else {
      btn.textContent = item.label;
    }
    btn.addEventListener('click', (e) => { e.stopPropagation(); close(); item.action(); });
    dd.appendChild(btn);
  });
  document.body.appendChild(dd);
  // Sit above the currently-raised tool modal at any stack depth (#4720): the
  // modal bring-to-front counter climbs unbounded, so a hardcoded z eventually
  // loses. topPortalZ() derives the value from the live tool-window stack.
  dd.style.zIndex = String(topPortalZ());
  const rect = anchor.getBoundingClientRect();
  let top = rect.bottom + 4;
  let left = rect.right - dd.offsetWidth;
  if (left < 8) left = 8;
  if (top + dd.offsetHeight > window.innerHeight - 8) top = rect.top - dd.offsetHeight - 4;
  dd.style.top = top + 'px';
  dd.style.left = left + 'px';
  const openedAt = performance.now();
  const close = bindMenuDismiss(dd, () => { dd.remove(); }, (ev) => {
    // Ignore any clicks that occur within 250ms of the open (covers touch
    // "ghost click" duplicates that were firing right after pointerup and
    // removing the dropdown before the user could see it) — treat as inside.
    if (performance.now() - openedAt < 250) return false;
    return !dd.contains(ev.target);
  });
  dd._dismiss = () => {
    close();
  };
}

// ---- Presets ----

const _TASK_PRESETS = [
  { label: 'Prompt on schedule',    desc: 'Run a prompt daily, weekly, etc.',             taskType: 'llm',      triggerType: 'schedule' },
  { label: 'Prompt on event',       desc: 'Trigger every N sessions or messages',         taskType: 'llm',      triggerType: 'event' },
  { label: 'Research on schedule',  desc: 'Run deep research on a topic',                 taskType: 'research', triggerType: 'schedule' },
  { label: 'Research on event',     desc: 'Run deep research after app events',           taskType: 'research', triggerType: 'event' },
  { label: 'Action on schedule',    desc: 'Run tidy/cleanup on a timer',                  taskType: 'action',   triggerType: 'schedule' },
  { label: 'Action on event',       desc: 'Run tidy/cleanup every N sessions or messages', taskType: 'action', triggerType: 'event' },
  { label: 'Webhook triggered',     desc: 'Trigger via external HTTP call',               taskType: 'llm',      triggerType: 'webhook' },
];

// Icon for each preset, keyed off task/trigger type (24x24 stroke SVG).
function _presetIcon(p) {
  const wrap = (inner) => `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="opacity:0.4;flex-shrink:0;">${inner}</svg>`;
  if (p.taskType === 'research') return wrap('<circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/>');
  if (p.taskType === 'action') return wrap('<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10z"/>'); // sparkle
  if (p.triggerType === 'webhook') return wrap('<path d="M9 17H7A5 5 0 0 1 7 7h2"/><path d="M15 7h2a5 5 0 0 1 0 10h-2"/><line x1="8" y1="12" x2="16" y2="12"/>'); // link
  if (p.triggerType === 'event') return wrap('<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>'); // activity pulse
  return wrap('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'); // clock (scheduled prompt)
}

function _showPresetPicker() {
  const modal = document.getElementById('tasks-modal');
  if (!modal) return;
  const body = modal.querySelector('.modal-body');
  if (!body) return;

  let html = '<div class="admin-card" style="flex:1;display:flex;flex-direction:column;overflow:hidden;">';
  html += '<div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;"><h2 style="margin:0;padding:0;line-height:1;">Add Task</h2></div>';
  html += '<p class="memory-desc" style="position:relative;top:4px;">Describe a task for the AI to draft, or pick a type below to set one up manually.</p>';
  // flex-wrap + min-width:0 on the input lets the row collapse cleanly
  // on narrow modal widths instead of pushing the AI button past the
  // right edge. margin-left:-4px nudges the compose row 4px into the
  // description bar above so the input lines up with it visually.
  html += '<div class="task-ai-compose" style="display:flex;gap:6px;margin:6px 0 10px -4px;flex-wrap:wrap;align-items:center;">'
    + '<input type="text" id="task-ai-input" class="memory-search-input" style="flex:1 1 220px;min-width:0;" placeholder="Describe a task — e.g. &quot;every weekday 7am summarize my unread email&quot;" />'
    + '<button class="memory-toolbar-btn active" id="task-ai-btn" title="Draft a task with AI" style="white-space:nowrap;height:28px;flex:0 0 auto;"><svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor" style="vertical-align:-1px;margin-right:3px;"><path d="M12 0L14.59 8.41L23 12L14.59 15.59L12 24L9.41 15.59L1 12L9.41 8.41Z"/></svg>Draft with AI</button>'
    + '</div>';
  html += '<div class="memory-list" style="max-height:none;flex:1;gap:0px;margin-top:2px;padding-right:8px;">';
  _TASK_PRESETS.forEach((p, i) => {
    html += `<button class="memory-item task-card" data-idx="${i}" style="cursor:pointer;text-align:left;width:100%;font-family:inherit;">
      <div style="flex:1;min-width:0;">
        <div style="display:flex;align-items:center;gap:6px;">${_presetIcon(p)}<span class="memory-item-title" style="flex:1;position:relative;top:0px;">${p.label}</span></div>
        <div style="font-size:10px;opacity:0.4;margin-top:-1px;position:relative;top:3px;">${p.desc}</div>
      </div>
    </button>`;
  });
  html += '</div>';
  html += '</div>';
  body.innerHTML = html;

  body.querySelectorAll('.memory-item[data-idx]').forEach(card => {
    card.addEventListener('click', () => {
      const p = _TASK_PRESETS[parseInt(card.dataset.idx, 10)];
      _showForm(null, p.taskType, p.triggerType);
    });
  });

  // Describe a task in plain language → AI drafts the structured task + opens the form.
  const aiInput = document.getElementById('task-ai-input');
  const aiBtn = document.getElementById('task-ai-btn');
  if (aiBtn && aiInput) {
    aiInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); aiBtn.click(); } });
    aiBtn.addEventListener('click', () => _aiDraftTask(aiInput, aiBtn));
  }
}

// ---- Form ----

function _showForm(existing, initTaskType, initTriggerType) {
  const modal = document.getElementById('tasks-modal');
  if (!modal) return;
  const body = modal.querySelector('.modal-body');
  if (!body) return;

  const curTaskType = existing?.task_type || initTaskType || 'llm';
  const curTriggerType = existing?.trigger_type || initTriggerType || 'schedule';

  body.innerHTML = `
    <div class="admin-card" style="flex:1;display:flex;flex-direction:column;overflow:hidden;">
      <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;">
        <h2 style="margin:0;padding:0;line-height:1;">${existing?.id ? 'Edit Task' : 'New Task'}</h2>
      </div>
      <p class="memory-desc">${existing?.id ? 'Update this task’s schedule, prompt, and output.' : 'Configure a prompt, research, or action to run automatically.'}</p>
    <div class="task-form" style="flex:1;overflow-y:auto;min-height:0;">
      <label class="task-form-label">Name</label>
      <input type="text" id="task-form-name" class="task-form-input" value="${_esc(existing?.name || '')}" placeholder="${existing ? '' : 'Auto-generated if blank'}" />

      <label class="task-form-label">Type</label>
      <div class="task-form-toggle" id="task-form-type-toggle">
        <button class="task-toggle-btn ${curTaskType === 'llm' ? 'active' : ''}" data-val="llm" style="position:relative;top:-4px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>Prompt</button>
        <button class="task-toggle-btn ${curTaskType === 'research' ? 'active' : ''}" data-val="research" style="position:relative;top:-4px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>Research</button>
        <button class="task-toggle-btn ${curTaskType === 'action' ? 'active' : ''}" data-val="action" style="position:relative;top:-4px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>Action</button>
      </div>

      <div id="task-form-type-opts"></div>

      <label class="task-form-label">Trigger</label>
      <div class="task-form-toggle" id="task-form-trigger-toggle">
        <button class="task-toggle-btn ${curTriggerType === 'schedule' ? 'active' : ''}" data-val="schedule" style="position:relative;top:-4px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>Schedule</button>
        <button class="task-toggle-btn ${curTriggerType === 'event' ? 'active' : ''}" data-val="event" style="position:relative;top:-4px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>Event</button>
        <button class="task-toggle-btn ${curTriggerType === 'webhook' ? 'active' : ''}" data-val="webhook" style="position:relative;top:-4px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>Webhook</button>
      </div>

      <div id="task-form-trigger-opts"></div>

      <label class="task-form-label">Output</label>
      <select id="task-form-output" class="task-form-input">
        <option value="session">Session</option>
      </select>
      <div id="task-form-output-extra"></div>

      <label class="task-form-label">Run with model <span style="opacity:0.5;font-weight:normal;font-size:10px;">(optional — uses Utility by default)</span></label>
      <select id="task-form-model" class="task-form-input">
        <option value="">Use Utility default</option>
      </select>

      <label class="task-form-label">Chain</label>
      <select id="task-form-chain" class="task-form-input">
        <option value="">None</option>
      </select>

      <label class="task-form-notif-toggle">
        <input type="checkbox" id="task-form-notif" ${existing && existing.notifications_enabled === false ? '' : 'checked'}>
        <span class="task-form-notif-switch" aria-hidden="true"></span>
        <span class="task-form-notif-copy">
          <span>Notifications</span>
          <span>Silence completion alerts for chatty cron jobs.</span>
        </span>
      </label>

      <div class="task-form-actions">
        <button id="task-form-cancel" class="memory-toolbar-btn"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" style="vertical-align:-1px;margin-right:4px;"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>Cancel</button>
        <button id="task-form-save" class="memory-toolbar-btn active"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:4px;"><polyline points="20 6 9 17 4 12"/></svg>${existing?.id ? 'Save' : 'Create'}</button>
      </div>
    </div>
    </div>
  `;

  // --- Task type toggle ---
  let taskType = curTaskType;
  const typeToggle = document.getElementById('task-form-type-toggle');
  const typeOpts = document.getElementById('task-form-type-opts');

  function renderTypeOpts() {
    typeOpts.innerHTML = '';
    if (taskType === 'llm' || taskType === 'research') {
      const placeholder = taskType === 'research' ? 'What should be researched?' : 'What should the AI do?';
      const _personaOpts = [
        ['', 'Default (no persona)'],
        ['socrates', 'Socrates'],
        ['razor', 'Razor'],
        ['nietzsche', 'Nietzsche'],
        ['spark', 'Spark'],
        ['odysseus', 'Odysseus'],
      ];
      const _curPersona = (existing?.character_id || '').toLowerCase();
      const _personaOptsHtml = _personaOpts.map(([v, label]) =>
        `<option value="${v}" ${v === _curPersona ? 'selected' : ''}>${label}</option>`).join('');
      typeOpts.innerHTML = `
        <label class="task-form-label">${taskType === 'research' ? 'Research question' : 'Prompt'}</label>
        <textarea id="task-form-prompt" class="task-form-input task-form-textarea" rows="4" placeholder="${placeholder}">${existing?.prompt || ''}</textarea>

        <label class="task-form-label">Persona <span style="opacity:0.5;font-weight:normal;font-size:10px;">(optional — biases the output voice)</span></label>
        <select id="task-form-persona" class="task-form-input">${_personaOptsHtml}</select>
      `;
    } else {
      typeOpts.innerHTML = `
        <label class="task-form-label">Action</label>
        <select id="task-form-action" class="task-form-input">
          <option value="">Loading…</option>
        </select>
        <div id="task-form-action-extra"></div>
      `;
      const syncActionExtra = async () => {
        const sel = document.getElementById('task-form-action');
        const extra = document.getElementById('task-form-action-extra');
        if (!sel || !extra) return;
        const action = sel.value;
        if (!_EMAIL_ACCOUNT_ACTIONS.has(action)) {
          extra.innerHTML = '';
          return;
        }
        extra.innerHTML = '';
        await _renderEmailActionOptions(action, existing, extra);
        if (action === 'check_email_urgency') {
          extra.insertAdjacentHTML('beforeend', `
            <label class="task-form-label">Email triage rules</label>
            <textarea id="task-form-urgent-email-prompt" class="task-form-input task-form-textarea" rows="4" placeholder="What should count as urgent? e.g. deadlines, blockers, people waiting outside."></textarea>
            <div class="memory-desc" style="font-size:11px;margin-top:4px;">Pause/resume and schedule are controlled by this task. It tags work, personal, urgent, action-needed, finance, legal, travel, newsletter, marketing, spam, and related mail categories. Urgent/reply-soon emails use your reminder settings.</div>
          `);
          const settings = await _fetchUrgentEmailSettings();
          const promptEl = document.getElementById('task-form-urgent-email-prompt');
          if (promptEl && !promptEl.dataset.loaded) {
            promptEl.value = settings.urgent_email_prompt || '';
            promptEl.dataset.loaded = '1';
          }
          const notifEl = document.getElementById('task-form-notif');
          if (notifEl && !existing?.id) notifEl.checked = false;
        }
      };
      _fetchActions().then(actions => {
        const sel = document.getElementById('task-form-action');
        if (!sel) return;
        sel.innerHTML = '';
        for (const a of actions) {
          const opt = document.createElement('option');
          opt.value = a.name;
          opt.textContent = `${a.name} — ${a.description}`;
          if (existing?.action === a.name) opt.selected = true;
          sel.appendChild(opt);
        }
        sel.addEventListener('change', syncActionExtra);
        syncActionExtra();
      });
    }
  }

  typeToggle.addEventListener('click', (e) => {
    const btn = e.target.closest('.task-toggle-btn');
    if (!btn) return;
    taskType = btn.dataset.val;
    typeToggle.querySelectorAll('.task-toggle-btn').forEach(b => b.classList.toggle('active', b.dataset.val === taskType));
    renderTypeOpts();
  });
  renderTypeOpts();

  // --- Trigger type toggle ---
  let triggerType = curTriggerType;
  let initLocalTimeStr = null;
  let initLocalDay = null;
  const triggerToggle = document.getElementById('task-form-trigger-toggle');
  const triggerOpts = document.getElementById('task-form-trigger-opts');

  function renderTriggerOpts() {
    triggerOpts.innerHTML = '';
    initLocalTimeStr = null;
    initLocalDay = null;
    if (triggerType === 'schedule') {
      triggerOpts.innerHTML = `
        <label class="task-form-label">Frequency</label>
        <select id="task-form-schedule" class="task-form-input">
          <option value="daily" ${(!existing || existing.schedule === 'daily') ? 'selected' : ''}>Daily</option>
          <option value="weekly" ${existing?.schedule === 'weekly' ? 'selected' : ''}>Weekly</option>
          <option value="monthly" ${existing?.schedule === 'monthly' ? 'selected' : ''}>Monthly</option>
          <option value="once" ${existing?.schedule === 'once' ? 'selected' : ''}>Once</option>
          <option value="cron" ${existing?.schedule === 'cron' ? 'selected' : ''}>Cron</option>
        </select>
        <div id="task-form-schedule-opts"></div>
        <div id="task-form-time-section">
          <label class="task-form-label" id="task-form-time-label">Time</label>
          <div class="task-time-picker" id="task-form-time-wrap"></div>
        </div>
      `;

      // Build time picker
      let initH = 9, initM = 0, initDayDelta = 0;
      if (existing && existing.scheduled_time) {
        const [uh, um] = _parseClockHm(existing.scheduled_time);
        if (existing.timezone && existing.schedule !== 'once') {
          initH = uh;
          initM = um;
        } else {
          const localParts = _utcTimeToLocalParts(existing.scheduled_time);
          initH = localParts.hours;
          initM = localParts.minutes;
          initDayDelta = localParts.dayDelta;
        }
      }
      _buildTimePicker('task-form-time-wrap', initH, initM);
      initLocalTimeStr = _getTimePickerValue('task-form-time-wrap');
      initLocalDay = (existing && (existing.schedule === 'weekly' || existing.schedule === 'monthly'))
        ? _shiftScheduleDay(existing.schedule, existing.scheduled_day ?? (existing.schedule === 'monthly' ? 1 : 0), initDayDelta)
        : null;

      const schedSelect = document.getElementById('task-form-schedule');
      const schedOpts = document.getElementById('task-form-schedule-opts');

      function updateScheduleOpts() {
        schedOpts.innerHTML = '';
        const sched = schedSelect.value;
        const timeSection = document.getElementById('task-form-time-section');
        if (timeSection) timeSection.style.display = sched === 'cron' ? 'none' : '';
        const timeLabel = document.getElementById('task-form-time-label');
        // A one-off task has a full date, which the browser sends in UTC.
        if (timeLabel) timeLabel.textContent = existing?.timezone && sched !== 'once' ? `Time (${existing.timezone})` : 'Time';
        if (sched === 'weekly') {
          const label = document.createElement('label');
          label.className = 'task-form-label';
          label.textContent = 'Day of week';
          schedOpts.appendChild(label);
          const sel = document.createElement('select');
          sel.id = 'task-form-day';
          sel.className = 'task-form-input';
          const initWeeklyDay = existing?.schedule === 'weekly'
            ? _shiftScheduleDay('weekly', existing.scheduled_day ?? 0, initDayDelta)
            : null;
          DAYS_OF_WEEK.forEach((day, i) => {
            const opt = document.createElement('option');
            opt.value = i;
            opt.textContent = day;
            if (initWeeklyDay === i) opt.selected = true;
            sel.appendChild(opt);
          });
          schedOpts.appendChild(sel);
        } else if (sched === 'monthly') {
          const label = document.createElement('label');
          label.className = 'task-form-label';
          label.textContent = 'Day of month';
          schedOpts.appendChild(label);
          const inp = document.createElement('input');
          inp.type = 'number';
          inp.id = 'task-form-day';
          inp.className = 'task-form-input';
          inp.min = 1; inp.max = 31;
          inp.value = existing?.schedule === 'monthly'
            ? _shiftScheduleDay('monthly', existing.scheduled_day ?? 1, initDayDelta)
            : 1;
          schedOpts.appendChild(inp);
        } else if (sched === 'once') {
          const label = document.createElement('label');
          label.className = 'task-form-label';
          label.textContent = 'Date';
          schedOpts.appendChild(label);
          const dateWrap = document.createElement('div');
          dateWrap.className = 'task-date-picker';
          dateWrap.id = 'task-form-date';
          schedOpts.appendChild(dateWrap);
          _buildDatePicker('task-form-date', existing?.scheduled_date ? new Date(existing.scheduled_date) : new Date());
        } else if (sched === 'cron') {
          const label = document.createElement('label');
          label.className = 'task-form-label';
          label.textContent = `Cron expression (${existing?.timezone || (existing?.id ? 'UTC' : _browserZone())})`;
          schedOpts.appendChild(label);
          const inp = document.createElement('input');
          inp.type = 'text';
          inp.id = 'task-form-cron';
          inp.className = 'task-form-input';
          inp.placeholder = '*/30 * * * *';
          inp.value = existing?.cron_expression || '';
          schedOpts.appendChild(inp);
          const hint = document.createElement('div');
          hint.style.cssText = 'font-size:10px;opacity:0.4;margin-top:2px;';
          hint.textContent = 'min hour day month weekday — e.g. "0 */2 * * *" = every 2 hours';
          schedOpts.appendChild(hint);
        }
      }
      schedSelect.addEventListener('change', updateScheduleOpts);
      updateScheduleOpts();

    } else if (triggerType === 'event') {
      triggerOpts.innerHTML = `
        <label class="task-form-label">Event</label>
        <select id="task-form-event" class="task-form-input">
          <option value="">Loading…</option>
        </select>
        <label class="task-form-label">Every N occurrences</label>
        <input type="number" id="task-form-trigger-count" class="task-form-input" min="1" max="1000" value="${existing?.trigger_count || 5}" />
      `;
      _fetchEvents().then(events => {
        const sel = document.getElementById('task-form-event');
        if (!sel) return;
        sel.innerHTML = '';
        for (const ev of events) {
          const opt = document.createElement('option');
          opt.value = ev.name;
          opt.textContent = `${ev.name} — ${ev.description}`;
          if (existing?.trigger_event === ev.name) opt.selected = true;
          sel.appendChild(opt);
        }
      });
    } else if (triggerType === 'webhook') {
      if (existing?.webhook_token) {
        const url = `${API_BASE}/api/tasks/${existing.id}/webhook/${existing.webhook_token}`;
        triggerOpts.innerHTML = `
          <label class="task-form-label">Webhook URL</label>
          <div style="display:flex;gap:4px;align-items:center;">
            <input type="text" class="task-form-input" value="${url}" readonly style="flex:1;font-size:11px;opacity:0.8;" id="task-form-webhook-url" />
            <button class="task-btn" id="task-form-webhook-copy" style="white-space:nowrap;">Copy</button>
          </div>
          <div style="font-size:10px;opacity:0.4;margin-top:4px;">POST this URL from any external service to trigger the task. No auth needed.</div>
        `;
        document.getElementById('task-form-webhook-copy')?.addEventListener('click', () => {
          navigator.clipboard.writeText(url);
          if (uiModule) uiModule.showToast('Copied');
        });
      } else {
        triggerOpts.innerHTML = '<div style="font-size:11px;opacity:0.5;margin-top:4px;">Webhook URL will be generated when the task is saved.</div>';
      }
    }
  }

  triggerToggle.addEventListener('click', (e) => {
    const btn = e.target.closest('.task-toggle-btn');
    if (!btn) return;
    triggerType = btn.dataset.val;
    triggerToggle.querySelectorAll('.task-toggle-btn').forEach(b => b.classList.toggle('active', b.dataset.val === triggerType));
    renderTriggerOpts();
  });
  renderTriggerOpts();

  // Populate output targets
  const renderOutputExtra = async () => {
    const outputSel = document.getElementById('task-form-output');
    const extra = document.getElementById('task-form-output-extra');
    if (!outputSel || !extra) return;
    const currentTo = document.getElementById('task-form-output-email-to')?.value;
    const currentAccountId = document.getElementById('task-form-output-email-account')?.value;
    extra.innerHTML = '';
    if (outputSel.value !== 'email') return;
    const parsed = _parseTaskEmailOutputTarget(existing?.output_target || '');
    if (currentTo != null) parsed.to = currentTo;
    if (currentAccountId != null) parsed.accountId = currentAccountId;
    const accounts = (await _fetchEmailAccountsForTasks()).filter(a => a && a.enabled !== false);
    const options = [
      `<option value="" ${parsed.accountId ? '' : 'selected'}>Default sending account</option>`,
      ...accounts.map(a => {
        const id = String(a.id || '');
        const label = a.name || a.from_address || a.imap_user || id.slice(0, 8);
        const suffix = a.is_default ? ' (default)' : '';
        return `<option value="${_escHtml(id)}" ${id === parsed.accountId ? 'selected' : ''}>${_escHtml(label + suffix)}</option>`;
      }),
    ].join('');
    extra.innerHTML = `
      <div class="task-form-output-email" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;margin-top:6px;">
        <label>
          <span class="task-form-label" style="margin-top:0;">From</span>
          <select id="task-form-output-email-account" class="task-form-input">${options}</select>
        </label>
        <label>
          <span class="task-form-label" style="margin-top:0;">To</span>
          <input id="task-form-output-email-to" class="task-form-input" type="email" value="${_escHtml(parsed.to)}" placeholder="Me / selected account" />
        </label>
      </div>
      <div class="memory-desc" style="font-size:10px;margin-top:3px;">Leave To blank to send to the selected account’s own address.</div>
    `;
  };

  _fetchOutputTargets().then(targets => {
    const outputSel = document.getElementById('task-form-output');
    if (!outputSel || targets.length <= 1) return;
    outputSel.innerHTML = '';
    const existingEmailOutput = _parseTaskEmailOutputTarget(existing?.output_target || '');
    let matchedOutput = false;
    for (const t of targets) {
      const opt = document.createElement('option');
      opt.value = t.value;
      opt.textContent = t.label;
      if (existingEmailOutput.enabled && t.value === 'email') {
        opt.selected = true;
        matchedOutput = true;
      } else if (!existingEmailOutput.enabled && existing?.output_target === t.value) {
        opt.selected = true;
        matchedOutput = true;
      }
      outputSel.appendChild(opt);
    }
    if (existing?.output_target && !matchedOutput && !existingEmailOutput.enabled) {
      const opt = document.createElement('option');
      opt.value = existing.output_target;
      opt.textContent = existing.output_target.includes('@') ? `Email: ${existing.output_target}` : existing.output_target;
      opt.selected = true;
      outputSel.appendChild(opt);
    }
    outputSel.addEventListener('change', renderOutputExtra);
    renderOutputExtra();
  });

  // Populate model dropdown from /api/models. Value is "endpoint_url::model"
  // so a single field encodes both the model name and which endpoint to call.
  // Blank value (option 0) = inherit the background-task Utility/Default chain.
  fetch(`${API_BASE}/api/models`, { credentials: 'same-origin' })
    .then(r => r.json())
    .then(data => {
      const modelSel = document.getElementById('task-form-model');
      if (!modelSel) return;
      const items = (data.items || []).filter(it => (it.model_type || 'llm') === 'llm');
      const curKey = existing?.endpoint_url && existing?.model
        ? `${existing.endpoint_url}::${existing.model}`
        : '';
      for (const it of items) {
        if (it.offline || !it.models || it.models.length === 0) continue;
        const group = document.createElement('optgroup');
        group.label = it.endpoint_name || it.host || 'endpoint';
        const all = sortModelIds([...(it.models || []), ...(it.models_extra || [])]);
        for (const m of all) {
          const opt = document.createElement('option');
          opt.value = `${it.url}::${m}`;
          opt.textContent = m;
          if (opt.value === curKey) opt.selected = true;
          group.appendChild(opt);
        }
        modelSel.appendChild(group);
      }
      // Preserve a previously-set pairing even if /api/models doesn't list it
      // anymore (e.g. endpoint disabled). Shows so the user knows it's set.
      if (curKey && modelSel.value !== curKey) {
        const opt = document.createElement('option');
        opt.value = curKey;
        opt.textContent = `${existing.model} (unlisted endpoint)`;
        opt.selected = true;
        modelSel.appendChild(opt);
      }
    })
    .catch(() => {});

  // Populate chain dropdown
  const chainSel = document.getElementById('task-form-chain');
  if (chainSel) {
    const otherTasks = _tasks.filter(t => !existing || t.id !== existing.id);
    for (const t of otherTasks) {
      const opt = document.createElement('option');
      opt.value = t.id;
      opt.textContent = t.name;
      if (existing?.then_task_id === t.id) opt.selected = true;
      chainSel.appendChild(opt);
    }
  }

  // Cancel — return to the Tasks tab (keeps the active-tab highlight in sync)
  document.getElementById('task-form-cancel').addEventListener('click', () => {
    _switchTab('tasks');
  });

  // Esc on the form goes back to the Add tab's preset picker (not the Tasks
  // tab — Cancel handles that). Capture-phase + stopImmediatePropagation so
  // app.js's generic modal-dismiss doesn't close the whole Tasks window first.
  if (window._tasksFormEsc) document.removeEventListener('keydown', window._tasksFormEsc, true);
  window._tasksFormEsc = (e) => {
    if (e.key !== 'Escape') return;
    if (!document.getElementById('task-form-save')) {
      // Form is no longer in the DOM — detach to stop leaking.
      document.removeEventListener('keydown', window._tasksFormEsc, true);
      window._tasksFormEsc = null;
      return;
    }
    const t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) {
      t.blur();
      return;
    }
    e.stopImmediatePropagation();
    e.preventDefault();
    _showPresetPicker();
  };
  document.addEventListener('keydown', window._tasksFormEsc, true);

  // Save
  document.getElementById('task-form-save').addEventListener('click', async () => {
    const nameEl = document.getElementById('task-form-name');
    const outputSelValue = document.getElementById('task-form-output')?.value || 'session';
    let outputTarget = outputSelValue;
    if (outputSelValue === 'email') {
      const to = document.getElementById('task-form-output-email-to')?.value || '';
      const accountId = document.getElementById('task-form-output-email-account')?.value || '';
      outputTarget = _buildTaskEmailOutputTarget(to, accountId);
    }

    const payload = {
      task_type: taskType,
      trigger_type: triggerType,
      output_target: outputTarget,
    };
    if (nameEl) payload.name = nameEl.value.trim() || undefined;

    // Model / endpoint override. Blank = inherit session default. Otherwise
    // value is `endpoint_url::model_id`.
    const modelVal = document.getElementById('task-form-model')?.value || '';
    if (modelVal) {
      const idx = modelVal.indexOf('::');
      if (idx > 0) {
        payload.endpoint_url = modelVal.slice(0, idx);
        payload.model = modelVal.slice(idx + 2);
      }
    } else {
      // Explicitly clear so a previously-pinned task can return to default.
      payload.endpoint_url = '';
      payload.model = '';
    }

    // Chain
    const chainVal = document.getElementById('task-form-chain')?.value;
    payload.then_task_id = chainVal || '';

    // Notifications toggle — defaults to true if absent.
    const notifEl = document.getElementById('task-form-notif');
    if (notifEl) payload.notifications_enabled = !!notifEl.checked;

    // Task type specifics
    if (taskType === 'llm' || taskType === 'research') {
      const prompt = document.getElementById('task-form-prompt')?.value?.trim();
      if (!prompt) {
        if (uiModule) uiModule.showError('Prompt is required');
        return;
      }
      payload.prompt = prompt;
      const personaVal = document.getElementById('task-form-persona')?.value || '';
      payload.character_id = personaVal;
    } else {
      // Non-llm/research tasks: explicitly clear any persona on switch.
      payload.character_id = '';
      const action = document.getElementById('task-form-action')?.value;
      if (!action) {
        if (uiModule) uiModule.showError('Select an action');
        return;
      }
      payload.action = action;
      if (_EMAIL_ACCOUNT_ACTIONS.has(action)) {
        const accountId = document.getElementById('task-form-email-account')?.value || '';
        payload.prompt = accountId ? JSON.stringify({ account_id: accountId }) : '';
      }
      if (action === 'check_email_urgency') {
        const urgentPrompt = document.getElementById('task-form-urgent-email-prompt')?.value || '';
        try {
          await _saveUrgentEmailSettings(urgentPrompt);
        } catch (e) {
          if (uiModule) uiModule.showError('Failed to save urgency rules');
          return;
        }
      }
    }

    // Trigger specifics
    if (triggerType === 'schedule') {
      const schedSelect = document.getElementById('task-form-schedule');
      payload.schedule = schedSelect?.value || 'daily';
      // The day and the time are the user's own. A saved cron expression or built-in job stays in UTC.
      const staysUtc = existing?.id && (payload.schedule === 'cron' || payload.task_type === 'action');
      if ((!existing?.id || !existing?.timezone) && !staysUtc) {
        payload.timezone = existing?.timezone || _browserZone();
      }

      if (payload.schedule === 'cron') {
        const cronVal = document.getElementById('task-form-cron')?.value?.trim();
        if (!cronVal) {
          if (uiModule) uiModule.showError('Cron expression is required');
          return;
        }
        payload.cron_expression = cronVal;
      } else {
        const timeVal = _getTimePickerValue('task-form-time-wrap');
        const keepsLocal = Boolean((existing?.timezone || payload.timezone) && payload.schedule !== 'once');
        const dayInput = document.getElementById('task-form-day');
        const pickedDay = dayInput ? parseInt(dayInput.value, 10) : null;
        const untouchedUtc = Boolean(
          staysUtc && !existing?.timezone && payload.schedule === existing.schedule
          && timeVal === initLocalTimeStr
          && (!dayInput || pickedDay === initLocalDay)
        );
        if (untouchedUtc) {
          // Preserve untouched UTC schedule verbatim across same-day DST transitions.
          payload.scheduled_time = existing.scheduled_time;
          if (dayInput) payload.scheduled_day = existing.scheduled_day;
        } else {
          const utcParts = keepsLocal ? null : _localTimeToUtcParts(timeVal);
          payload.scheduled_time = keepsLocal ? timeVal : utcParts.time;
          if (dayInput && Number.isInteger(pickedDay)) {
            payload.scheduled_day = keepsLocal
              ? pickedDay
              : _shiftScheduleDay(payload.schedule, pickedDay, utcParts.dayDelta);
          }
        }

        if (payload.schedule === 'once' && document.getElementById('task-form-date')) {
          const pickedDate = _getDatePickerValue('task-form-date');
          const [h, m] = timeVal.split(':').map(Number);
          pickedDate.setHours(h, m, 0, 0);
          payload.scheduled_date = pickedDate.toISOString();
        }
      }
    } else if (triggerType === 'event') {
      const evSel = document.getElementById('task-form-event');
      const countInput = document.getElementById('task-form-trigger-count');
      if (!evSel?.value) {
        if (uiModule) uiModule.showError('Select an event');
        return;
      }
      payload.trigger_event = evSel.value;
      payload.trigger_count = parseInt(countInput?.value || '5', 10);
    }
    // webhook: no extra fields needed, token is auto-generated server-side
    if (triggerType !== 'schedule' && !existing?.timezone) payload.timezone = _browserZone();

    try {
      // Edit only when we have a real existing task (has an id). A draft
      // object passed for AI pre-fill has no id → create via POST.
      if (existing && existing.id) {
        await _updateTask(existing.id, payload);
        if (uiModule) uiModule.showToast('Task updated');
      } else {
        await _createTask(payload);
        if (uiModule) uiModule.showToast('Task created');
      }
      await _fetchTasks();
      _switchTab('tasks');
    } catch (e) {
      if (uiModule) uiModule.showError(e.message);
    }
  });
}

// ---- Run History ----

async function _showRunHistory(taskId, taskName) {
  _viewingRuns = taskId;
  const modal = document.getElementById('tasks-modal');
  if (!modal) return;
  const body = modal.querySelector('.modal-body');
  if (!body) return;

  body.innerHTML = '';
  body.appendChild(spinnerModule.createLoadingRow('Loading…'));

  const runs = await _fetchRuns(taskId);

  let html = `<div class="task-history-header">
    <button id="task-history-back" class="task-btn">← Back</button>
    <span style="font-size:13px;opacity:0.7;">${_esc(taskName)} — Run history</span>
  </div>`;

  if (runs.length === 0) {
    html += '<div style="opacity:0.4;font-size:12px;text-align:center;padding:24px 0;">No runs yet.</div>';
  } else {
    html += '<div class="task-runs-list">';
    for (const run of runs) {
      const statusClass = run.status === 'success' ? 'task-run-success' : (run.status === 'error' || run.status === 'failed') ? 'task-run-error' : 'task-run-running';
      html += `<div class="task-run-item ${statusClass}">
        <div class="task-run-item-header">
          ${_statusDot(run.status === 'success' ? 'active' : run.status)}
          <span>${run.status}</span>
          ${run.model ? `<span class="task-run-model" style="font-size:10px;opacity:0.5;">${_esc(run.model.split('/').pop())}</span>` : ''}
          <span class="task-run-time" title="${run.started_at ? _esc(_relativeTime(run.started_at)) : ''}">${run.started_at ? _absoluteTime(run.started_at) : ''}</span>
        </div>
        <div class="task-run-result">${_esc(run.result ? (run.result.length > 300 ? run.result.slice(0, 300) + '…' : run.result) : run.error || '—')}</div>
      </div>`;
    }
    html += '</div>';
  }

  body.innerHTML = html;

  document.getElementById('task-history-back').addEventListener('click', () => {
    _viewingRuns = null;
    _renderMainView();
  });

  // Click to expand/collapse result
  body.querySelectorAll('.task-run-item').forEach((item, i) => {
    const resultEl = item.querySelector('.task-run-result');
    const run = runs[i];
    if (!run.result || run.result.length <= 300) return;
    let expanded = false;
    resultEl.style.cursor = 'pointer';
    resultEl.addEventListener('click', () => {
      expanded = !expanded;
      resultEl.textContent = expanded ? run.result : run.result.slice(0, 300) + '…';
    });
  });
}

// ---- Actions ----

async function _doPause(id) {
  try {
    await _pauseTask(id);
    if (uiModule) uiModule.showToast('Task paused');
    await _fetchTasks();
    _renderMainView();
  } catch (e) { if (uiModule) uiModule.showError(e.message); }
}

async function _doResume(id) {
  try {
    await _resumeTask(id);
    if (uiModule) uiModule.showToast('Task resumed');
    await _fetchTasks();
    _renderMainView();
  } catch (e) { if (uiModule) uiModule.showError(e.message); }
}

async function _doRunNow(id, force = false) {
  try {
    await _runNow(id, force);
    if (uiModule) uiModule.showToast(force ? 'Task triggered in parallel' : 'Task triggered');
  } catch (e) {
    // Mirror the polling notification surface so the user sees the same kind
    // of feedback they get for finished/failed tasks — a real browser
    // Notification when permission is granted, toast fallback otherwise.
    const msg = e.message || 'Failed to trigger task';
    let fired = false;
    try {
      if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
        new Notification('Task', { body: msg, tag: 'task-runnow-' + id, icon: '/static/favicon.ico' });
        fired = true;
      }
    } catch (_) {}
    if (!fired && uiModule) uiModule.showError(msg);
  }
}

async function _doDelete(id) {
  const ok = uiModule?.styledConfirm
    ? await uiModule.styledConfirm('Delete this task and all its run history?', { confirmText: 'Delete', danger: true })
    : confirm('Delete this task and all its run history?');
  if (!ok) return;
  try {
    await _deleteTask(id);
    await _animateTaskRemoval([id]);
    if (uiModule) uiModule.showToast('Task deleted');
    await _fetchTasks();
    _renderMainView();
  } catch (e) { if (uiModule) uiModule.showError(e.message); }
}

async function _doRevert(id) {
  const ok = uiModule?.styledConfirm
    ? await uiModule.styledConfirm('Revert this built-in task to its default schedule and settings?', { confirmText: 'Revert' })
    : confirm('Revert this built-in task to its default?');
  if (!ok) return;
  try {
    const res = await fetch(`${API_BASE}/api/tasks/${id}/revert`, { method: 'POST', credentials: 'same-origin' });
    if (!res.ok) throw new Error('Failed to revert task');
    if (uiModule) uiModule.showToast('Reverted to default');
    await _fetchTasks();
    _renderMainView();
  } catch (e) { if (uiModule) uiModule.showError(e.message); }
}

async function _doClearTaskCache(id, label = 'cache') {
  const ok = uiModule?.styledConfirm
    ? await uiModule.styledConfirm(`Clear cached ${label} for this task?`, { confirmText: 'Clear' })
    : confirm(`Clear cached ${label} for this task?`);
  if (!ok) return;
  try {
    const res = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(id)}/clear-cache`, {
      method: 'POST',
      credentials: 'same-origin',
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
    const n = Object.values(data.cleared || {}).reduce((a, b) => a + Number(b || 0), 0) + Number(data.files || 0);
    if (uiModule) uiModule.showToast(`Cleared ${label}${n ? ` (${n})` : ''}`);
  } catch (e) {
    if (uiModule) uiModule.showError(`Clear cache failed: ${e.message || e}`);
  }
}

async function _doToggleAll(pause) {
  const targets = _tasks.filter(t => t.status === (pause ? 'active' : 'paused'));
  if (targets.length === 0) {
    if (uiModule) uiModule.showToast('No tasks to ' + (pause ? 'pause' : 'resume'));
    return;
  }
  const verb = pause ? 'Pause' : 'Resume';
  let confirmed = true;
  if (uiModule?.styledConfirm) {
    confirmed = await uiModule.styledConfirm(
      `${verb} all ${targets.length} ${pause ? 'active' : 'paused'} task(s)?`,
      { confirmText: verb + ' all' }
    );
  } else if (typeof confirm === 'function') {
    confirmed = confirm(`${verb} ${targets.length} task(s)?`);
  }
  if (!confirmed) return;
  let ok = 0, fails = [];
  for (const t of targets) {
    try {
      if (pause) await _pauseTask(t.id);
      else await _resumeTask(t.id);
      ok++;
    } catch (e) {
      fails.push(t.name || t.id);
    }
  }
  if (uiModule) {
    if (fails.length === 0) uiModule.showToast(`${verb}d all ${ok} task(s)`);
    else uiModule.showError(`${verb}d ${ok}/${targets.length} — failed: ${fails.slice(0, 3).join(', ')}`);
  }
  await _fetchTasks();
  _renderMainView();
}

function _syncPauseAllButton() {
  const toggle = document.getElementById('tasks-pause-all-btn');
  const input = toggle?.querySelector('input');
  if (!toggle || !input) return;
  const hasActive = _tasks.some(t => t.status === 'active');
  const hasPaused = _tasks.some(t => t.status === 'paused');
  if (hasActive) {
    // The switch is "tasks on": checked means at least one task is running.
    input.checked = true;
    input.disabled = false;
    toggle.title = 'Tasks on — turn off to pause all active tasks';
    toggle.setAttribute('aria-label', 'Tasks on. Turn off to pause all active tasks.');
  } else if (hasPaused) {
    input.checked = false;
    input.disabled = false;
    toggle.title = 'Tasks paused — turn on to resume all paused tasks';
    toggle.setAttribute('aria-label', 'Tasks paused. Turn on to resume all paused tasks.');
  } else {
    input.checked = false;
    input.disabled = true;
    toggle.title = 'No active or paused tasks';
    toggle.setAttribute('aria-label', 'No active or paused tasks');
  }
}

// ---- Tab routing ----

let _activeTab = 'tasks';

function _switchTab(tab) {
  _activeTab = tab;
  const modal = document.getElementById('tasks-modal');
  if (!modal) return;
  modal.querySelectorAll('.tasks-tab').forEach(b => {
    const on = b.dataset.tab === tab;
    b.setAttribute('aria-selected', on ? 'true' : 'false');
    b.classList.toggle('active', on);
  });
  if (tab === 'tasks') _renderMainView();
  else if (tab === 'completed') _renderCompletedView();
  else if (tab === 'activity') _renderActivityView();
  else if (tab === 'new') _showPresetPicker();
}

function _runToActivityEntry(r) {
  let resultText = r.result || r.error || '';
  if (!resultText) {
    if (r.status === 'queued')  resultText = '_Queued — waiting for a free slot…_';
    if (r.status === 'running') resultText = '_Running…_';
  }
  return {
    kind: r.task_type || 'llm',
    taskName: r.task_name || (r.task_type === 'action' ? (r.action || 'Action') : 'Task'),
    taskId: r.task_id,
    action: r.action || '',
    result: resultText,
    prompt: '',
    ts: r.finished_at || r.started_at,
    status: r.status,
    model: r.model || '',
    imagesAsLinks: r.images_as_links === true,
    endpointUrl: r.endpoint_url || '',
    sessionId: r.session_id || '',
    researchId: r.research_id || '',
    output_target: r.output_target || 'session',
  };
}

function _isFinishedRun(entry) {
  return !['queued', 'running', 'skipped'].includes(entry.status || '');
}

function _isChatResultRun(entry) {
  return _isFinishedRun(entry)
    && (entry.kind === 'llm' || entry.kind === 'research')
    && !!(entry.result || '').trim();
}

async function _renderCompletedView() {
  _setTaskCompletionPending(false);
  const modal = document.getElementById('tasks-modal');
  const body = modal?.querySelector('.modal-body');
  if (!body) return;
  body.innerHTML = `
    <div class="admin-card tasks-activity-card tasks-completed-card" style="flex:1;display:flex;flex-direction:column;overflow:hidden;min-height:0;">
      <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;">
        <h2 style="margin:0;padding:0;line-height:1;">Completed</h2>
        <button class="memory-toolbar-btn" id="tasks-completed-refresh" title="Refresh" style="margin-left:auto;"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;"><path d="M1 4v6h6"/><path d="M23 20v-6h-6"/><path d="M20.49 9A9 9 0 0 0 5.64 5.64L1 10m22 4l-4.64 4.36A9 9 0 0 1 3.51 15"/></svg></button>
      </div>
      <p class="memory-desc">Completed assistant/research outputs you can open in chat.</p>
      <div id="tasks-completed-status-chips" class="tasks-activity-filters" style="display:none;gap:5px;flex-wrap:wrap;margin:0 0 8px;position:relative;top:-2px;"></div>
      <div id="tasks-completed-list" class="memory-list tasks-activity-list tasks-completed-list" style="flex:1;overflow:auto;font-size:13px;min-height:0;"></div>
    </div>
  `;
  document.getElementById('tasks-completed-refresh')?.addEventListener('click', _renderCompletedView);
  _renderCompletedTaskStatusShortcuts();
  const list = document.getElementById('tasks-completed-list');
  list?.appendChild(spinnerModule.createLoadingRow('Loading…'));
  try {
    const res = await fetch(`${API_BASE}/api/tasks/runs/recent?limit=${_completedLimit}&max_result_chars=10000`, { credentials: 'same-origin' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const finished = (data.runs || []).map(_runToActivityEntry).filter(_isChatResultRun);
    _completedHasMore = !!data.has_more && _completedLimit < 200;
    _activityEntries = finished;
    _syncCompletedTabCount(finished.length);
    if (!list) return;
    if (finished.length === 0) {
      if (_completedFallbackToTasksOnce) {
        _completedFallbackToTasksOnce = false;
        _switchTab('tasks');
        return;
      }
      list.innerHTML = '<div class="doclib-empty task-completed-empty">No completed task outputs yet.</div>';
      return;
    }
    _completedFallbackToTasksOnce = false;
    list.innerHTML = finished.map(_renderCompletedPreviewEntry).join('');
    if (_completedHasMore) {
      list.insertAdjacentHTML('beforeend', `
        <button type="button" class="memory-toolbar-btn tasks-activity-load-more" id="tasks-completed-load-more" style="width:100%;justify-content:center;margin-top:6px;">
          Load more
        </button>
      `);
      list.querySelector('#tasks-completed-load-more')?.addEventListener('click', () => {
        _completedLimit = Math.min(200, _completedLimit + 40);
        _renderCompletedView();
      });
    }
    _wireCompletedPreviewRows(list);
  } catch (e) {
    if (list) list.innerHTML = `<div style="opacity:0.5;padding:12px;">Failed to load completed tasks: ${_escHtml(e.message || String(e))}</div>`;
  }
}

// ---- Activity view (assistant session log) ----

async function _renderActivityView() {
  const modal = document.getElementById('tasks-modal');
  const body = modal?.querySelector('.modal-body');
  if (!body) return;
  body.innerHTML = `
    <div class="admin-card tasks-activity-card" style="flex:1;display:flex;flex-direction:column;overflow:hidden;min-height:0;">
      <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;">
        <h2 style="margin:0;padding:0;line-height:1;">Activity</h2>
        <button class="memory-toolbar-btn" id="tasks-activity-refresh" title="Refresh" style="margin-left:auto;"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;"><path d="M1 4v6h6"/><path d="M23 20v-6h-6"/><path d="M20.49 9A9 9 0 0 0 5.64 5.64L1 10m22 4l-4.64 4.36A9 9 0 0 1 3.51 15"/></svg></button>
      </div>
      <p class="memory-desc">Recent task runs across all scheduled tasks.</p>
      <div style="display:flex;align-items:center;gap:6px;margin:6px 0 8px;">
        <input type="text" id="tasks-activity-search" placeholder="Filter activity…" class="memory-search-input" style="flex:1;" />
      </div>
      <div class="tasks-activity-filters" id="tasks-activity-chips" style="display:flex;gap:5px;margin-bottom:8px;flex-wrap:wrap;"></div>
      <div id="tasks-activity-list" class="memory-list tasks-activity-list" style="flex:1;overflow:auto;font-size:13px;min-height:0;"></div>
    </div>
  `;

  document.getElementById('tasks-activity-refresh').addEventListener('click', _renderActivityView);

  // Solo filter: clicking a chip shows ONLY that group (a category, or
  // Errors). Clicking the active chip again clears the filter (show all).
  // At most one chip is active at a time. _solo holds the active key, or null.
  let _afQuery = '';
  let _solo = null;  // 'cat:<Category>' | 'status:error' | null

  const _entryCat = (e) => _categoryLabel(e.taskName);
  const _entryStatus = (e) =>
    (e.status === 'success' || _classifyResult(e.result) === 'ok') ? 'ok'
    : (e.status === 'error' || e.status === 'failed' || _classifyResult(e.result) === 'error') ? 'error' : 'info';
  const _isNotification = (e) => e.output_target === 'notification';

  const _matchesSolo = (e) => {
    // Notification rows are intentionally hidden from the default "All" view —
    // they're surfaced via the dedicated "notifications" chip so the noisy
    // alert stream doesn't drown the rest of the activity.
    if (!_solo) return !_isNotification(e);
    if (_solo === 'notifications') return _isNotification(e);
    if (_solo.startsWith('cat:')) return _entryCat(e) === _solo.slice(4);
    if (_solo === 'status:error') return _entryStatus(e) === 'error';
    return true;
  };

  const _applyFilter = () => {
    const list = document.getElementById('tasks-activity-list');
    if (!list) return;
    const q = _afQuery.trim().toLowerCase();
    const filtered = _activityEntries.filter(e => {
      if (!_matchesSolo(e)) return false;
      if (q && !(`${e.taskName} ${e.result}`.toLowerCase().includes(q))) return false;
      return true;
    });
    if (filtered.length === 0) {
      list.innerHTML = '<div style="opacity:0.5;padding:12px;">No matching activity.</div>';
      return;
    }
    list.innerHTML = _stackActivityEntries(filtered).map(_renderActivityEntry).join('');
    if (_activityHasMore && !q) {
      list.insertAdjacentHTML('beforeend', `
        <button type="button" class="memory-toolbar-btn tasks-activity-load-more" id="tasks-activity-load-more" style="width:100%;justify-content:center;margin-top:6px;">
          Load more
        </button>
      `);
      list.querySelector('#tasks-activity-load-more')?.addEventListener('click', () => {
        _activityLimit = Math.min(200, _activityLimit + 40);
        _renderActivityView();
      });
    }
    _wireActivityRows(list);
  };

  const _buildChips = () => {
    const chipBar = document.getElementById('tasks-activity-chips');
    if (!chipBar) return;
    // Distinct categories present (excluding notifications — those have their
    // own chip and are hidden from the default view).
    const cats = [];
    for (const e of _activityEntries) {
      if (_isNotification(e)) continue;
      const c = _entryCat(e);
      if (!cats.includes(c)) cats.push(c);
    }
    const hasErrors = _activityEntries.some(e => !_isNotification(e) && _entryStatus(e) === 'error');
    // Count notifications that would actually display under the chip — applies
    // the active search query so the badge matches what you'd see, not a
    // misleading total.
    const _q = _afQuery.trim().toLowerCase();
    const notifCount = _activityEntries.filter(e =>
      _isNotification(e) && (!_q || `${e.taskName} ${e.result}`.toLowerCase().includes(_q))
    ).length;
    // Active chip is highlighted; when one is soloed the rest dim ('off').
    // Library-style .memory-cat-chip, with an "all" chip; the active one
    // highlights. Solo-select: clicking shows only that group.
    const cls = (active) => 'memory-cat-chip' + (active ? ' active' : '');
    let html = `<button class="${cls(!_solo)}" data-key="">all</button>`;
    html += cats.map(c =>
      `<button class="${cls(_solo === 'cat:' + c)}" data-key="cat:${c}">${_escHtml(c)}</button>`
    ).join('');
    if (hasErrors) {
      html += `<button class="${cls(_solo === 'status:error')}" data-key="status:error">errors</button>`;
    }
    if (notifCount) {
      html += `<button class="${cls(_solo === 'notifications')}" data-key="notifications">notifications <span style="opacity:0.6;font-weight:normal;">${notifCount}</span></button>`;
    }
    chipBar.innerHTML = html;
    chipBar.querySelectorAll('.memory-cat-chip').forEach(chip => {
      chip.addEventListener('click', () => {
        const key = chip.dataset.key;
        _solo = key ? (_solo === key ? null : key) : null;  // "all" or re-click clears
        _buildChips();
        _applyFilter();
      });
    });
  };

  const searchEl = document.getElementById('tasks-activity-search');
  if (searchEl) searchEl.addEventListener('input', () => { _afQuery = searchEl.value; _buildChips(); _applyFilter(); });

  const _actList = document.getElementById('tasks-activity-list');
  if (_activityEntries.length) {
    _buildChips();
    _applyFilter();
  } else if (_actList) {
    _actList.appendChild(spinnerModule.createLoadingRow('Loading…'));
  }

  try {
    const res = await fetch(`${API_BASE}/api/tasks/runs/recent?limit=${_activityLimit}&max_result_chars=6000`, { credentials: 'same-origin' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const runs = data.runs || [];
    _activityHasMore = !!data.has_more && _activityLimit < 200;
    const list = document.getElementById('tasks-activity-list');
    if (!list) return;
    if (runs.length === 0) {
      list.innerHTML = '<div style="opacity:0.5;padding:12px;">No activity yet. Scheduled tasks will log here once they run.</div>';
      return;
    }
    _activityEntries = runs.map(_runToActivityEntry);
    _syncCompletedTabCount(_activityEntries.filter(_isChatResultRun).length);
    _buildChips();
    _applyFilter();
  } catch (e) {
    const list = document.getElementById('tasks-activity-list');
    if (list) list.innerHTML = `<div style="opacity:0.5;padding:12px;">Failed to load activity: ${_escHtml(e.message || String(e))}</div>`;
  }
}

let _activityEntries = [];
let _activityLimit = 40;
let _activityHasMore = false;
let _completedLimit = 40;
let _completedHasMore = false;
let _completedFallbackToTasksOnce = false;

function _syncCompletedTabCount(count) {
  const el = document.getElementById('tasks-completed-tab-count');
  if (el) el.textContent = String(count || 0);
}

function _stackActivityEntries(entries) {
  const out = [];
  const byKey = new Map();
  const maxStack = 8;
  const hourBucket = (ts) => {
    const d = ts ? new Date(ts) : null;
    if (!d || Number.isNaN(d.getTime())) return '';
    d.setMinutes(0, 0, 0);
    return d.toISOString();
  };
  const normalizeResult = (entry) => {
    const text = (entry.result || '').trim();
    if (/^Email\b/i.test(entry.taskName || '')) {
      if (/^skipped\s*[—-]/i.test(text) || /\bNo recent emails\b/i.test(text)) {
        return text.replace(/\d+/g, '#');
      }
      return '__email_run__';
    }
    return text;
  };
  for (const entry of entries) {
    const key = [
      entry.taskId || '',
      entry.taskName || '',
      entry.kind || '',
      entry.status || '',
      entry.output_target || '',
      normalizeResult(entry),
      /^Email\b/i.test(entry.taskName || '') ? hourBucket(entry.ts) : '',
    ].join('\u0001');
    const existing = byKey.get(key);
    if (
      existing
      && entry.status !== 'running'
      && entry.status !== 'queued'
      && (existing.repeatCount || 1) < maxStack
    ) {
      existing.repeatCount = (existing.repeatCount || 1) + 1;
      continue;
    }
    const stacked = { ...entry, repeatCount: 1, sourceIdx: _activityEntries.indexOf(entry) };
    byKey.set(key, stacked);
    out.push(stacked);
  }
  return out;
}

// "5s" / "1m 23s" / "2h 14m" — same compact ladder the activity timestamps use.
function _fmtElapsed(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (m < 60) return m + 'm ' + (s % 60) + 's';
  const h = Math.floor(m / 60);
  return h + 'h ' + (m % 60) + 'm';
}

// Single 1-second interval ticks all running rows' elapsed counters.
// Started lazily when a running row appears, cleared when none remain.
let _activityTimerInterval = null;
function _startActivityTimers(root) {
  // Tick once immediately so the freshly-rendered row jumps to the right
  // value before the interval fires.
  _tickActivityTimers(root || document);
  if (_activityTimerInterval) return;
  _activityTimerInterval = setInterval(() => {
    if (!_tickActivityTimers(document)) {
      // No live rows anymore — stop the interval to avoid burning a tick.
      clearInterval(_activityTimerInterval);
      _activityTimerInterval = null;
    }
  }, 1000);
}
function _tickActivityTimers(root) {
  const els = (root || document).querySelectorAll('.task-log-running-elapsed[data-since]');
  if (!els.length) return false;
  const now = Date.now();
  els.forEach(el => {
    const since = parseInt(el.dataset.since, 10);
    if (since) el.textContent = _fmtElapsed(now - since);
  });
  return true;
}

// Wire row interactions: expand toggle + "Open in chat".
function _wireActivityRows(list) {
  // Replace the [data-spin-here] placeholders in running/queued rows with the
  // app's whirlpool spinner element (createElement, with a stop hook so the
  // poll's next render clears them cleanly).
  list.querySelectorAll('[data-spin-here]').forEach(slot => {
    try {
      const wp = spinnerModule.createWhirlpool(12);
      // Right-side placement (next to the "Running" label) — small left
      // margin to separate from the text, no right margin so the spinner
      // sits flush with the row's right edge.
      wp.element.style.cssText = 'display:inline-flex;width:12px;height:12px;margin:0 0 0 6px;vertical-align:middle;';
      slot.replaceWith(wp.element);
    } catch (_) {
      slot.textContent = '…';
    }
  });
  // Kick the live elapsed-timer interval (running rows only — queued has no
  // counter). No-op when there's nothing to tick.
  _startActivityTimers(list);
  list.querySelectorAll('.task-log-row').forEach(row => {
    const toggleRow = () => {
      const open = !row.classList.contains('expanded');
      row.classList.toggle('expanded', open);
      if (open) {
        bindExpandedCardDismiss(row, () => {
          unbindExpandedCardDismiss(row);
          row.classList.remove('expanded');
        }, 'expanded');
      } else {
        unbindExpandedCardDismiss(row);
      }
    };
    // Click anywhere on the row to toggle expand.
    // Buttons inside still get their own handlers via stopPropagation.
    if (!row.classList.contains('is-skipped')) {
      row.addEventListener('click', toggleRow);
    }
    row.querySelector('.task-log-row-toggle')?.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleRow();
    });
    row.querySelector('.task-log-open-chat')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const idx = parseInt(row.dataset.entryIdx, 10);
      const entry = _activityEntries[idx];
      if (entry) _openResultInChat(entry);
    });
    row.querySelector('.task-log-open-report')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const idx = parseInt(row.dataset.entryIdx, 10);
      const entry = _activityEntries[idx];
      if (entry?.researchId) window.open(`${API_BASE}/api/research/report/${encodeURIComponent(entry.researchId)}`, '_blank');
    });
    row.querySelector('.task-log-force-run')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const idx = parseInt(row.dataset.entryIdx, 10);
      const entry = _activityEntries[idx];
      if (entry?.taskId) _doRunNow(entry.taskId, true);
    });
    row.querySelector('.task-log-stop')?.addEventListener('click', async (e) => {
      e.stopPropagation();
      const idx = parseInt(row.dataset.entryIdx, 10);
      const entry = _activityEntries[idx];
      if (!entry?.taskId) return;
      try {
        await _stopTask(entry.taskId);
        uiModule.showToast('Task stopped');
        _renderActivityView();
      } catch (err) {
        uiModule.showError(err.message || 'Failed to stop task');
      }
    });
    row.querySelector('.task-log-run-again')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const idx = parseInt(row.dataset.entryIdx, 10);
      const entry = _activityEntries[idx];
      if (entry?.taskId) _doRunNow(entry.taskId);
    });
    row.querySelector('.task-log-copy')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const idx = parseInt(row.dataset.entryIdx, 10);
      const entry = _activityEntries[idx];
      if (!entry) return;
      const txt = `${entry.taskName || ''}\n${entry.result || ''}`.trim();
      try {
        uiModule.copyToClipboard(txt);
        uiModule.showToast('Log copied');
      } catch (_) { uiModule.showError('Copy failed'); }
    });
    row.querySelector('.task-log-clear-cache')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const idx = parseInt(row.dataset.entryIdx, 10);
      const entry = _activityEntries[idx];
      if (entry?.taskId) _doClearTaskCache(entry.taskId, _taskClearCacheLabel(entry));
    });
  });
}

function _renderCompletedPreviewEntry(entry) {
  const entryIdx = _activityEntries.indexOf(entry);
  const tsLabel = _relativeTime(entry.ts);
  const tsAbs = entry.ts ? new Date(entry.ts).toLocaleString() : '';
  const modelTag = entry.model
    ? `<span class="doclib-chat-msg-model">${_escHtml(entry.model.split('/').pop())}</span>`
    : '';
  const raw = (entry.result || '').trim();
  const truncated = raw.length > 1400 ? raw.slice(0, 1400) + '…' : raw;
  const cleaned = truncated
    .replace(/<think>[\s\S]*?<\/think>/g, '')
    .replace(/<think>[\s\S]*$/, '')
    .trim();
  let body;
  try {
    body = markdownModule.withImagesAsLinks(entry.imagesAsLinks, () => markdownModule.mdToHtml(cleaned));
  } catch {
    body = _escHtml(cleaned);
  }
  const title = _escHtml(entry.taskName || 'Task');
  const time = `<span class="task-log-time" title="${_escHtml(tsAbs)}">${_escHtml(tsLabel)}</span>`;
  const reportButton = entry.researchId
    ? `<button class="doclib-chat-open-btn task-completed-report-btn" type="button" title="Open the visual research report">
            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
            Visual Report
          </button>`
    : '';
  return `
    <div class="memory-item doclib-chat-row task-completed-preview-row" data-entry-idx="${entryIdx}">
      <div class="doclib-chat-header task-completed-preview-head">
        <span class="task-log-task-icon">${_taskIcon({ action: entry.action, task_type: entry.kind })}</span>
        <span class="task-log-name">${title}</span>${_taskAiMark(entry)}
        <span style="flex:1"></span>
        ${time}
      </div>
      <div class="doclib-chat-preview task-completed-chat-preview" style="display:block;">
        <div class="doclib-chat-preview-messages">
          <div class="doclib-chat-bubble-row assistant">
            <div class="doclib-chat-bubble">
              ${modelTag}
              <div class="doclib-chat-bubble-body">${body}</div>
            </div>
          </div>
        </div>
        <div class="doclib-chat-preview-actions">
          ${reportButton}
          <button class="doclib-chat-copy-btn task-completed-copy-btn" type="button">
            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
            Copy
          </button>
          <button class="doclib-chat-open-btn task-completed-open-chat" type="button">
            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 5l7 7-7 7"/></svg>
            Open chat
          </button>
        </div>
      </div>
    </div>
  `;
}

function _wireCompletedPreviewRows(list) {
  list.querySelectorAll('.task-completed-report-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const row = btn.closest('.task-completed-preview-row');
      const idx = parseInt(row?.dataset.entryIdx || '-1', 10);
      const entry = _activityEntries[idx];
      if (entry?.researchId) {
        window.open(`${API_BASE}/api/research/report/${encodeURIComponent(entry.researchId)}`, '_blank');
      }
    });
  });
  list.querySelectorAll('.task-completed-open-chat').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const row = btn.closest('.task-completed-preview-row');
      const idx = parseInt(row?.dataset.entryIdx || '-1', 10);
      const entry = _activityEntries[idx];
      if (entry) _openResultInChat(entry);
    });
  });
  list.querySelectorAll('.task-completed-copy-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const row = btn.closest('.task-completed-preview-row');
      const idx = parseInt(row?.dataset.entryIdx || '-1', 10);
      const entry = _activityEntries[idx];
      if (!entry) return;
      try {
        uiModule.copyToClipboard((entry.result || '').trim());
        uiModule.showToast('Output copied');
      } catch (_) {
        uiModule.showError('Copy failed');
      }
    });
  });
}

// Open a task run's result in a fresh chat session so it's comfortable
// to read full-width and the user can ask follow-ups.
async function _openResultInChat(entry) {
  try {
    // Pick an endpoint/model. Prefer the model the task actually ran on
    // (if it's currently reachable), else fall back to the first online
    // endpoint. The user can switch models in the chat anyway.
    let url = '', model = '', epId = '';
    const items = (() => {
      try { return (window.modelsModule && window.modelsModule.getCachedItems) ? window.modelsModule.getCachedItems() : []; }
      catch { return []; }
    })();
    if (entry.model) {
      // Find an online endpoint that serves the task's model.
      const match = items.find(it => !it.offline && (it.models || []).includes(entry.model));
      if (match) { url = match.url; model = entry.model; epId = match.endpoint_id || ''; }
      else if (entry.endpointUrl) {
        // Endpoint known but not in the live list (e.g. cookbook model
        // not currently served) — try it anyway with skip_validation.
        url = entry.endpointUrl; model = entry.model;
      }
    }
    if (!url) {
      try {
        const dcRes = await fetch(`${API_BASE}/api/default-chat`, { credentials: 'same-origin' });
        const dc = dcRes.ok ? await dcRes.json() : {};
        url = dc.endpoint_url || '';
        model = dc.model || model || '';
        epId = dc.endpoint_id || '';
      } catch (_) {}
    }
    if (!url) {
      // Skip embedding/tts/whisper/moderation/image models — they can't chat,
      // and an endpoint may list one first (e.g. text-embedding-ada-002).
      const _isChatModel = (m) => {
        const l = (m || '').toLowerCase();
        return !!l && !['text-embedding', 'embedding', 'tts-', 'whisper', 'text-moderation', 'moderation-', 'dall-e', 'rerank'].some(p => l.includes(p));
      };
      const online = items.find(it => !it.offline && (it.models || []).some(_isChatModel))
        || items.find(it => !it.offline && (it.models || []).length);
      if (online) {
        url = online.url;
        model = (online.models || []).find(_isChatModel) || (online.models || [])[0];
        epId = online.endpoint_id || '';
      }
    }

    const fd = new FormData();
    fd.append('name', `Task: ${entry.taskName}`.slice(0, 60));
    fd.append('skip_validation', 'true');
    if (url) fd.append('endpoint_url', url);
    if (model) fd.append('model', model);
    if (epId) fd.append('endpoint_id', epId);
    const res = await fetch(`${API_BASE}/api/session`, { method: 'POST', credentials: 'same-origin', body: fd });
    if (!res.ok) { uiModule.showToast(`Couldn't create chat (HTTP ${res.status})`); return; }
    const sess = await res.json();
    const sid = sess.id || sess.session_id;
    if (!sid) { uiModule.showToast('Chat created but no session id returned'); return; }

    // Seed the conversation: a framing user line + the result as assistant.
    await fetch(`${API_BASE}/api/session/${sid}/inject_messages`, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ messages: [
        { role: 'user', content: `Here is the latest run of my scheduled task "${entry.taskName}". Let's review it.` },
        { role: 'assistant', content: entry.result || '(no output)' },
      ] }),
    });

    closeTasks();
    if (window.sessionModule) {
      if (window.sessionModule.loadSessions) await window.sessionModule.loadSessions();
      if (window.sessionModule.selectSession) window.sessionModule.selectSession(sid);
    }
  } catch (e) {
    uiModule.showToast(`Open in chat failed: ${e.message || e}`);
  }
}

function _classifyResult(text) {
  const t = (text || '').toLowerCase();
  if (/\b(error|failed|failure|exception|traceback|could not|couldn't)\b/.test(t)) return 'error';
  if (/\b(done|completed|success|ok|finished)\b/.test(t)) return 'ok';
  return 'info';
}

// Category → fixed hue. Anything that doesn't match a keyword gets a stable
// hue derived from the task name's hash, so a recurring custom task keeps
// the same color from one run to the next.
const _CATEGORY_HUES = [
  { hue: 210, kw: /\b(email|inbox|mail|smtp|imap|reply|summary|spam|urgency)\b/i },     // blue   — email
  { hue: 280, kw: /\b(research|web ?search|deep[-_ ]research|sources?|investigate)\b/i },// purple — research
  { hue:  35, kw: /\b(cookbook|model[-_ ]?(serve|download)|hf|huggingface|vllm|llama|ollama)\b/i }, // amber — cookbook
  { hue: 150, kw: /\b(calendar|event|meeting|appointment|schedule)\b/i },                // green  — calendar
  { hue: 330, kw: /\b(reminder|note|notify|alert)\b/i },                                 // pink   — reminders
  { hue:  10, kw: /\b(check[-_ ]?in|morning|evening|daily|standup)\b/i },                // red    — check-ins
  { hue: 190, kw: /\b(memory|memories|remember|recall)\b/i },                            // teal   — memory
];

function _hashHue(s) {
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0;
  return Math.abs(h) % 360;
}

function _categoryHue(taskName, kind) {
  if (kind === 'you') return 220;          // user message — neutral blue-grey
  const t = (taskName || '').toLowerCase();
  for (const c of _CATEGORY_HUES) {
    if (c.kw.test(t)) return c.hue;
  }
  return _hashHue(t || 'task');
}

// Coarse category label for the activity filter chips. Mirrors the
// hue keyword groups so the chip color matches the row stripe.
const _CATEGORY_LABELS = [
  { label: 'email',     kw: /\b(email|inbox|mail|smtp|imap|reply|spam|urgency)\b/i },
  { label: 'research',  kw: /\b(research|web ?search|deep[-_ ]research|sources?|investigate)\b/i },
  { label: 'cookbook',  kw: /\b(cookbook|model[-_ ]?(serve|download)|hf|huggingface|vllm|llama|ollama)\b/i },
  { label: 'calendar',  kw: /\b(calendar|event|meeting|appointment|schedule)\b/i },
  { label: 'reminders', kw: /\b(reminder|note|notify|alert)\b/i },
  { label: 'check-in',  kw: /\b(check[-_ ]?in|morning|evening|daily|standup)\b/i },
  { label: 'memory',    kw: /\b(memory|memories|remember|recall)\b/i },
];
function _categoryLabel(taskName) {
  const t = (taskName || '').toLowerCase();
  for (const c of _CATEGORY_LABELS) if (c.kw.test(t)) return c.label;
  return 'other';
}

function _renderActivityEntry(entry, opts = {}) {
  // Canonical index into _activityEntries (map() passes the FILTERED
  // index, which would be wrong) — used by the Open-in-chat handler.
  const entryIdx = Number.isInteger(entry.sourceIdx) ? entry.sourceIdx : _activityEntries.indexOf(entry);
  const repeatBadge = entry.repeatCount > 1
    ? `<span class="task-log-repeat" title="${entry.repeatCount} similar activity rows">+${entry.repeatCount - 1} repeats</span>`
    : '';
  const tsLabel = _relativeTime(entry.ts);
  const tsAbs = entry.ts ? new Date(entry.ts).toLocaleString() : '';
  // Prefer the run's own status (queued / running / success / error / skipped)
  // over heuristic text classification. Fall back to text-scan for older
  // rows where entry.status is missing.
  let status;
  if (entry.status === 'queued' || entry.status === 'running' || entry.status === 'skipped' || entry.status === 'aborted') {
    status = entry.status;
  } else if (entry.status === 'error' || entry.status === 'failed') {
    status = 'error';
  } else if (entry.status === 'success') {
    status = 'ok';
  } else {
    status = _classifyResult(entry.result);
  }
  const statusDot = `<span class="task-log-status task-log-status-${status}" title="${status}"></span>`;
  const failedTag = status === 'error'
    ? '<span class="task-log-failed-tag">(failed)</span>'
    : '';
  // Render the result through markdown so code blocks, lists, links look right.
  let resultHtml;
  const _isRunning = entry.status === 'running' || entry.status === 'queued';
  // Skipped (noop) rows: render as a slim, dimmed one-liner — no body, no
  // actions, just `· name · skipped — reason · time`. CSS via .is-skipped.
  const _isSkipped = entry.status === 'skipped';
  if (_isRunning && !(entry.result || '').trim()) {
    resultHtml = '';
  } else {
    try {
      resultHtml = markdownModule.withImagesAsLinks(entry.imagesAsLinks,
        () => markdownModule.processWithThinking(markdownModule.squashOutsideCode(entry.result || '')));
    } catch {
      resultHtml = `<pre style="white-space:pre-wrap;word-break:break-word;">${_escHtml(entry.result || '')}</pre>`;
    }
  }
  // Bracketed prefixes like "[Default] No recent emails" — the fan-out across
  // accounts joins per-account results. Style them as compact accent tags so
  // the activity row reads as "<tag> message" instead of a wall of brackets.
  // Skip <pre>/<code> blocks: bash output / tracebacks / numbered lists often
  // contain "\n[N] ..." sequences that the prefix regex would otherwise mangle.
  {
    const tagRe = /(^|<p>|<br\s*\/?>|\n)\[([^\]\n<>]{1,40})\]\s*/g;
    const replaceTags = (s) => s.replace(tagRe, '$1<span class="task-log-account-tag">$2</span> ');
    // Split on whole <pre>...</pre> blocks (greedy match per block); only
    // transform the outside-of-pre segments. Then do the same for any stray
    // inline <code>...</code> spans inside the surviving outside text.
    const parts = resultHtml.split(/(<pre[\s\S]*?<\/pre>)/i);
    resultHtml = parts.map((seg, i) => {
      if (i % 2 === 1) return seg;  // odd indices = the <pre>…</pre> chunks, leave intact
      const codeParts = seg.split(/(<code[\s\S]*?<\/code>)/i);
      return codeParts.map((cs, j) => j % 2 === 1 ? cs : replaceTags(cs)).join('');
    }).join('');
  }
  const lineCount = (entry.result || '').split('\n').length;
  const long = (entry.result || '').length > 600 || lineCount > 8;
  const promptHtml = entry.prompt
    ? `<details class="task-log-prompt"><summary>Prompt</summary><pre>${_escHtml(entry.prompt)}</pre></details>`
    : '';
  const hue = status === 'error' ? 0 : _categoryHue(entry.taskName, entry.kind);
  const rowStatusClass = ` task-log-row-${status}`;
  // CSS vars feed the colored title + accent stripe.
  const styleVars = `--cat-hue:${hue};`;
  const _runningPlaceholder = /^(Starting…|Starting\.\.\.|_Running…_|_Running\.\.\._|_Queued\b)/i.test((entry.result || '').trim());
  const hasResult = !!(entry.result && entry.result.trim() && entry.status !== 'running' && entry.status !== 'queued');
  const hasRunningProgress = !!(entry.result && entry.result.trim() && !_runningPlaceholder && (entry.status === 'running' || entry.status === 'queued'));
  // "Open in chat" only makes sense for runs whose result is a real assistant
  // message (Prompt / Research tasks). Action/event runs are just log lines
  // (e.g. "No recent emails", "Tidied N memories") — for those, replace the
  // button with "Copy log" so you can grab the text without spawning a chat
  // with nothing useful in it.
  const _isChatWorthy = entry.kind === 'llm' || entry.kind === 'research';
  let actionBtn = '';
  if (hasResult && _isChatWorthy) {
    actionBtn = `<button class="task-log-open-chat" type="button" title="Open this result in a chat to read full-width + ask follow-ups">
         <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
         Open in chat
       </button>`;
    if (entry.kind === 'research' && entry.researchId) {
      actionBtn += `<button class="task-log-open-report" type="button" title="Open the visual research report">
         <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M21 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5"/></svg>
         Visual report
       </button>`;
    }
  } else if (hasResult) {
    actionBtn = `<button class="task-log-copy" type="button" title="Copy this log entry">
         <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
         Copy log
       </button>`;
  }
  const clearLabel = _taskClearCacheLabel(entry);
  if (hasResult && clearLabel && entry.taskId) {
    actionBtn += `<button class="task-log-clear-cache" type="button" title="Clear cached ${_escHtml(clearLabel)} for this task">
         <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v5"/><path d="M14 11v5"/></svg>
         Clear cache
       </button>`;
  }
  if (hasResult && entry.taskId) {
    actionBtn += `<button class="task-log-run-again" type="button" title="Run this task again">
         <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
       Run again
       </button>`;
  }
  // Keep the bypass action in the same visible action strip as the other
  // task controls. It is specifically for queued runs waiting on the model
  // idle gate; completed rows retain the normal "Run again" action.
  const waitingForIdle = /waiting\s+for\s+.*?to\s+be\s+idle/i.test(String(entry.result || ''));
  if (entry.taskId && (_isRunning && entry.status === 'queued' || waitingForIdle)) {
      actionBtn += `<button class="task-log-run-again task-log-force-run task-log-force-run-action" type="button" title="Run anyway, even while Odysseus is busy">
         <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
         Run anyway
       </button>`;
  }
  // Running rows replace the relative-time on the right with "Running NN" + a
  // live whirlpool spinner. Queued shows "Queued" the same way (no timer —
  // hasn't actually started yet). The elapsed counter ticks every second via
  // `_startActivityTimers` after the row is in the DOM.
  let rightHtml;
  if (_isRunning) {
    const isQueued = entry.status === 'queued';
    // Initial elapsed for the first paint; the 1s interval below keeps it live.
    const startMs = entry.ts ? new Date(entry.ts).getTime() : Date.now();
    const stale = !isQueued && (Date.now() - startMs) > 30 * 60 * 1000;
    const label = isQueued ? 'Queued' : stale ? 'Still running' : 'Running';
    const elapsedInit = isQueued ? '' : `<span class="task-log-running-elapsed" data-since="${startMs}">${_fmtElapsed(Date.now() - startMs)}</span>`;
    const stopBtn = entry.taskId ? `<button class="task-log-stop" type="button" title="Stop this task"><svg width="9" height="9" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="1"/></svg></button>` : '';
    rightHtml = `<span class="task-log-running-inline"><span class="task-log-running-label">${label}</span>${elapsedInit}<span data-spin-here="1"></span>${stopBtn}</span>`;
  } else {
    rightHtml = `<span class="task-log-time" title="${_escHtml(tsAbs)}">${_escHtml(tsLabel)}</span>`;
  }

  // Slim variant for skipped (noop) rows — single line, no body, no actions,
  // dimmed. The reason (entry.result, e.g. "no pings due") sits inline so
  // users can see *why* the row was skipped without expanding anything.
  if (_isSkipped) {
    const reason = (entry.result || '').trim();
    return `
      <div class="task-log-row is-skipped${rowStatusClass}" data-kind="${_escHtml(entry.kind)}" data-entry-idx="${entryIdx}" style="${styleVars}">
        <div class="task-log-row-head">
          ${statusDot}
          <span class="task-log-task-icon">${_taskIcon({ action: entry.action, task_type: entry.kind })}</span>
          <span class="task-log-name">${_escHtml(entry.taskName)}</span>${_taskAiMark(entry)}
          ${repeatBadge}
          <span class="task-log-skipped-reason">skipped${reason ? ' — ' + _escHtml(reason) : ''}</span>
          <span class="task-log-time" title="${_escHtml(tsAbs)}">${_escHtml(tsLabel)}</span>
        </div>
      </div>
    `;
  }
  return `
    <div class="task-log-row${rowStatusClass}${long ? ' is-long' : ''}${_isRunning ? ' is-running' : ''}${opts.expanded ? ' expanded' : ''}" data-kind="${_escHtml(entry.kind)}" data-entry-idx="${entryIdx}" style="${styleVars}">
      <div class="task-log-row-head">
        ${statusDot}
        <span class="task-log-task-icon">${_taskIcon({ action: entry.action, task_type: entry.kind })}</span>
        <span class="task-log-name">${_escHtml(entry.taskName)}</span>${failedTag}${_taskAiMark(entry)}
        ${repeatBadge}
        <span style="flex:1"></span>
        ${rightHtml}
      </div>
      ${(_isRunning && !hasRunningProgress) ? '' : `<div class="task-log-row-body">${resultHtml}</div>`}
      ${promptHtml}
      <div class="task-log-row-actions">
        ${long ? '<button class="task-log-row-toggle" type="button">Show more</button>' : '<span></span>'}
        ${actionBtn}
      </div>
    </div>
  `;
}

// ---- Main view ----

// Tasks list view state — search query + active category tag + select mode.
let _taskSearch = '';
let _taskFilter = null;
let _taskStatusFilter = null;
let _activeTaskGroup = null;
let _taskSort = 'recent';
let _taskSelectMode = false;
const _taskSelected = new Set();

async function _aiDraftTask(inputEl, btnEl) {
  const desc = (inputEl.value || '').trim();
  if (!desc) { inputEl.focus(); return; }
  const origHtml = btnEl.innerHTML;
  btnEl.disabled = true;
  btnEl.classList.add('spinning');
  btnEl.textContent = '';
  // Match the Tidy buttons' silent whirlpool spinner.
  const _sp = spinnerModule.create('', 'clean', 'whirlpool');
  const _spEl = _sp.createElement();
  _spEl.style.position = 'relative';
  _spEl.style.top = '1px';
  btnEl.appendChild(_spEl);
  _sp.start();
  try {
    const res = await fetch(`${API_BASE}/api/tasks/parse`, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ description: desc }),
    });
    const data = await res.json();
    if (!data.success || !data.draft) {
      if (uiModule) uiModule.showError(data.message || 'Could not draft task');
      return;
    }
    const draft = data.draft;
    // The AI returns LOCAL time and day. Attach the browser's time zone for
    // recurring schedules so _showForm displays both directly without a UTC
    // round-trip (avoiding midnight day shifts or DST drift).
    if (draft.schedule !== 'once' && draft.schedule !== 'cron' && !draft.timezone) {
      draft.timezone = _browserZone();
    } else if (draft.scheduled_time && !draft.timezone) {
      try { draft.scheduled_time = _localTimeToUtc(draft.scheduled_time); } catch (_) {}
    }
    // Pass the draft as a synthetic "existing" (no id) → form pre-fills every
    // field but still creates via POST on save.
    _showForm(draft, draft.task_type, draft.trigger_type || 'schedule');
  } catch (e) {
    if (uiModule) uiModule.showError('AI draft failed: ' + (e.message || e));
  } finally {
    try { _sp.stop(); } catch (_) {}
    btnEl.classList.remove('spinning');
    btnEl.disabled = false;
    btnEl.innerHTML = origHtml;
  }
}

const _TASK_SORT_ICONS = {
  recent: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"></circle><polyline points="12 7 12 12 15 14"></polyline></svg>',
  name: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h16M4 12h10M4 18h6"></path></svg>',
  status: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h16M4 12h10M4 18h4"></path></svg>',
};

function _enhanceTaskSortSelect(select) {
  if (!select || select.dataset.enhanced === 'true') return;
  select.dataset.enhanced = 'true';
  const picker = document.createElement('div');
  picker.className = 'email-filter-picker library-sort-picker tasks-sort-picker';
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'email-filter-btn library-sort-btn';
  button.setAttribute('aria-haspopup', 'listbox');
  button.setAttribute('aria-expanded', 'false');
  const menu = document.createElement('div');
  menu.className = 'email-filter-menu library-sort-menu';
  menu.setAttribute('role', 'listbox');
  menu.hidden = true;
  const icon = value => _TASK_SORT_ICONS[value] || _TASK_SORT_ICONS.recent;
  const render = () => {
    const selected = select.options[select.selectedIndex] || select.options[0];
    button.innerHTML = `<span class="email-filter-current"><span class="email-filter-icon">${icon(selected?.value)}</span><span class="email-filter-label"></span></span><svg class="email-filter-caret" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>`;
    button.querySelector('.email-filter-label').textContent = selected?.textContent || 'Recent';
    menu.replaceChildren(...Array.from(select.options, option => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'email-filter-item library-sort-item';
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', String(option.value === select.value));
      item.innerHTML = `<span class="email-filter-item-icon">${icon(option.value)}</span><span class="email-filter-item-label"></span>`;
      item.querySelector('.email-filter-item-label').textContent = option.textContent;
      item.addEventListener('click', () => {
        select.value = option.value;
        select.dispatchEvent(new Event('change', { bubbles: true }));
        menu.hidden = true;
        button.setAttribute('aria-expanded', 'false');
        render();
      });
      return item;
    }));
  };
  button.addEventListener('click', () => {
    const open = menu.hidden;
    menu.hidden = !open;
    button.setAttribute('aria-expanded', String(open));
  });
  select.addEventListener('change', render);
  select.parentNode.insertBefore(picker, select);
  picker.append(select, button, menu);
  select.style.display = 'none';
  render();
}

function _renderMainView() {
  const modal = document.getElementById('tasks-modal');
  if (!modal) return;
  const body = modal.querySelector('.modal-body');
  if (!body) return;
  // A rebuilt page starts outside select mode, with the bar hidden.
  _taskSelectMode = false;
  _taskSelected.clear();

  body.innerHTML = `
    <div class="admin-card tasks-gallery" style="flex:1;display:flex;flex-direction:column;overflow:hidden;position:relative;top:0;">
      <div class="tasks-gallery-head">
        <h2 style="margin:0;padding:0;line-height:1;position:relative;top:0;display:inline-flex;align-items:center;gap:6px;"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="color:var(--accent,var(--red));" aria-hidden="true"><rect x="3" y="4" width="18" height="18" rx="2"></rect><line x1="16" y1="2" x2="16" y2="6"></line><line x1="8" y1="2" x2="8" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line><path d="M9 16l2 2 4-4"></path></svg>Tasks <span id="tasks-head-count" class="memory-count" style="font-size:0.6em;opacity:0.6;font-weight:normal"></span></h2>
        <div class="tasks-gallery-head-actions">
          <label class="admin-switch tasks-pause-all-toggle" id="tasks-pause-all-btn" title="Pause every active task" aria-label="Pause every active task">
            <input type="checkbox" id="tasks-pause-all-toggle" aria-label="Pause every active task">
            <span class="admin-slider"></span>
          </label>
          <button class="memory-toolbar-btn tasks-add-btn" id="tasks-add-btn" title="Add task">
            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" style="vertical-align:-1px;margin-right:3px;"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>Add
          </button>
        </div>
      </div>
      <p class="memory-desc">Scheduled prompts and actions, grouped by area. Open a category to see its tasks.</p>
      <div class="intg-gallery-toolbar tasks-gallery-toolbar">
        <label class="intg-search" for="tasks-search">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
          <input type="search" id="tasks-search" placeholder="Search tasks…" autocomplete="off" value="${_esc(_taskSearch)}" />
        </label>
        <div id="tasks-filter-chips" class="intg-filter-row"></div>
      </div>
      <div id="tasks-bulk-bar" class="memory-bulk-bar hidden">
        <label class="memory-bulk-check-all" style="position:relative;top:0px;"><input type="checkbox" id="tasks-select-all" /> All</label>
        <span id="tasks-selected-count">0 Selected</span>
        <button id="tasks-bulk-delete" class="memory-toolbar-btn danger" style="position:relative;top:-2px;" disabled><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>Delete</button>
        <button id="tasks-bulk-cancel" class="memory-toolbar-btn" title="Cancel (Esc)" style="margin-left:4px;padding:3px 6px;position:relative;top:-2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
      </div>
      <div id="tasks-list" class="tasks-gallery-list"></div>
    </div>
  `;

  const searchEl = document.getElementById('tasks-search');
  if (searchEl) searchEl.addEventListener('input', () => { _taskSearch = searchEl.value; _renderList(); });

  _enableTaskChipDragScroll(document.getElementById('tasks-filter-chips'));

  document.getElementById('tasks-add-btn')?.addEventListener('click', () => _switchTab('new'));
  document.getElementById('tasks-pause-all-toggle')?.addEventListener('change', async () => {
    const input = document.getElementById('tasks-pause-all-toggle');
    if (!input) return;
    const pause = !input.checked;
    input.disabled = true;
    await _doToggleAll(pause);
    // A cancelled confirmation does not rebuild the header, so restore the
    // switch to the actual task state in that case.
    if (document.getElementById('tasks-pause-all-toggle') === input) _syncPauseAllButton();
  });

  document.getElementById('tasks-select-all')?.addEventListener('change', _taskToggleSelectAll);
  document.getElementById('tasks-bulk-cancel')?.addEventListener('click', _taskExitSelect);
  document.getElementById('tasks-bulk-delete')?.addEventListener('click', _taskBulkDelete);

  _renderList();
  _syncPauseAllButton();
  // Lazy-load action descriptions so the list can show them under each
  // action task. Re-render once they arrive (no-op if already cached).
  if (!_builtinActions) {
    _fetchActions().then(() => {
      if (document.getElementById('tasks-list')) _renderList();
    });
  }
}

// ---- Modal ----

let _pendingTaskDraft = null;

export function openTaskDraft(draft = {}) {
  const wasOpen = _open;
  _pendingTaskDraft = { ...(draft || {}) };
  openTasks();
  if (wasOpen) {
    const pending = _pendingTaskDraft;
    _pendingTaskDraft = null;
    requestAnimationFrame(() => {
      if (!document.getElementById('tasks-modal')) return;
      _showForm({ ...pending, id: null }, pending?.task_type || 'llm', pending?.trigger_type || 'schedule');
    });
  }
}

export function openTasks(focusId, opts) {
  startNotificationPolling();
  const o = opts || {};
  const openActivityForFailure = _taskFailurePending && !focusId && o.filter === undefined;
  const openCompletedForNotification = _taskCompletionPending && !focusId && o.filter === undefined;
  _setTaskFailurePending(false);
  _setTaskCompletionPending(false);
  if (_open) {
    // Already open — just focus the requested task / apply filter.
    if (openActivityForFailure) _switchTab('activity');
    else if (openCompletedForNotification) _switchTab('completed');
    if (o.filter !== undefined) { _taskFilter = o.filter; _renderList(); }
    if (focusId) _focusTask(focusId);
    if (o.focusAction !== undefined) {
      const target = _tasks.find(t => t && t.action === o.focusAction);
      if (target) _focusTask(target.id, { expand: true });
      else _pendingFocusAction = o.focusAction;
    }
    return;
  }
  _activeTaskGroup = null;
  if (o.filter !== undefined) _taskFilter = o.filter;
  _pendingFocusTaskId = focusId || null;
  _pendingFocusAction = o.focusAction || null;
  _open = true;
  _tasksCascadeNext = true;
  _viewingRuns = null;
  _outputTargets = null; // refresh available targets
  _builtinActions = null;
  _triggerEvents = null;

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = 'tasks-modal';
  modal.innerHTML = `
    <div class="modal-content tasks-modal-content">
      <div class="modal-header">
        <h4 style="position:relative;top:-2px;"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2 2"/><path d="M5 3L2 6"/><path d="M22 6l-3-3"/></svg>Tasks</h4>
        <span style="flex:1"></span>
        <button class="close-btn" id="tasks-close" aria-label="Close">✖</button>
      </div>
      <div class="memory-tabs tasks-tabs" role="tablist">
        <button class="memory-tab tasks-tab active" data-tab="tasks" role="tab" aria-selected="true">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:5px"><polyline points="9 11 12 14 22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>
          Tasks <span id="tasks-tab-count" class="memory-count" style="font-size:0.8em;opacity:0.6;font-weight:normal;margin-left:4px">0</span>
        </button>
        <button class="memory-tab tasks-tab" data-tab="activity" role="tab" aria-selected="false">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:5px"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>
          Activity
        </button>
        <button class="memory-tab tasks-tab" data-tab="completed" role="tab" aria-selected="false">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:5px"><path d="M20 6 9 17l-5-5"/></svg>
          Completed <span id="tasks-completed-tab-count" class="memory-count" style="font-size:0.8em;opacity:0.6;font-weight:normal;margin-left:4px">0</span>
        </button>
        <button class="memory-tab tasks-tab" data-tab="new" role="tab" aria-selected="false">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:5px"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="16"/><line x1="8" y1="12" x2="16" y2="12"/></svg>
          Add
        </button>
      </div>
      <div id="tasks-permission-note" class="tasks-permission-note" role="status" hidden></div>
      <div class="modal-body" style="display:flex;flex-direction:column;gap:10px;overflow:hidden;"></div>
      <div class="tasks-clock" id="tasks-clock"></div>
    </div>
  `;
  document.body.appendChild(modal);

  // Tab routing
  modal.querySelectorAll('.tasks-tab').forEach(btn => {
    btn.addEventListener('click', () => _switchTab(btn.dataset.tab));
  });

  // Live clock
  function _tickClock() {
    const el = document.getElementById('tasks-clock');
    if (!el) return;
    const now = new Date();
    const day = now.toLocaleDateString([], { weekday: 'long' });
    const date = now.toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' });
    const local = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    el.textContent = `${day}, ${date} · ${local}`;
  }
  _tickClock();
  _clockInterval = setInterval(_tickClock, 1000);

  // Make draggable — shared helper handles drag + L/R dock + (none) fs.
  {
    const content = modal.querySelector('.modal-content');
    const header = modal.querySelector('.modal-header');
    if (content && header) {
      makeWindowDraggable(modal, { content, header });
    }
  }

  // Events
  document.getElementById('tasks-close').addEventListener('click', closeTasks);
  // "Pause all" + "Select" live in the main-view sub-header now (wired in _renderMainView).

  modal.addEventListener('click', (e) => {
    if (uiModule.isTouchInsideModal()) return;
    if (e.target === modal) closeTasks();
  });

  _escHandler = (e) => {
    if (e.key === 'Escape') {
      if (_viewingRuns) {
        _viewingRuns = null;
        _renderMainView();
        return;
      }
      // If we're on the "Add" tab inside the new-task form (preset already
      // picked), step back to the preset picker instead of closing the modal.
      // Detect by: Add tab active + the form's name input is mounted.
      const _modal = document.getElementById('tasks-modal');
      const _addActive = _modal?.querySelector('.tasks-tab.active[data-tab="new"]');
      const _formMounted = _modal?.querySelector('#task-form-name');
      if (_addActive && _formMounted) {
        _showPresetPicker();
        return;
      }
      closeTasks();
    }
  };
  document.addEventListener('keydown', _escHandler);

  // Paint the scaffolding immediately so the modal-enter animation reveals a
  // populated shell (header/search/sort/empty list with a spinner row) instead
  // of an empty modal-body that fills in after the fetch resolves — that delay
  // was visible as a "flicker" right after opening.
  _activeTab = 'tasks';
  _completedFallbackToTasksOnce = false;
  _switchTab(openActivityForFailure ? 'activity' : openCompletedForNotification ? 'completed' : 'tasks');
  _fetchTasks().then(() => {
    // Re-render so the list swaps the Loading row for real cards.
    if (_activeTab === 'completed') _renderCompletedTaskStatusShortcuts();
    else _renderList();
    _syncPauseAllButton();
    if (_pendingFocusTaskId) {
      _focusTask(_pendingFocusTaskId);
      _pendingFocusTaskId = null;
    }
    if (_pendingFocusAction) {
      const target = _tasks.find(t => t && t.action === _pendingFocusAction);
      if (target) _focusTask(target.id, { expand: true });
      _pendingFocusAction = null;
    }
    if (_pendingTaskDraft) {
      const pending = _pendingTaskDraft;
      _pendingTaskDraft = null;
      _showForm({ ...pending, id: null }, pending?.task_type || 'llm', pending?.trigger_type || 'schedule');
      return;
    }
    _runFirstOpenOnboarding();
  });
}

let _pendingFocusTaskId = null;

// Scroll to + briefly highlight a task card by id. Used by the chat
// anchor-link delegate ([Name](#task-<id>)).
function _focusTask(taskId, { expand = false } = {}) {
  if (!taskId) return;
  // Find the task card with this id and scroll-into-view + flash it. Backend
  // task IDs are UUIDs so the unescaped selector is safe in practice; if that
  // changes, swap to `[data-id="${CSS.escape(taskId)}"]`.
  setTimeout(() => {
    const card = document.querySelector(`.task-card[data-id="${taskId}"], [data-id="${taskId}"]`);
    if (!card) return;
    if (expand) {
      const detail = card.querySelector('.task-card-detail');
      if (detail) {
        detail.style.display = '';
        card.classList.add('expanded');
        bindExpandedCardDismiss(card, () => {
          unbindExpandedCardDismiss(card);
          detail.style.display = 'none';
          card.classList.remove('expanded');
        }, 'expanded');
      }
    }
    card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    card.classList.add('task-card-flash');
    setTimeout(() => card.classList.remove('task-card-flash'), 2000);
  }, 150);
}

export function closeTasks() {
  if (!_open) return;
  _open = false;
  _viewingRuns = null;
  const modal = document.getElementById('tasks-modal');
  if (modal) {
    const content = modal.querySelector('.modal-content');
    if (content) {
      content.classList.add('modal-closing');
      content.addEventListener('animationend', () => modal.remove(), { once: true });
      setTimeout(() => { if (modal.parentElement) modal.remove(); }, 250);
    } else {
      modal.remove();
    }
  }
  if (_escHandler) {
    document.removeEventListener('keydown', _escHandler);
    _escHandler = null;
  }
  if (_clockInterval) {
    clearInterval(_clockInterval);
    _clockInterval = null;
  }
  // Detach the form-Esc capture listener if it survived (e.g. user closed the
  // modal from the X / outside-click while the form was open).
  if (window._tasksFormEsc) {
    document.removeEventListener('keydown', window._tasksFormEsc, true);
    window._tasksFormEsc = null;
  }
}

export function isTasksOpen() { return _open; }

// ---- Task run notifications polling ----

let _notifInterval = null;

async function _pollTaskNotifications() {
  try {
    const res = await fetch(`${API_BASE}/api/tasks/notifications`, { credentials: 'same-origin' });
    if (!res.ok) return;
    const data = await res.json();
    const notes = data.notifications || [];
    for (const n of notes) {
      const ok = n.status === 'success';
      if (ok) {
        const completedOpen = _open && document.querySelector('.tasks-tab.active[data-tab="completed"]');
        if (completedOpen) {
          _setTaskCompletionPending(false);
          _renderCompletedView();
        } else {
          _setTaskCompletionPending(true);
        }
      }
      // Tasks with output_target='notification' carry the result text in `body`
      // — show it as a real browser Notification (richer than a toast). Falls
      // back to a toast when permission is denied or unavailable.
      if (ok && n.body) {
        const title = n.task_name || 'Task';
        let fired = false;
        try {
          if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
            new Notification(title, { body: n.body, tag: 'task-' + (n.task_id || title), icon: '/static/favicon.ico' });
            fired = true;
          }
        } catch (_) {}
        if (!fired && uiModule) uiModule.showToast(title + ': ' + n.body.slice(0, 140), { duration: 7000 });
        continue;
      }
      const outcome = ok ? 'finished' : n.status === 'aborted' ? 'interrupted' : 'failed';
      const msg = `Task ${outcome}: ${n.task_name}`;
      if (!uiModule) continue;
      if (ok) uiModule.showToast(msg, { duration: 5000 });
      else {
        _setTaskFailurePending(true);
        uiModule.showError(msg);
        if (_open && document.querySelector('.tasks-tab.active[data-tab="activity"]')) {
          _renderActivityView();
        }
      }
    }
  } catch (e) {
    // Silently ignore — server may be unreachable
  }
}

function startNotificationPolling() {
  if (_notifInterval) return;
  setTimeout(_pollTaskNotifications, 1500);
  _notifInterval = setInterval(_pollTaskNotifications, 30000);
}

const tasksModule = { openTasks, closeTasks, isTasksOpen, startNotificationPolling, };
export default tasksModule;
window.tasksModule = tasksModule;
