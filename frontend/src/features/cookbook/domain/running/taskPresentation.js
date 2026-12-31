import { barPercent } from '../../../cookbookProgressSignal.js';

// Human-friendly badge label for a task's internal status. Avoids surfacing
// the word "error" in the sidebar — a server the user stopped or one that
// quit cleanly reads as "stopped", not "error".
function _isFinishedDownload(status, type) {
  return type === 'download' && (status === 'done' || status === 'completed');
}

// A server is "ready" once it answers. It is still running then.
function _isLiveTask(task) {
  return ['running', 'ready', 'loading', 'warming', 'starting'].includes(task?.status || '');
}

function _statusLabel(status, type) {
  if (status === 'running' && type === 'download') return 'downloading';
  if (_isFinishedDownload(status, type)) return 'finished';
  if (status === 'error') return 'stopped';
  return status || '';
}

function _downloadBadgeText(progress) {
  const raw = String(progress || '').trim();
  if (!raw) return 'downloading';
  const pct = raw.match(/(\d+)%/);
  if (pct) return pct[0];
  const fromBar = barPercent(raw);
  if (fromBar !== null) return `${fromBar}%`;
  if (/^Downloading bytes\b/i.test(raw)) return 'downloading';
  if (/^(?:Downloading|Fetching|Resuming)\s+'[^']+'\s+to\s+'[^']+/i.test(raw)
    || /^Downloading\s*\(incomplete\b/i.test(raw)) {
    return 'downloading';
  }
  return raw;
}

// Single source of truth for what a task's status badge shows + its style class.
// Crucially, a serve task that's still coming up shows its live phase
// ("loading 45%", "warming up", …) rather than the generic "running" — they're
// the same state, so the badge shouldn't flip between two different labels on
// every re-render. Returns { text, cls } where cls is appended after
// "cookbook-task-status" ('' = the neutral loading style).
function _taskBadge(task) {
  if (task._unreachable && _isLiveTask(task)) return { text: 'unreachable', cls: 'cookbook-task-error' };
  if (task.type === 'download' && task.status === 'running') {
    return { text: _downloadBadgeText(task.progress), cls: 'cookbook-task-downloading' };
  }
  if (task.type === 'serve' && task.status === 'running' && task.progress) {
    // Same green "running" pill — just with dynamic phase text, so it doesn't
    // read as a different status while the server is coming up.
    return { text: task.progress, cls: 'cookbook-task-running' };
  }
  if (task.status === 'ready') return { text: 'ready', cls: 'cookbook-task-running' };
  return { text: _statusLabel(task.status, task.type), cls: 'cookbook-task-' + task.status };
}

function _ggufDisplayPartFromPath(path) {
  const parts = String(path || '').split('/').filter(Boolean);
  const file = parts[parts.length - 1] || '';
  const dir = parts.length > 1 ? parts[parts.length - 2] : '';
  const text = `${dir} ${file}`;
  const quant = text.match(/\b(?:UD-)?(?:IQ[1-8]_[A-Z0-9]+|Q[2-8]_K_[MLS]|Q[2-8]_[0-9A-Z]+|Q[2-8])\b/i);
  if (quant) return quant[0].toUpperCase().replace(/^UD-/, '');
  return file.replace(/\.gguf$/i, '').replace(/-\d{5}-of-\d{5}$/i, '');
}

function _downloadDisplayName(name, task) {
  const include = task?.payload?.include || '';
  if (!include || String(name || '').includes(' · ')) return name;
  const part = _ggufDisplayPartFromPath(include.replace(/\*/g, ''));
  return part ? `${name} · ${part}` : name;
}

function _downloadNameFromPayload(name, payload) {
  const rawName = String(name || '').trim();
  // Defensive: failed/restarted downloads can inherit the wrapper executable
  // name if older state was saved from a command preview. The row title should
  // always be the model/repo, never "bash", "python", or a live HF progress
  // line like "Downloading 'vae/...' to '/mnt/...".
  const looksLikeLauncher = /^(?:bash|sh|zsh|python|python3|pwsh|powershell|cmd|tmux)$/i.test(rawName);
  const looksLikeProgressLine = /^(?:Downloading|Fetching|Resuming)\s+'[^']+'\s+to\s+'[^']+/i.test(rawName)
    || /^Downloading\s*\(incomplete\b/i.test(rawName);
  const base = (!rawName || looksLikeLauncher || looksLikeProgressLine)
    ? String(payload?.repo_id || payload?.repo || '').split('/').pop()
    : rawName;
  const include = payload?.include || '';
  if (!include || String(base || '').includes(' · ')) return base || rawName || 'download';
  const part = _ggufDisplayPartFromPath(String(include).replace(/\*/g, ''));
  return part ? `${base} · ${part}` : (base || rawName || 'download');
}

function _taskDisplayName(task) {
  const name = String(task?.name || '').trim();
  if (task?.type === 'download') return _downloadDisplayName(_downloadNameFromPayload(name, task?.payload), task);
  if (task?.type !== 'serve') return name;
  const gguf = task?.payload?._fields?.gguf_file || task?.payload?.gguf_file || '';
  if (!gguf || name.includes(' · ')) return name;
  const part = _ggufDisplayPartFromPath(gguf);
  return part ? `${name} · ${part}` : name;
}

export { _isFinishedDownload, _isLiveTask, _statusLabel, _downloadBadgeText, _taskBadge, _downloadNameFromPayload, _taskDisplayName };
