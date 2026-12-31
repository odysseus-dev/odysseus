// ============================================
// COOKBOOK DOWNLOAD SUB-MODULE
// Starts model downloads and queues them per server
// ============================================

import uiModule from './ui.js?v=20261221smoothscroll1';
import { ajaxDownloadFilter } from './cookbookAjax.js';
import { _setRunAfterDownload } from './cookbookRunning.js';

// Shared state/functions injected by init()
let _envState;
let _sshCmd;
let _getPort;
let _serverByVal;
let _isWindows;
let _psQuote;
let _addTask;
let _renderRunningTab;
let _loadTasks;
let _saveTasks;

const _downloadStartsInFlight = new Set();

function _fetchDownloadControlWithTimeout(input, init = {}, timeoutMs = 20000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  return fetch(input, { ...init, signal: controller.signal }).finally(() => clearTimeout(timer));
}

// ── Panel field helpers ──

export function _setPanelField(panel, field, value) {
  const input = panel.querySelector(`[data-field="${field}"]`);
  if (!input) return;
  if (input.tagName === 'SELECT') {
    input.value = value;
  } else if (input.type === 'checkbox') {
    input.checked = !!value;
  } else {
    input.value = value;
  }
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));
}

export function _setPanelCheckbox(panel, field, checked) {
  const cb = panel.querySelector(`[data-field="${field}"]`);
  if (cb) {
    cb.checked = checked;
    cb.dispatchEvent(new Event('change', { bubbles: true }));
  }
}

// ── Command builder: download ──

function _firstGgufSource(model) {
  const sources = Array.isArray(model?.gguf_sources) ? model.gguf_sources : [];
  return sources.find(src => src && src.repo) || null;
}

function _looksLikeGgufRepo(model) {
  const haystack = `${model?.quant_repo || ''} ${model?.repo_id || ''} ${model?.path || ''} ${model?.name || ''}`.toLowerCase();
  return !!model?.is_gguf || haystack.includes('gguf') || haystack.includes('.gguf');
}

function _ggufDownloadSource(model, backend) {
  if (backend !== 'llamacpp') return null;
  const source = _firstGgufSource(model);
  if (source) return source;
  if (_looksLikeGgufRepo(model)) {
    const repo = model?.quant_repo || model?.repo_id || model?.name;
    if (repo) return { repo };
  }
  return null;
}

function _ggufIncludePattern(model, source) {
  if (source?.file) return source.file;
  // The server turns a quant into the files that hold it.
  if (model?.quant) return `*${model.quant}*`;
  return '*.gguf';
}

function _ggufDisplayPartFromInclude(include) {
  const clean = String(include || '').replace(/\*/g, '');
  const parts = clean.split('/').filter(Boolean);
  const file = parts[parts.length - 1] || clean;
  const dir = parts.length > 1 ? parts[parts.length - 2] : '';
  const quant = `${dir} ${file}`.match(/\b(?:UD-)?(?:IQ[1-8]_[A-Z0-9]+|Q[2-8]_K_[MLS]|Q[2-8]_[0-9A-Z]+|Q[2-8])\b/i);
  if (quant) return quant[0].toUpperCase().replace(/^UD-/, '');
  return file.replace(/\.gguf$/i, '').replace(/-\d{5}-of-\d{5}$/i, '');
}

function _downloadTaskName(shortName, payload) {
  const include = payload?.include || '';
  const part = include ? _ggufDisplayPartFromInclude(include) : '';
  return part ? `${shortName} · ${part}` : shortName;
}

function _missingGgufMessage(model) {
  const name = model?.name || 'this model';
  if (/\bnvfp4\b/i.test(name)) {
    return `${name} is an NVIDIA NVFP4 checkpoint, not a GGUF download. Pick the base model row with an Unsloth GGUF source, or paste the GGUF repo directly.`;
  }
  return `No GGUF source is configured for ${name}. Pick a model with a GGUF source, or paste the GGUF repo in Download.`;
}

export async function _runModelDownload(model, backend, server, { runAfter = false } = {}) {
  const ggufSource = _ggufDownloadSource(model, backend);
  if (backend === 'llamacpp' && !ggufSource) {
    uiModule.showToast(_missingGgufMessage(model));
    return;
  }
  const repo = backend === 'ollama'
    ? (model.ollama || model.ollama_name || model.name)
    : (ggufSource?.repo || model.quant_repo || model.name);
  const { include, exclude } = ajaxDownloadFilter(repo, backend === 'llamacpp' ? _ggufIncludePattern(model, ggufSource) : null);

  // The caller passes the server the user picked: its profile key, a bare host,
  // or 'local'. Two profiles can share a host, so the key decides the
  // environment, folder and port.
  const isLocal = server === 'local';
  const srv = (isLocal
    ? (_envState.servers || []).find(s => !s.host || s.host === 'local')
    : _serverByVal(server)) || {};
  const host = isLocal ? '' : (srv.host || server);
  let env = host ? (srv.env || 'none') : (_envState.env || 'none');
  const envPath = host ? (srv.envPath || '') : (_envState.envPath || '');
  if ((!env || env === 'none') && envPath) {
    env = /(?:^|\/)(?:\.?venv|env)(?:\/|$)|\/bin\/activate$/i.test(envPath) ? 'venv' : env;
  }
  const platform = host ? (srv.platform || '') : (_envState.platform || '');
  const isWin = host ? (platform === 'windows') : _isWindows();

  const payload = { repo_id: repo, backend };
  if (include) payload.include = include;
  if (exclude) payload.exclude = exclude;
  // Big model files: fetch fewer at a time, which is easier on the connection.
  if ((model.required_gb || 0) >= 10 || backend === 'llamacpp') payload.disable_hf_transfer = true;
  if (_envState.hfToken) payload.hf_token = _envState.hfToken;
  if (host) {
    payload.remote_host = host;
    if (srv.host) payload.remote_server_key = server;
    if (srv.name) payload.remote_server_name = srv.name;
    const _sp = srv.port || _getPort(host);
    if (_sp) payload.ssh_port = _sp;
  }
  if (platform) payload.platform = platform;
  // If this server has a directory flagged as the download target, send it so
  // the backend downloads into <dir>/<model> instead of the default HF cache.
  if (srv.downloadDir) payload.local_dir = srv.downloadDir;
  if (isWin) {
    if (env === 'venv' && envPath) {
      payload.env_prefix = '& ' + _psQuote(envPath.endsWith('\\Scripts\\Activate.ps1') ? envPath : envPath + '\\Scripts\\Activate.ps1');
    } else if (env === 'conda' && envPath) {
      payload.env_prefix = 'conda activate ' + envPath;
    }
  } else {
    if (env === 'venv' && envPath) {
      payload.env_prefix = 'source ' + (envPath.endsWith('/bin/activate') ? envPath : envPath + '/bin/activate');
    } else if (env === 'conda' && envPath) {
      payload.env_prefix = 'eval "$(conda shell.bash hook)" && conda activate ' + envPath;
    }
  }

  const shortName = (model.name || repo).split('/').pop();
  const taskName = _downloadTaskName(shortName, payload);
  const targetHost = host || 'local';

  const tasks = _loadTasks();
  const sameDownload = (t) => {
    if (!t || t.type !== 'download') return false;
    const tRepo = t?.payload?.repo_id || t?.repo_id || t?.repo || t?.name || '';
    const tHost = t?.remoteHost || t?.payload?.remote_host || 'local';
    return String(tRepo) === String(payload.repo_id) && String(tHost || 'local') === String(targetHost)
      && (t?.payload?.include || '') === (payload.include || '')
      && (t?.payload?.exclude || '') === (payload.exclude || '');
  };
  const duplicate = tasks.find(t => sameDownload(t) && (t.status === 'running' || t.status === 'queued'));
  if (runAfter || !duplicate) _setRunAfterDownload(repo, host, runAfter);
  if (duplicate) {
    _renderRunningTab();
    uiModule.showToast(`${shortName} is already ${duplicate.status === 'queued' ? 'queued' : 'downloading'}`);
    return;
  }
  // Also catch zombie "done" tasks — the cookbook may have lost track of a
  // download (server restart, stale state) while its tmux session is still
  // alive on the host. Probe it; if alive, flip back to running + treat as
  // duplicate so we don't kick off a second concurrent download writing to
  // the same target dir.
  const zombieCandidate = tasks.find(t => sameDownload(t)
    && ['done', 'error', 'crashed', 'stopped'].includes(t.status)
    && t.sessionId && !String(t.sessionId).startsWith('queue-'));
  if (zombieCandidate) {
    try {
      const _zh = zombieCandidate.remoteHost || '';
      const _zPort = (_serverByVal?.(zombieCandidate.remoteServerKey || zombieCandidate.payload?.remote_server_key || _zh)
        || (_envState.servers || []).find(s => s.host === _zh) || {}).port;
      const _alive = `tmux has-session -t ${zombieCandidate.sessionId} 2>/dev/null`;
      const _probeCmd = _zh ? _sshCmd(_zh, _alive, _zPort) : _alive;
      const _r = await _fetchDownloadControlWithTimeout('/api/shell/exec', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ command: _probeCmd, timeout: 5 }),
      });
      const _d = await _r.json();
      if (_d.exit_code === 0) {
        // tmux still alive → not actually done. Revive + tell the user.
        const _fresh = _loadTasks();
        const _ft = _fresh.find(t => t.sessionId === zombieCandidate.sessionId);
        if (_ft) {
          _ft.status = 'running';
          _ft._selfHealed = true;
          _saveTasks(_fresh);
        }
        _renderRunningTab();
        uiModule.showToast(`${shortName} is still downloading (was marked finished after a restart — revived)`);
        return;
      }
    } catch { /* probe failed — fall through and let the user launch */ }
  }
  const activeOnHost = tasks.find(t => t.type === 'download' && (t.status === 'running' || t.status === 'queued') && (t.remoteHost || 'local') === targetHost);

  if (activeOnHost) {
    const queueId = `queue-${Date.now().toString(36)}`;
    const allTasks = _loadTasks();
    allTasks.push({ id: queueId, sessionId: queueId, name: taskName, type: 'download', status: 'queued', output: '', ts: Date.now(), payload, remoteHost: host, remoteServerKey: payload.remote_server_key || '', remoteServerName: payload.remote_server_name || '', sshPort: payload.ssh_port || '', platform: payload.platform || '' });
    _saveTasks(allTasks);
    _renderRunningTab();
    uiModule.showToast(`Queued ${shortName} — waiting for current download`);
    return;
  }

  // The task list is persisted only after the POST returns. Guard the gap so
  // rapid clicks (or two touch events) cannot start duplicate downloads before
  // either request has registered its task.
  const startKey = `${targetHost}\n${payload.repo_id}\n${payload.include || payload.exclude || ''}`;
  if (_downloadStartsInFlight.has(startKey)) {
    uiModule.showToast(`${shortName} download is already starting`);
    return;
  }
  _downloadStartsInFlight.add(startKey);
  try {
    const res = await _fetchDownloadControlWithTimeout('/api/model/download', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      // Errors carry actionable text (e.g. "tmux is required …"); keep them up
      // long enough to read, matching the serve path's duration (issue #1355).
      uiModule.showToast('Download failed: HTTP ' + res.status, 9000);
      return;
    }
    const data = await res.json();
    if (!data.ok) {
      uiModule.showToast('Download failed: ' + (data.error || ''), 9000);
      return;
    }
    _addTask(data.session_id, taskName, 'download', payload);
    uiModule.showToast(`Downloading ${taskName}...${data.note ? ` ${data.note}` : ''}`, data.note ? 9000 : undefined);
  } catch (e) {
    uiModule.showToast('Download failed: ' + e.message, 9000);
  } finally {
    _downloadStartsInFlight.delete(startKey);
  }
}

// ── Init ──

export function initDownload(shared) {
  _envState = shared._envState;
  _sshCmd = shared._sshCmd;
  _getPort = shared._getPort;
  _serverByVal = shared._serverByVal;
  _isWindows = shared._isWindows;
  _psQuote = shared._psQuote;
  _addTask = shared._addTask;
  _renderRunningTab = shared._renderRunningTab;
  _loadTasks = shared._loadTasks;
  _saveTasks = shared._saveTasks;
}
