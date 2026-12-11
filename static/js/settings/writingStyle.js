// Document writing-style settings panel. Members configure only their own
// prose style; legacy admin/local settings and extraction stay admin-gated.

import { byId as el } from './dom.js';
import { postSettings as _postSettings } from './api.js';

export async function initDocumentWritingStyle() {
  const styleEl = el('set-document-style');
  const saveBtn = el('set-document-style-save');
  const extractBtn = el('set-document-style-extract');
  const fileEl = el('set-document-style-file');
  const msg = el('set-document-style-msg');
  if (!styleEl || !saveBtn) return;
  let scope = '';
  styleEl.disabled = true;
  saveBtn.disabled = true;
  if (extractBtn) extractBtn.hidden = true;
  try {
    const res = await fetch('/api/auth/settings/document-style', { credentials: 'same-origin' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (!['admin', 'personal'].includes(data.scope)) throw new Error('Unknown writing style scope');
    scope = data.scope;
    styleEl.value = String(data.style || '');
    if (scope === 'personal') styleEl.maxLength = 8000;
    styleEl.disabled = false;
    saveBtn.disabled = false;
    if (extractBtn) extractBtn.hidden = scope !== 'admin';
  } catch (_) {
    if (msg) msg.textContent = 'Failed to load';
  }
  saveBtn.addEventListener('click', async () => {
    if (!scope) return;
    if (msg) msg.textContent = 'Saving...';
    saveBtn.disabled = true;
    try {
      const res = scope === 'admin'
        ? await _postSettings({ document_writing_style: styleEl.value })
        : await fetch('/api/auth/settings/document-style', {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ style: styleEl.value }),
          });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      if (msg) msg.textContent = '✓ Saved';
    } catch (_) {
      if (msg) msg.textContent = 'Failed to save';
    } finally {
      saveBtn.disabled = false;
    }
    setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
  });
  extractBtn?.addEventListener('click', () => { if (scope === 'admin') fileEl?.click(); });
  fileEl?.addEventListener('change', async () => {
    if (scope !== 'admin') return;
    const file = fileEl.files?.[0];
    if (!file) return;
    extractBtn.disabled = true;
    let whirlpool = null;
    if (msg) {
      msg.replaceChildren();
      try {
        const spinner = window.spinnerModule || (await import('../spinner.js')).default;
        whirlpool = spinner.createWhirlpool(14);
        whirlpool.element.style.cssText = 'display:inline-flex;width:14px;height:14px;margin-right:7px;';
        const label = document.createElement('span');
        label.textContent = 'Analyzing...';
        msg.append(whirlpool.element, label);
      } catch (_) {
        msg.textContent = 'Analyzing...';
      }
    }
    try {
      const body = new FormData();
      body.append('file', file);
      const res = await fetch('/api/auth/settings/document-style/extract', {
        method: 'POST', credentials: 'same-origin', body,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.style) throw new Error(data.detail || data.error || 'Extraction failed');
      styleEl.value = String(data.style);
      if (msg) msg.textContent = '✓ Extracted — review and save';
    } catch (error) {
      if (msg) msg.textContent = error.message || 'Extraction failed';
    } finally {
      whirlpool?.destroy?.();
      extractBtn.disabled = false;
      fileEl.value = '';
    }
  });
}
