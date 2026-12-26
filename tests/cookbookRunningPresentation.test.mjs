import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import {
  _isFinishedDownload, _statusLabel, _downloadBadgeText, _taskBadge, _downloadNameFromPayload, _taskDisplayName,
} from '../static/js/cookbook/domain/running/taskPresentation.js';
import { _parseServePhase } from '../static/js/cookbook/domain/running/servePhase.js';

test('download completion and status labels retain the existing distinctions', () => {
  for (const type of ['download', 'serve', 'dependency', undefined]) {
    for (const status of ['done', 'completed', 'running', 'queued', 'stopped', 'error', 'crashed', 'failed', 'ready', '', undefined, null]) {
      const completed = type === 'download' && ['done', 'completed'].includes(status);
      assert.equal(_isFinishedDownload(status, type), completed);
      const label = completed ? 'finished'
        : status === 'running' && type === 'download' ? 'downloading'
        : status === 'error' ? 'stopped' : status || '';
      assert.equal(_statusLabel(status, type), label);
    }
  }
});

test('badges preserve live progress, terminal classes and unreachable precedence', () => {
  const cases = [
    [{type: 'download', status: 'running'}, 'downloading', 'downloading'],
    [{type: 'download', status: 'running', progress: '  47% · 8 MB/s  '}, '47%', 'downloading'],
    [{type: 'download', status: 'running', progress: "Downloading 'vae/file' to '/tmp/file.incomplete'"}, 'downloading', 'downloading'],
    [{type: 'download', status: 'running', progress: 'Downloading (incomplete total...)'}, 'downloading', 'downloading'],
    [{type: 'download', status: 'running', progress: '  custom progress  '}, 'custom progress', 'downloading'],
    [{type: 'download', status: 'running', progress: 5}, '5', 'downloading'],
    [{type: 'download', status: 'running', progress: '<img src=x onerror=alert(1)>'}, '<img src=x onerror=alert(1)>', 'downloading'],
    [{type: 'serve', status: 'running', progress: 'loading 45%'}, 'loading 45%', 'running'],
    [{type: 'serve', status: 'running', progress: 'warming up'}, 'warming up', 'running'],
    [{type: 'serve', status: 'running'}, 'running', 'running'],
    [{type: 'serve', status: 'running', _unreachable: true, progress: 'warming up'}, 'unreachable', 'error'],
    [{type: 'download', status: 'running', _unreachable: true}, 'unreachable', 'error'],
    [{type: 'download', status: 'queued'}, 'queued', 'queued'],
    [{type: 'download', status: 'done'}, 'finished', 'done'],
    [{type: 'download', status: 'completed'}, 'finished', 'completed'],
    [{type: 'serve', status: 'error', _unreachable: true}, 'stopped', 'error'],
    [{type: 'serve', status: 'failed'}, 'failed', 'failed'],
    [{type: 'serve', status: 'crashed'}, 'crashed', 'crashed'],
    [{type: 'serve', status: 'ready'}, 'ready', 'ready'],
    [{}, '', 'undefined'],
  ];
  for (const [task, text, suffix] of cases) {
    assert.deepEqual(_taskBadge(task), {text, cls: 'cookbook-task-' + suffix}, JSON.stringify(task));
  }
  assert.throws(() => _taskBadge(null), TypeError);
});

test('download titles normalize wrapper/progress names and preserve quantization and fallbacks', () => {
  const cases = [
    [' bash ', {repo_id: 'owner/model', include: '*Q4_K_M/*.gguf'}, 'model · Q4_K_M'],
    ['Python3', {repo: 'owner/model'}, 'model'],
    ["Fetching 'file' to '/tmp/file'", {repo_id: 'owner/model'}, 'model'],
    ['Downloading (incomplete total...)', {repo_id: 'owner/model'}, 'model'],
    ['', {repo_id: 'owner/model', include: '*UD-IQ2_XXS.gguf'}, 'model · IQ2_XXS'],
    ['model', {include: 'other/model-Q5_K_S-00001-of-00002.gguf'}, 'model · Q5_K_S'],
    ['model', {include: 'other/custom-00001-of-00002.gguf'}, 'model · custom'],
    ['model · Q8_0', {include: 'Q4_K_M.gguf'}, 'model · Q8_0'],
    ['', {}, 'download'],
    ['bash', {}, 'bash'],
    [undefined, null, 'download'],
    ['model', {include: 42}, 'model · 42'],
    ['model', {include: '***'}, 'model'],
  ];
  for (const [name, payload, expected] of cases) {
    assert.equal(_downloadNameFromPayload(name, payload), expected);
    assert.equal(_taskDisplayName({type: 'download', name, payload}), expected);
  }
});

test('serve and other task names retain field precedence and raw text for DOM escaping', () => {
  const cases = [
    [{type: 'serve', name: 'model', payload: {_fields: {gguf_file: 'a/Q6_K.gguf'}, gguf_file: 'Q8_0.gguf'}}, 'model · Q6_K'],
    [{type: 'serve', name: 'model', payload: {gguf_file: 'a/custom-00001-of-00002.gguf'}}, 'model · custom'],
    [{type: 'serve', name: 'model · Q8_0', payload: {gguf_file: 'Q4_K_M.gguf'}}, 'model · Q8_0'],
    [{type: 'serve', name: '  model  '}, 'model'],
    [{type: 'serve', name: 7}, '7'],
    [{type: 'dependency', name: '  pip  '}, 'pip'],
    [{type: 'download', name: '<img src=x onerror=alert(1)>'}, '<img src=x onerror=alert(1)>'],
    [null, ''],
    [{}, ''],
  ];
  for (const [task, expected] of cases) assert.equal(_taskDisplayName(task), expected);
});

test('serve log phases retain priority and output fields', () => {
  const cases = [
    [null, {}],
    ['', {}],
    ['unrelated log', {}],
    ['Loading safetensors 25%\nLoading safetensors 45%', {phase: 'loading 45%', status: 'running', pct: 45}],
    ['Fetching 10%\nDownloading 33%\nFetching 50%', {phase: 'downloading 33%', status: 'running', pct: 33}],
    ['Fetching 20%', {phase: 'downloading 20%', status: 'running', pct: 20}],
    ['GPU KV cache', {phase: 'warming up', status: 'running'}],
    ['GPU KV cache usage', {}],
    ['Loading weights took 1s', {phase: 'initializing', status: 'running'}],
    ['Application startup complete\nGPU KV cache', {phase: 'ready', status: 'ready'}],
    ['Ollama API ready on port 11434', {phase: 'ready', status: 'ready'}],
    ['GET /v1/models HTTP/1.1" 200', {phase: 'idle', status: 'ready'}],
    ['Native llama-server not found\nCloning into llama.cpp', {phase: 'cloning llama.cpp', status: 'running'}],
    ['Native llama-server not found\nCMake Error', {}],
    ['Native llama-server not found\nDetecting CXX', {phase: 'configuring llama.cpp', status: 'running'}],
    ['[ 80%] Linking', {phase: 'building llama.cpp 80%', status: 'running', pct: 80}],
    ['[ 120%] Building', {phase: 'building llama.cpp 100%', status: 'running', pct: 100}],
    ['Application startup complete\nAvg generation throughput: 12.5 tokens/s, Running: 1 reqs\nGPU KV cache usage', {phase: '12.5 tok/s', status: 'ready', tps: 12.5, reqs: 1}],
    ['generation throughput: 0.0 tokens/s, Running: 0 reqs', {phase: 'idle', status: 'ready', tps: 0, reqs: 0}],
  ];
  for (const [snapshot, expected] of cases) assert.deepEqual(_parseServePhase(snapshot), expected);
  assert.throws(() => _parseServePhase(1), TypeError);
});

test('background status monitor updates #cookbook-bg-status for active downloads without throwing ReferenceError', () => {
  const cookbookUrl = new URL('../static/js/cookbook.js', import.meta.url).href;
  const runningUrl = new URL('../static/js/cookbookRunning.js', import.meta.url).href;
  const script = `
    import assert from 'node:assert/strict';
    const store = new Map();
    const elements = new Map();
    function makeEl(id) {
      return {
        id, style: { display: 'none', color: '' }, textContent: '', innerHTML: '', className: '',
        dataset: {}, children: [],
        classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
        addEventListener() {}, removeEventListener() {},
        querySelector() { return null; }, querySelectorAll() { return []; },
        appendChild() {}, remove() {}, setAttribute() {}, getAttribute() { return null; },
      };
    }
    const statusEl = makeEl('cookbook-bg-status');
    elements.set('cookbook-bg-status', statusEl);
    globalThis.HTMLElement = class {};
    globalThis.HTMLInputElement = class extends globalThis.HTMLElement { get value() { return ''; } set value(_) {} };
    globalThis.MutationObserver = class { observe() {} disconnect() {} };
    globalThis.ResizeObserver = class { observe() {} disconnect() {} };
    globalThis.requestAnimationFrame = () => 0;
    globalThis.cancelAnimationFrame = () => {};
    let intervalFn = null;
    globalThis.setInterval = (fn) => { intervalFn = fn; return 1; };
    globalThis.clearInterval = () => {};
    globalThis.window = {
      addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
      location: { origin: 'http://127.0.0.1:7000', protocol: 'http:', host: '127.0.0.1:7000' },
      localStorage: { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) },
      matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
      getComputedStyle: () => ({ getPropertyValue: () => '' }),
    };
    globalThis.localStorage = globalThis.window.localStorage;
    globalThis.document = {
      hidden: false,
      visibilityState: 'visible',
      documentElement: makeEl('html'),
      body: makeEl('body'),
      head: makeEl('head'),
      getElementById: id => elements.get(id) || null,
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: tag => makeEl(tag),
      addEventListener() {}, removeEventListener() {},
    };
    globalThis.CustomEvent = class CustomEvent { constructor(t, o) { this.type = t; this.detail = o?.detail; } };
    globalThis.CSS = { escape: s => String(s) };
    const responses = [
      [{ session_id: 'dl_1', type: 'download', status: 'running', progress: '47% · 8 MB/s', model: 'Qwen/Qwen3-8B' }],
      [{ session_id: 'dl_1', type: 'download', status: 'running', progress: 'Downloading (incomplete total...)', model: 'Qwen/Qwen3-8B' }],
      [{ session_id: 'srv_1', type: 'serve', status: 'running', progress: 'warming up', model: 'Qwen/Qwen3-8B' }],
      [],
    ];
    let pollIdx = 0;
    globalThis.fetch = async (url) => {
      if (String(url).includes('/api/cookbook/state')) return { ok: true, json: async () => ({ tasks: [] }) };
      if (String(url).includes('/api/cookbook/tasks/status')) {
        const tasks = responses[Math.min(pollIdx++, responses.length - 1)];
        return { ok: true, json: async () => ({ tasks }) };
      }
      return { ok: true, json: async () => ({}) };
    };
    await import(${JSON.stringify(cookbookUrl)});
    const running = await import(${JSON.stringify(runningUrl)});
    running._startBackgroundMonitor();
    await new Promise(r => setTimeout(r, 30));
    assert.equal(statusEl.textContent, 'downloading 47%');
    assert.equal(statusEl.style.display, '');
    assert.equal(typeof intervalFn, 'function');
    intervalFn();
    await new Promise(r => setTimeout(r, 30));
    assert.equal(statusEl.textContent, 'downloading');
    assert.equal(statusEl.style.display, '');
    intervalFn();
    await new Promise(r => setTimeout(r, 30));
    assert.equal(statusEl.textContent, 'warming up');
    assert.equal(statusEl.style.display, '');
    intervalFn();
    await new Promise(r => setTimeout(r, 30));
    assert.equal(statusEl.style.display, 'none');
    process.exit(0);
  `;
  const res = spawnSync(process.execPath, ['--input-type=module', '-e', script], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    encoding: 'utf8',
    timeout: 15000,
  });
  assert.equal(res.status, 0, res.stderr || res.stdout);
});
