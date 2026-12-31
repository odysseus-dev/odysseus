// Ajax: tested launch settings, so a user does not have to know them.
/** The released versions. `exclude` leaves out the file of the other GGUF size: adapter, picture file and router are always needed. */
export const AJAX_VERSIONS = [
  { id: 'gguf-q4', repo: 'pewdsiepie/Ajax-9B-GGUF', exclude: '*Q8_0.gguf', label: 'GGUF 4-bit, 7 GB', needs: 'Macs and most GPUs' },
  { id: 'gguf-q8', repo: 'pewdsiepie/Ajax-9B-GGUF', exclude: '*Q4_K_M.gguf', label: 'GGUF 8-bit, 11 GB', needs: 'Macs and most GPUs' },
  { id: 'gptq-int4', repo: 'pewdsiepie/Ajax-9B-GPTQ-Int4', label: 'GPTQ 4-bit, 12 GB', needs: 'NVIDIA, 24 GB card' },
  { id: 'full', repo: 'pewdsiepie/Ajax-9B', label: 'Full size, 20 GB', needs: 'NVIDIA, 48 GB card' },
  { id: 'mlx-4bit', repo: 'pewdsiepie/Ajax-9B-MLX-4bit', label: 'MLX 4-bit, 8 GB', needs: 'Apple silicon' },
  { id: 'mlx-8bit', repo: 'pewdsiepie/Ajax-9B-MLX-8bit', label: 'MLX 8-bit, 11 GB', needs: 'Apple silicon' },
];

/**
 * Versions a scanned machine can run, best first. NVIDIA cards with room for it get GPTQ 4-bit: it is faster than
 * the full size and scores close to it. Smaller cards get the largest GGUF they hold, otherwise the size that fits
 * in RAM (`onRam`). Macs get MLX first.
 */
export function ajaxVersionsFor(system, platform = '') {
  const backend = String(system?.backend || '').toLowerCase();
  const ram = Number(system?.total_ram_gb) || 0;
  if (['metal', 'mps', 'apple'].includes(backend)) {
    return { ids: ram >= 32 ? ['mlx-8bit', 'mlx-4bit', 'gguf-q8', 'gguf-q4'] : ['mlx-4bit', 'mlx-8bit', 'gguf-q4', 'gguf-q8'], onRam: false };
  }
  const cards = (system?.gpus || []).map(g => Number(g?.vram_gb) || 0);
  const card = cards.length ? Math.max(...cards) : (Number(system?.gpu_vram_gb) || 0) / Math.max(1, Number(system?.gpu_count) || 1);
  const vllm = backend === 'cuda' && !system?.unified_memory && String(platform).toLowerCase() !== 'windows';
  const onRam = card < 9.5;
  const gguf = (onRam ? ram >= 32 : card >= 15) ? ['gguf-q8', 'gguf-q4'] : ['gguf-q4', 'gguf-q8'];
  return { ids: [...(vllm && card >= 23 ? ['gptq-int4'] : []), ...(vllm && card >= 46 ? ['full'] : []), ...gguf], onRam };
}

/** True when a scanned folder holds everything this version needs to start: the model and its adapter. */
export function ajaxVersionReady(version, model) {
  if (model?.status !== 'ready' || String(model.repo_id).split('/').pop() !== version.repo.split('/').pop()) return false;
  // The size catches a download that stopped before the model file itself.
  if (!version.exclude) return !!model.bundled_adapters?.length && parseFloat(model.size) >= 5 && / GB$/.test(model.size);
  const files = model.gguf_files || [];
  const size = version.id === 'gguf-q8' ? 'Q8_0' : 'Q4_K_M';
  return files.some(f => f.role === 'model' && String(f.name).toUpperCase().includes(size)) && files.some(f => f.role === 'adapter');
}

/** Download filter for a picked GGUF size: Ajax needs every file except the other size. */
export function ajaxDownloadFilter(repo, include) {
  if (!isAjaxModel(repo) || !include) return { include };
  const wanted = String(include).toUpperCase();
  const version = AJAX_VERSIONS.find(v => v.exclude && v.repo.split('/').pop().toLowerCase() === String(repo).split('/').pop().toLowerCase()
    && wanted.includes(v.id === 'gguf-q8' ? 'Q8_0' : 'Q4_K_M'));
  return version ? { exclude: version.exclude } : { include };
}

/** True for the Ajax base model in any packaging ("org/Ajax-GGUF", "ajax-base-4bit"). */
export function isAjaxModel(name) {
  return /(?:^|[-_.])ajax(?:[-_.]|$)/i.test(String(name || '').replace(/\/+$/, '').split('/').pop() || '');
}

const LLAMACPP = { ctx: '65536', vision: true, llama_speculative_mtp: true, llama_spec_tokens: '3' };

// 48 GB cards ran the benchmarks at 262144 context; 131072 also fits smaller ones.
const VLLM = {
  ctx: '131072', dtype: 'bfloat16', gpu_mem: '0.80', max_seqs: '8',
  served_model_name: 'ajax-without-adapter', vllm_attn_backend: 'TRITON_ATTN',
  auto_tool: true, prefix_cache: true, vllm_kv_cache_dtype: 'fp8',
  // MTP starts off and follows the installed version, see ajaxVllmMtp.
  speculative: true, spec_method: 'qwen3_5_mtp', spec_tokens: '0',
  extra_env: 'VLLM_USE_FLASHINFER_SAMPLER=0', // vLLM otherwise compiles a sampler at startup, which fails on some systems
  extra: '--max-lora-rank 32 --max-loras 1 --gdn-prefill-backend triton',
};
const MLX = { mlx_mtp_tokens: '2' };
const DEFAULTS = { llamacpp: LLAMACPP, vllm: VLLM, mlx: MLX };

/** vLLM --lora-modules value for the adapter that ships inside the Ajax folder. */
export function ajaxLoraModules(model) {
  const path = (model?.bundled_adapters || [])[0];
  return path ? `Ajax=${path}` : '';
}

/** MTP tokens for an installed vLLM. Older versions lose the prompt when MTP meets a cached prompt, and an agent needs the cache. A launch that installs vLLM first gets the newest one. */
export function ajaxVllmMtp(version, installsNewest = false) {
  if (!version && installsNewest) return '2';
  const [major, minor] = String(version || '').split('.').map(Number);
  return major > 0 || minor >= 36 ? '2' : '0';
}

export const ROUTER_PORT = '8765';

/** Command that installs (first time) and starts the tool router shipped in the Ajax folder. */
export function ajaxRouterCmd(routerDir, remote, quote, port = ROUTER_PORT) {
  return `python3 scripts/ajax_router_server.py --adapters ${quote(routerDir)} --host ${remote ? '0.0.0.0' : '127.0.0.1'} --port ${port}`;
}

/** The router answers tool questions only; it must never be listed as a chat model. */
export function isAjaxRouterTask(task) {
  return /ajax_router_server\.py/.test(task?.payload?._cmd || '');
}

/** Default for a serve field, or `fallback` when Ajax has no opinion on it. */
export function ajaxServeDefault(name, backend, field, fallback) {
  const defaults = DEFAULTS[backend];
  if (!defaults || !isAjaxModel(name)) return fallback;
  return Object.prototype.hasOwnProperty.call(defaults, field) ? defaults[field] : fallback;
}
