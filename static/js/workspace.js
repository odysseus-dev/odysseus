// static/js/workspace.js
//
// Workspace picker: browse server directories in a draggable modal, choose a
// folder, and show it as a removable pill in the chat input bar. While set, the
// chat request sends `workspace` so the agent's file/shell tools are confined
// to that folder (see routes/chat_routes.py + src/tool_execution.py).

import Storage, { KEYS } from './storage.js';
import uiModule from './ui.js?v=20261221smoothscroll1';
import { showFolderSharing } from './shareFolder.js';
import { makeWindowDraggable } from './windowDrag.js';

const API_BASE = window.location.origin;
// Same folder glyph as the overflow menu item + pill (not an emoji).
const _FOLDER_SVG = '<svg class="workspace-row-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>';
let _modal = null;
let _curPath = '';
let _defaultWorkspaceLoad = null;

export function getWorkspace() {
  return Storage.get(KEYS.WORKSPACE, '') || '';
}

function _basename(p) {
  if (!p) return '';
  // Handle both POSIX (/) and Windows (\) separators.
  const parts = p.replace(/[\\/]+$/, '').split(/[\\/]/);
  return parts[parts.length - 1] || p;
}

// Workspace only applies to agent mode (it scopes the file/shell tools), so the
// pill + overflow entry are hidden in chat mode, like the bash toggle.
function _isChatMode() {
  const b = document.getElementById('mode-chat-btn');
  return !!(b && b.classList.contains('active'));
}

export function syncWorkspaceIndicator(path) {
  const chat = _isChatMode();
  const btn = document.getElementById('workspace-indicator-btn');
  const name = document.getElementById('workspace-indicator-name');
  if (btn) {
    btn.style.display = chat ? 'none' : '';
    btn.classList.toggle('active', !!path);
    btn.title = path
      ? `Workspace: ${path}\nFile tools are confined here; shell commands start here but are not sandboxed and can reach outside it.\nClick to open workspace picker.`
      : 'Workspace';
  }
  if (name) name.textContent = path ? _basename(path) : '';
  // Recompute the "+" overflow dot (app.js owns updatePlusDot via this event).
  try { document.dispatchEvent(new CustomEvent('overflow-state-change')); } catch (_) {}
}

// Called by the agent/chat mode toggle so the pill + overflow entry follow mode.
export function applyMode(_mode) {
  syncWorkspaceIndicator(getWorkspace());
}

export function isWorkspaceDisabled() {
  return Storage.get(KEYS.WORKSPACE_DISABLED, '') === '1';
}

export function setWorkspace(path) {
  if (path) {
    Storage.set(KEYS.WORKSPACE, path);
    Storage.remove(KEYS.WORKSPACE_DISABLED);
  } else {
    Storage.remove(KEYS.WORKSPACE);
  }
  syncWorkspaceIndicator(path || '');
}

/**
 * Validate a manually entered path server-side, then persist the canonical
 * form. Returns {ok, path|null}. Without this, a typo / file path / deleted
 * folder / filesystem root would be stored and shown as active while the
 * backend silently refuses to bind it on every send.
 */
export async function vetAndSetWorkspace(path) {
  try {
    const res = await fetch(`${API_BASE}/api/workspace/vet?path=${encodeURIComponent(path)}`, { credentials: 'same-origin' });
    if (!res.ok) return { ok: false, path: null };
    const data = await res.json();
    if (data.ok && data.path) {
      setWorkspace(data.path);
      return { ok: true, path: data.path };
    }
    return { ok: false, path: null };
  } catch (e) {
    return { ok: false, path: null };
  }
}

export async function loadDefaultWorkspace() {
  if (isWorkspaceDisabled()) return { ok: false, path: null };
  if (_defaultWorkspaceLoad) return _defaultWorkspaceLoad;
  _defaultWorkspaceLoad = fetch(`${API_BASE}/api/workspace/default`, { credentials: 'same-origin' })
    .then(async (res) => {
      if (!res.ok) return { ok: false, path: null };
      const data = await res.json();
      if (data.ok && data.path && !getWorkspace() && !isWorkspaceDisabled()) {
        setWorkspace(data.path);
        return { ok: true, path: data.path };
      }
      return { ok: false, path: null };
    })
    .catch(() => ({ ok: false, path: null }));
  return _defaultWorkspaceLoad;
}

export function clearWorkspace() {
  Storage.remove(KEYS.WORKSPACE);
  Storage.set(KEYS.WORKSPACE_DISABLED, '1');
  syncWorkspaceIndicator('');
  if (uiModule && uiModule.showToast) uiModule.showToast('Workspace turned off');
}

export async function enableDefaultWorkspace() {
  Storage.remove(KEYS.WORKSPACE_DISABLED);
  _defaultWorkspaceLoad = null;
  const result = await loadDefaultWorkspace();
  if (result.ok && uiModule && uiModule.showToast) {
    uiModule.showToast(`Workspace turned on: ${_basename(result.path)}`);
  }
  return result;
}

async function _load(path) {
  const url = `${API_BASE}/api/workspace/browse${path ? `?path=${encodeURIComponent(path)}` : ''}`;
  const res = await fetch(url, { credentials: 'same-origin' });
  if (!res.ok) throw new Error(`browse failed: ${res.status}`);
  return res.json();
}

function _render(data) {
  _curPath = data.path;
  const body = _modal.querySelector('#workspace-body');
  const pathEl = _modal.querySelector('#workspace-cur-path');
  if (pathEl) {
    // Reflect the resolved (realpath) location back into the editable field.
    pathEl.value = data.path;
    pathEl.title = data.path;
  }
  let rows = '';
  if (data.parent) {
    rows += `<div class="workspace-row workspace-up" data-path="${encodeURIComponent(data.parent)}">↑ ..</div>`;
  }
  for (const d of data.dirs) {
    // Backend supplies the full child path (os.path.join → cross-platform).
    rows += `<div class="workspace-row" data-path="${encodeURIComponent(d.path)}">${_FOLDER_SVG}<span>${uiModule.esc(d.name)}</span></div>`;
  }
  if (data.truncated) {
    rows += '<div class="workspace-empty">Too many folders to list. Type or paste a path above to jump in.</div>';
  }
  if (!data.dirs.length && !data.parent) rows = '<div class="workspace-empty">No subfolders</div>';
  body.innerHTML = rows || '<div class="workspace-empty">No subfolders</div>';
  body.querySelectorAll('.workspace-row').forEach((row) => {
    row.addEventListener('click', () => _navigate(decodeURIComponent(row.dataset.path)));
  });
  // Filesystem roots (and sensitive dirs) can be browsed through but never
  // bound as the workspace; the backend rejects them too.
  const useBtn = _modal.querySelector('#workspace-use');
  if (useBtn) {
    useBtn.disabled = data.selectable === false;
    useBtn.title = data.selectable === false ? 'This folder cannot be used as a workspace' : '';
  }
}

async function _navigate(path) {
  try {
    _render(await _load(path));
  } catch (e) {
    if (uiModule && uiModule.showError) uiModule.showError('Could not open folder');
  }
}

async function _useSharedFolder() {
  Storage.remove(KEYS.WORKSPACE);
  const result = await enableDefaultWorkspace();
  if (_modal && _modal.style.display !== 'none') await _navigate(result.path || '');
}

/** Show the folder-sharing row in `box`, when Odysseus runs in Docker. */
export function showWorkspaceSharing(box) {
  return showFolderSharing(box, _useSharedFolder);
}

function _getModal() {
  if (_modal) return _modal;
  _modal = document.createElement('div');
  _modal.id = 'workspace-modal';
  _modal.className = 'modal';
  _modal.style.display = 'none';
  _modal.innerHTML = `
    <div class="modal-content">
      <div class="modal-header">
        <h4><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>Select workspace</h4>
        <button class="close-btn" id="workspace-close" aria-label="Close">✖</button>
      </div>
      <input type="text" class="styled-prompt-input workspace-cur" id="workspace-cur-path"
             spellcheck="false" autocomplete="off" autocapitalize="off" autocorrect="off"
             placeholder="Type or paste a folder path, then press Enter" />
      <p class="muted workspace-note">File tools are <strong>confined</strong> to this folder. Shell commands start here but are <strong>not sandboxed</strong> and can reach outside it. A workspace scopes the tools; it is not a security boundary.</p>
      <div id="workspace-share" hidden></div>
      <div class="modal-body workspace-body" id="workspace-body"></div>
      <div class="modal-footer workspace-footer">
        <button type="button" class="confirm-btn confirm-btn-secondary" id="workspace-clear">Turn off</button>
        <button type="button" class="confirm-btn confirm-btn-secondary" id="workspace-cancel"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>Cancel</button>
        <button type="button" class="confirm-btn confirm-btn-primary" id="workspace-use">${_FOLDER_SVG}Use this folder</button>
      </div>
    </div>`;
  document.body.appendChild(_modal);
  _modal.querySelector('#workspace-close').addEventListener('click', closeWorkspaceBrowser);
  _modal.querySelector('#workspace-cancel').addEventListener('click', closeWorkspaceBrowser);
  _modal.querySelector('#workspace-clear').addEventListener('click', async () => {
    const btn = _modal.querySelector('#workspace-clear');
    if (getWorkspace()) {
      clearWorkspace();
      closeWorkspaceBrowser();
      return;
    }
    btn.disabled = true;
    btn.textContent = 'Turning on…';
    const result = await enableDefaultWorkspace();
    btn.disabled = false;
    if (result.ok) {
      closeWorkspaceBrowser();
    } else {
      btn.textContent = 'Use default';
      if (uiModule && uiModule.showToast) uiModule.showToast('Default workspace is unavailable');
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !_modal || _modal.style.display === 'none') return;
    e.preventDefault();
    e.stopImmediatePropagation();
    closeWorkspaceBrowser();
  }, true);
  // Editable path bar: Enter navigates to a typed/pasted folder.
  _modal.querySelector('#workspace-cur-path').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      const v = e.target.value.trim();
      if (v) _navigate(v);
    }
  });
  _modal.querySelector('#workspace-use').addEventListener('click', () => {
    setWorkspace(_curPath);
    if (uiModule && uiModule.showToast) uiModule.showToast(`Workspace set: ${_basename(_curPath)}`);
    closeWorkspaceBrowser();
  });
  const content = _modal.querySelector('.modal-content');
  const header = _modal.querySelector('.modal-header');
  if (content && header) makeWindowDraggable(_modal, { content, header });
  return _modal;
}

export async function openWorkspaceBrowser() {
  const modal = _getModal();
  const clearBtn = modal.querySelector('#workspace-clear');
  if (clearBtn) {
    const active = !!getWorkspace();
    clearBtn.style.display = (active || isWorkspaceDisabled()) ? '' : 'none';
    clearBtn.textContent = active ? 'Turn off' : 'Use default';
    clearBtn.title = active ? 'Turn the workspace off' : 'Turn the default workspace back on';
  }
  modal.style.display = 'flex';
  showWorkspaceSharing(modal.querySelector('#workspace-share'));
  try {
    _render(await _load(getWorkspace() || ''));
  } catch (e) {
    if (uiModule && uiModule.showError) uiModule.showError('Could not browse folders');
  }
}

export function closeWorkspaceBrowser() {
  if (_modal) _modal.style.display = 'none';
}

export function initWorkspace() {
  // Restore persisted workspace into the pill on load.
  const current = getWorkspace();
  syncWorkspaceIndicator(current);
  // A browser has no trustworthy local launch directory. Let a deployment
  // provide one explicitly, and only use it when the user has no saved choice.
  if (!current && !isWorkspaceDisabled()) loadDefaultWorkspace();
  const workspaceBtn = document.getElementById('workspace-indicator-btn');
  if (workspaceBtn) workspaceBtn.addEventListener('click', openWorkspaceBrowser);
}

export default { initWorkspace, openWorkspaceBrowser, getWorkspace, setWorkspace, vetAndSetWorkspace, loadDefaultWorkspace, enableDefaultWorkspace, clearWorkspace, isWorkspaceDisabled, syncWorkspaceIndicator, applyMode };
