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

function _isAdapterGguf(file) {
  return (file.role || '') === 'adapter'
    || /(?:^|[-_.])(?:lora|adapter)(?:[-_.]|$)/i.test(String(file.rel_path || file.name || '').split('/').pop());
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
