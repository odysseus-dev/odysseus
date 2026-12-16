import test from 'node:test';
import assert from 'node:assert/strict';
import {
  _isFinishedDownload, _statusLabel, _taskBadge, _downloadNameFromPayload, _taskDisplayName,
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
