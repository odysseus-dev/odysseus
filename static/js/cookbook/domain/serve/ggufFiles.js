// Cookbook Serve GGUF file metadata: runnable model files versus vision
// projectors, selected-file sizes, and the labels shown in the Serve panel
// file picker and on launched serve tasks. Pure over scanned gguf_files.

function _formatGgufSize(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return '';
  if (n >= 1024 ** 3) return `${(n / (1024 ** 3)).toFixed(1)} GB`;
  if (n >= 1024 ** 2) return `${Math.round(n / (1024 ** 2))} MB`;
  return `${Math.max(1, Math.round(n / 1024))} KB`;
}

export function _ggufFilesForModel(model) {
  return Array.isArray(model?.gguf_files)
    ? model.gguf_files.filter(f => f && typeof f.rel_path === 'string' && f.rel_path)
    : [];
}

export function _runnableGgufFiles(model) {
  const files = _ggufFilesForModel(model);
  const primary = files.filter(f => (f.role || 'model') === 'model' && !_isAdapterGguf(f));
  return primary.length ? primary : files;
}

export function _selectedGgufSizeGb(model, relPath) {
  const file = _runnableGgufFiles(model).find(f => f.rel_path === relPath);
  const bytes = Number(file?.size_bytes || 0);
  if (!Number.isFinite(bytes) || bytes <= 0) return 0;
  return bytes / (1024 ** 3);
}

export function _projectorGgufFiles(model) {
  return _ggufFilesForModel(model)
    .filter(f => (f.role || '') === 'projector' || /(^|\/)mmproj[^/]*\.gguf$/i.test(f.rel_path || f.name || ''))
    .sort((a, b) => String(a.rel_path || a.name || '').localeCompare(String(b.rel_path || b.name || '')));
}

function _isProjectorGguf(file) {
  return (file.role || '') === 'projector' || /(?:^|[-_/.])mmproj/i.test(file.rel_path || file.name || '');
}

function _isAdapterGguf(file) {
  return (file.role || '') === 'adapter'
    || /(?:^|[-_.])(?:lora|adapter)(?:[-_.]|$)/i.test(String(file.rel_path || file.name || '').split('/').pop());
}

function _isHelperGguf(file) {
  return /(?:imatrix|(?:^|\/)(?:mtp|dflash|eagle\d?|draft)[-_\/])/i.test(
    String(file.rel_path || file.name || '').replace(/\.gguf$/i, ''),
  );
}

function _isCompleteGgufShard(file) {
  if (!file?.split) return true;
  if (file.parts_complete === false) return false;
  const parts = Number(file.parts || 0);
  const present = Number(file.parts_present || 0);
  if (parts > 1 && present > 0 && present < parts) return false;
  return true;
}

function _modelGgufFiles(model) {
  return _ggufFilesForModel(model).filter(
    f => (f.role || 'model') === 'model'
      && !_isHelperGguf(f)
      && !_isAdapterGguf(f)
      && !_isProjectorGguf(f),
  );
}

export function _primaryGgufFiles(model) {
  return _modelGgufFiles(model).filter(_isCompleteGgufShard);
}

const _GGUF_QUANT_TOKEN_RE = /(?:^|[-_. ])((?:UD-)?(?:I?Q\d+(?:_[A-Z0-9]+)*|TQ\d(?:_\d)?|(?:MX|NV)FP4(?:_MOE)?|BF16|FP?16|FP?32))(?=[-. ]|$)/gi;

export function _ggufQuantLabel(filePath) {
  const clean = String(filePath || '').trim().replace(/\.gguf$/i, '').replace(/-\d{5}-of-\d{5}$/i, '');
  if (!clean) return '';
  const slash = clean.lastIndexOf('/');
  const folder = slash >= 0 ? clean.slice(0, slash) : '';
  const name = slash >= 0 ? clean.slice(slash + 1) : clean;
  const parent = folder.includes('/') ? folder.slice(folder.lastIndexOf('/') + 1) : folder;
  const matches = [...name.matchAll(_GGUF_QUANT_TOKEN_RE)];
  const found = matches.length ? matches : [...parent.matchAll(_GGUF_QUANT_TOKEN_RE)];
  return found.length ? found[found.length - 1][1].toUpperCase() : '';
}

export function _hasReadyGgufModel(model, isAjax = false) {
  if (!model?.is_gguf) return false;
  if (!_primaryGgufFiles(model).length) return false;
  return !isAjax || _adapterGgufFiles(model).length > 0;
}

function _normalizeResumeHost(value) {
  const host = String(value || '').trim();
  return host === 'local' ? '' : host;
}

export function _resumeDownloadFilter(model, tasks = [], targetHost = '') {
  const repo = String(model?.repo_id || '').trim();
  if (!repo) return null;
  const host = _normalizeResumeHost(targetHost);
  const list = Array.isArray(tasks) ? tasks : [];
  let best = null;
  for (let i = 0; i < list.length; i++) {
    const task = list[i];
    if (!task || task.type !== 'download') continue;
    const taskRepo = String(task.payload?.repo_id || task.repo_id || task.repo || '').trim();
    if (taskRepo !== repo) continue;
    const include = typeof task.payload?.include === 'string' ? task.payload.include.trim() : '';
    const exclude = typeof task.payload?.exclude === 'string' ? task.payload.exclude.trim() : '';
    if (!include && !exclude) continue;
    const taskHost = _normalizeResumeHost(task.remoteHost || task.payload?.remote_host);
    const hostMatch = taskHost === host ? 1 : 0;
    const status = String(task.status || '').toLowerCase();
    const unfinished = (status === 'done' || status === 'completed') ? 0 : 1;
    const ts = Number(task.ts);
    const rankTs = Number.isFinite(ts) ? ts : -Infinity;
    const candidate = { hostMatch, unfinished, rankTs, index: i, include, exclude };
    if (
      !best
      || candidate.hostMatch > best.hostMatch
      || (candidate.hostMatch === best.hostMatch && candidate.unfinished > best.unfinished)
      || (candidate.hostMatch === best.hostMatch && candidate.unfinished === best.unfinished && candidate.rankTs > best.rankTs)
      || (candidate.hostMatch === best.hostMatch && candidate.unfinished === best.unfinished && candidate.rankTs === best.rankTs && candidate.index > best.index)
    ) {
      best = candidate;
    }
  }
  if (best) {
    const filter = {};
    if (best.include) filter.include = best.include;
    if (best.exclude) filter.exclude = best.exclude;
    return filter;
  }
  if (model?.is_gguf) {
    const modelFiles = _modelGgufFiles(model);
    const incompleteSplits = modelFiles.filter(f => !_isCompleteGgufShard(f));
    const candidates = incompleteSplits.length ? incompleteSplits : modelFiles;
    const quants = new Set();
    for (const file of candidates) {
      const label = _ggufQuantLabel(file.rel_path || file.name) || String(file.quant || '').trim().toUpperCase();
      if (label) quants.add(label);
    }
    if (quants.size === 1) {
      return { include: `*${[...quants][0]}*` };
    }
  }
  return null;
}

export function _adapterGgufFiles(model) {
  return _ggufFilesForModel(model)
    .filter(_isAdapterGguf)
    .sort((a, b) => String(a.rel_path || '').localeCompare(String(b.rel_path || '')));
}

/** The file a saved choice means, also when an update moved it to a new snapshot folder. */
export function _savedFileChoice(files, saved) {
  const name = path => String(path || '').replace(/^[0-9a-f]{40}\//, '');
  return files.find(x => x.rel_path === saved)?.rel_path || (saved && files.find(x => name(x.rel_path) === name(saved))?.rel_path) || saved;
}

/** Point a saved command or path at the snapshot folder this model is in now. */
export function _withCurrentSnapshot(text, m) {
  const folder = `models--${String(m?.repo_id || '').replace(/\//g, '--')}/snapshots/`;
  const current = String(m?.gguf_files?.[0]?.rel_path || '').match(/^[0-9a-f]{40}(?=\/)/)?.[0]
    || JSON.stringify([m?.bundled_adapters, m?.router_dir]).split(folder)[1]?.match(/^[0-9a-f]{40}/)?.[0];
  if (!current) return text;
  return String(text || '').split(folder).map((part, i) => (i ? part.replace(/^[0-9a-f]{40}/, current) : part)).join(folder);
}

export function _ggufFileLabel(file) {
  const base = (file.name || file.rel_path || '').split('/').pop();
  const size = _formatGgufSize(file.size_bytes);
  const quant = file.quant ? `${file.quant} ` : '';
  const parts = Number(file.parts || 0);
  const split = parts > 1 ? `, ${parts} parts` : '';
  const role = file.role && file.role !== 'model' ? ` ${file.role}` : '';
  return `${quant}${base}${size || split ? ` (${[size, split.replace(/^, /, '')].filter(Boolean).join(', ')})` : ''}${role}`;
}

function _ggufTaskDisplayPart(model, relPath) {
  const rel = String(relPath || '');
  if (!rel) return '';
  const file = _ggufFilesForModel(model).find(f => f.rel_path === rel);
  if (file?.quant) return String(file.quant).toUpperCase().replace(/^UD-/, '');
  const parts = rel.split('/').filter(Boolean);
  const base = parts[parts.length - 1] || '';
  const parent = parts.length > 1 ? parts[parts.length - 2] : '';
  const text = `${parent} ${base}`;
  const quant = text.match(/\b(?:UD-)?(?:IQ[1-8]_[A-Z0-9]+|Q[2-8]_K_[MLS]|Q[2-8]_[0-9A-Z]+|Q[2-8])\b/i);
  if (quant) return quant[0].toUpperCase().replace(/^UD-/, '');
  return base.replace(/\.gguf$/i, '').replace(/-\d{5}-of-\d{5}$/i, '');
}

export function _serveTaskDisplayName(shortName, model, fields) {
  const chosen = String(fields?.launch_name || '').trim();
  if (chosen) return chosen;
  const name = String(shortName || '').trim();
  const backend = String(fields?.backend || '').toLowerCase();
  if (backend !== 'llamacpp' && backend !== 'ollama') return name;
  const part = _ggufTaskDisplayPart(model, fields?.gguf_file);
  return part && !name.includes(` · ${part}`) ? `${name} · ${part}` : name;
}
