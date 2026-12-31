// Teacher model card: a stronger model that takes over a failed Agent answer.
// The endpoint catalog is passed in.

import { byId as el } from './dom.js';
import { fillEndpointSelect, fillModelSelect } from './modelSelects.js';
import { postSettings } from './api.js';

/* The choice is stored as one `teacher_model` string, "model@endpoint name",
 * beside the `teacher_enabled` switch, so switching off keeps the choice. */
export async function initTeacherModel({ catalog, restricted }) {
  if (await restricted()) return; // one value for everyone, set by an administrator
  const enabled = el('set-teacherEnabledToggle');
  const epSel = el('set-teacherEpSelect');
  const modelSel = el('set-teacherModelSelect');
  const msg = el('set-teacherChatMsg');
  let endpoints = [];

  function refreshModels(selected) {
    const ep = endpoints.find(e => e.id === epSel.value);
    fillModelSelect(modelSel, ep ? ep.models : [], selected, true);
  }

  function show(text, problem = false) {
    msg.textContent = text;
    msg.style.color = problem ? 'var(--red)' : '';
    if (!problem) setTimeout(() => { if (msg.textContent === text) msg.textContent = ''; }, 2000);
  }

  async function save() {
    const ep = endpoints.find(e => e.id === epSel.value);
    const spec = ep && modelSel.value ? `${modelSel.value}@${ep.name}` : '';
    try {
      await postSettings({ teacher_enabled: enabled.checked, teacher_model: spec });
      if (enabled.checked && !spec) show('Choose an endpoint and a model.', true);
      else show('Saved');
    } catch (e) {
      show(e.status === 403 ? 'Admin access is required to change these settings.' : 'Failed to save', true);
    }
  }

  try {
    endpoints = await catalog.fetchModelEndpoints();
    fillEndpointSelect(epSel, endpoints, '', true);
    const res = await fetch('/api/auth/settings', { credentials: 'same-origin' });
    const settings = await res.json();
    enabled.checked = !!settings.teacher_enabled;
    // Split on the last "@": a model id can contain one itself.
    const [, model, name] = /^(.*)@([^@]*)$/.exec(settings.teacher_model || '') || [];
    const saved = endpoints.find(e => (e.name || '').toLowerCase() === (name || '').toLowerCase());
    if (saved) epSel.value = saved.id;
    refreshModels(model);
  } catch (e) { console.warn('Failed to load teacher model settings', e); }

  enabled.addEventListener('change', save);
  epSel.addEventListener('change', () => { refreshModels(''); save(); });
  modelSel.addEventListener('change', save);
  catalog.registerAiEndpointRefresh(next => {
    endpoints = next;
    fillEndpointSelect(epSel, endpoints, epSel.value, true);
    refreshModels(modelSel.value);
  });
}
