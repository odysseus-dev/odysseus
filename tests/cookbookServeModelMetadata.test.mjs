import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
import { parse } from 'acorn';
import {
  _repoLooksAwqLike, _repoLooksGgufLike, _modelSizeGb, _parseParamsB, _knownModelContextMax,
  _isMiniMaxM3Model, _isMiniMaxM2Model, _modelContextMaxForServe, _sortCachedModels, _classifyCachedModel,
} from '../static/js/cookbook/domain/serve/modelMetadata.js';
import {
  _ggufFilesForModel, _runnableGgufFiles, _selectedGgufSizeGb, _projectorGgufFiles, _ggufFileLabel,
  _serveTaskDisplayName,
} from '../static/js/cookbook/domain/serve/ggufFiles.js';

const read = (rel) => fs.readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');

test('quantization hints keep AWQ and GGUF detection, including malformed records', () => {
  const awq = [
    [{ quant: 'AWQ' }, '', true], [{ quant: 'awq-int4' }, '', true], [{ quant: 'GPTQ-Int8' }, '', true],
    [{ quant: 'fp8' }, '', true], [{}, 'Org/Model-AWQ', true], [{ path: '/models/foo-fp8' }, '', true],
    [{}, 'org/gptq_model', false], [{ quant: 'BF16' }, 'org/model', false], [undefined, undefined, false],
    [null, 5, false], ['string', '', false], [{ quant: 5 }, '', false],
  ];
  for (const [model, repo, expected] of awq) assert.equal(_repoLooksAwqLike(model, repo), expected, JSON.stringify([model, repo]));
  const gguf = [
    [{ is_gguf: true }, '', true], [{ is_gguf: 0 }, '', false], [{ quant: 'Q4_K_M' }, '', true],
    [{ quant: 'q8_0' }, '', true], [{ quant: 'Q1_0' }, '', false], [{ quant: 'IQ2_XXS' }, '', true],
    [{ quant: 'gguf' }, '', true], [{}, 'org/model-GGUF', true],
    [{ gguf_files: [{ rel_path: 'a.GGUF' }] }, '', true], [{ gguf_files: [{ rel_path: 'a.bin' }] }, '', false],
    [{ gguf_files: [null, 1, { rel_path: 5 }] }, '', false], [{ gguf_files: 'x' }, '', false],
    [null, undefined, false], [[], '', false],
  ];
  for (const [model, repo, expected] of gguf) assert.equal(_repoLooksGgufLike(model, repo), expected, JSON.stringify([model, repo]));
});

test('weight size, parameter count and context limits keep their precedence and fallbacks', () => {
  assert.equal(_modelSizeGb({ size_bytes: 1073741824 }), 1);
  assert.equal(_modelSizeGb({ size_bytes: 1073741824 }, 2.5), 2.5);
  assert.equal(_modelSizeGb({ size_bytes: 'abc', size_gb: 3.5 }), 3.5);
  assert.equal(_modelSizeGb({ size_bytes: -5, required_gb: '7' }, -1), 7);
  assert.equal(_modelSizeGb({ vram_needed: 0, min_vram_gb: 12 }), 12);
  assert.equal(_modelSizeGb({ min_ram_gb: '-1' }), 0);
  assert.equal(_modelSizeGb({ size_gb: Infinity }), 0);
  assert.equal(_modelSizeGb({ repo_id: 'MiniMaxAI/MiniMax-M3' }), 240);
  assert.equal(_modelSizeGb(null, 'x'), 0);

  const params = [
    ['7B', 7], ['7b', 7], ['1.5B', 1.5], ['350M', 0.35], ['1T', 1000], ['8x7B', 7], ['Qwen3-30B-A3B', 30],
    ['70 B', 70], ['7Bit', 0], ['0B', 0], ['abc', 0], [undefined, 0], [null, 0], [12, 0],
  ];
  for (const [text, expected] of params) assert.equal(_parseParamsB(text), expected, String(text));

  assert.equal(_knownModelContextMax({ repo_id: 'MiniMaxAI/MiniMax-M3' }), 1048576);
  assert.equal(_knownModelContextMax({}), 0);
  assert.equal(_modelContextMaxForServe({}, '8192'), 8192);
  assert.equal(_modelContextMaxForServe({ repo_id: 'MiniMaxAI/MiniMax-M3', context_length: 4096 }), 1048576);
  assert.equal(_modelContextMaxForServe({ context_length: 32768 }), 32768);
  assert.equal(_modelContextMaxForServe({ n_ctx_train: -1, model_max_length: 8192 }), 8192);
  assert.equal(_modelContextMaxForServe({ context_length: 'x', context: 1000 }), 1000);
  assert.equal(_modelContextMaxForServe({ context: 'abc' }, -1), 131072);
  assert.equal(_modelContextMaxForServe(undefined), 131072);
});

test('MiniMax identity matching distinguishes M3 and M2 across identity fields', () => {
  const m3 = [
    [{ repo_id: 'MiniMaxAI/MiniMax-M3' }, true], [{ repo_id: 'minimax m3' }, true], [{ served_model_name: 'MINIMAX M3' }, true],
    [{ model_path: '/x/models--cyankiwi--minimax-m3-awq-int4/snap' }, true], [{ format: 'minimax-m3' }, true],
    [{ repo_id: 'minimaxm3' }, false], [{ repo_id: 'MiniMax-M2.5' }, false], [{}, false], [null, false],
  ];
  for (const [model, expected] of m3) assert.equal(_isMiniMaxM3Model(model), expected, JSON.stringify(model));
  const m2 = [
    [{ name: 'MiniMax-M2.5' }, true], [{ repo_id: 'MiniMaxAI/MiniMax-M2' }, true], [{ repo_id: 'minimax m2.1.2' }, true],
    [{ repo_id: 'minimax-m21' }, false], [{ repo_id: 'MiniMax-M3' }, false], [undefined, false],
  ];
  for (const [model, expected] of m2) assert.equal(_isMiniMaxM2Model(model), expected, JSON.stringify(model));
});

const mainFile = { rel_path: 'Q4_K_M/model-Q4_K_M-00001-of-00003.gguf', name: 'model-Q4_K_M-00001-of-00003.gguf', size_bytes: 5.5 * 1024 ** 3, quant: 'Q4_K_M', parts: 3, role: 'model' };
const nestedProjector = { rel_path: 'sub/mmproj-f16.gguf', size_bytes: 1023, role: 'projector' };
const namedProjector = { rel_path: 'MMPROJ-model.gguf', size_bytes: 1024 };
const draftFile = { rel_path: 'draft.gguf', size_bytes: -1, role: 'draft', parts: 1 };

test('GGUF files separate runnable variants from vision projectors without copying records', () => {
  const files = [null, mainFile, { rel_path: 3 }, nestedProjector, { rel_path: '' }, namedProjector, draftFile];
  const model = { gguf_files: files };
  assert.deepEqual(_ggufFilesForModel(model), [mainFile, nestedProjector, namedProjector, draftFile]);
  const runnable = _runnableGgufFiles(model);
  assert.equal(runnable.length, 2);
  assert.equal(runnable[0], mainFile);
  assert.equal(runnable[1], namedProjector);
  assert.deepEqual(_projectorGgufFiles(model).map(f => f.rel_path), ['MMPROJ-model.gguf', 'sub/mmproj-f16.gguf']);
  assert.equal(model.gguf_files, files);
  assert.equal(files[3], nestedProjector);

  const projectorsOnly = { gguf_files: [nestedProjector, draftFile] };
  assert.deepEqual(_runnableGgufFiles(projectorsOnly), [nestedProjector, draftFile]);
  for (const malformed of [undefined, null, {}, 'string', 42, { gguf_files: {} }, { gguf_files: 'x' }]) {
    assert.deepEqual(_ggufFilesForModel(malformed), []);
    assert.deepEqual(_runnableGgufFiles(malformed), []);
    assert.deepEqual(_projectorGgufFiles(malformed), []);
    assert.equal(_selectedGgufSizeGb(malformed, mainFile.rel_path), 0);
  }

  assert.equal(_selectedGgufSizeGb(model, mainFile.rel_path), 5.5);
  assert.equal(_selectedGgufSizeGb(model, nestedProjector.rel_path), 0);
  assert.equal(_selectedGgufSizeGb(model, 'missing.gguf'), 0);
  assert.equal(_selectedGgufSizeGb(model, undefined), 0);
  assert.equal(_selectedGgufSizeGb({ gguf_files: [draftFile] }, draftFile.rel_path), 0);
});

test('GGUF picker labels keep quant, size units, split parts and role suffixes', () => {
  const cases = [
    [mainFile, 'Q4_K_M model-Q4_K_M-00001-of-00003.gguf (5.5 GB, 3 parts)'],
    [{ rel_path: 'model-UD-IQ2_XXS.gguf', size_bytes: 1048576, quant: 'ud-iq2_xxs' }, 'ud-iq2_xxs model-UD-IQ2_XXS.gguf (1 MB)'],
    [nestedProjector, 'mmproj-f16.gguf (1 KB) projector'],
    [{ rel_path: 'zeta/mmproj.GGUF', role: 'projector', size_bytes: 1048575 }, 'mmproj.GGUF (1024 KB) projector'],
    [{ rel_path: 'custom-00001-of-00002.gguf', size_bytes: '123', parts: '2', role: '' }, 'custom-00001-of-00002.gguf (1 KB, 2 parts)'],
    [draftFile, 'draft.gguf draft'],
    [{ name: 'only-name.gguf', size_bytes: 1073741823 }, 'only-name.gguf (1024 MB)'],
    [{ rel_path: 'big.gguf', size_bytes: 1073741824, parts: 0 }, 'big.gguf (1.0 GB)'],
    [{ rel_path: 'x.gguf', name: 'nested/dir/named.gguf', size_bytes: 0, parts: 2 }, 'named.gguf (2 parts)'],
    [{ rel_path: 'a/b/plain.gguf', size_bytes: NaN, quant: '' }, 'plain.gguf'],
    [{}, ''],
  ];
  for (const [file, expected] of cases) assert.equal(_ggufFileLabel(file), expected, JSON.stringify(file));
  assert.throws(() => _ggufFileLabel(null), TypeError);
});

test('serve task names append the selected GGUF variant only for llama.cpp and Ollama', () => {
  const model = { gguf_files: [mainFile, { rel_path: 'plain.gguf', quant: 'ud-q4_0' }] };
  const cases = [
    ['Model', model, { backend: 'llamacpp', gguf_file: mainFile.rel_path }, 'Model · Q4_K_M'],
    ['Model', model, { backend: 'LLAMACPP', gguf_file: mainFile.rel_path }, 'Model · Q4_K_M'],
    [' Model ', model, { backend: 'ollama', gguf_file: 'plain.gguf' }, 'Model · Q4_0'],
    ['Model · Q4_K_M', model, { backend: 'llamacpp', gguf_file: mainFile.rel_path }, 'Model · Q4_K_M'],
    ['Model', model, { backend: 'vllm', gguf_file: mainFile.rel_path }, 'Model'],
    ['Model', undefined, { backend: 'llamacpp', gguf_file: 'Q5_K_S/model-00001-of-00002.gguf' }, 'Model · Q5_K_S'],
    ['Model', null, { backend: 'llamacpp', gguf_file: 'model-UD-IQ2_XXS.gguf' }, 'Model · IQ2_XXS'],
    ['Model', null, { backend: 'llamacpp', gguf_file: 'custom-00001-of-00002.gguf' }, 'Model · custom'],
    ['Model', null, { backend: 'llamacpp', gguf_file: 'dir/sub/' }, 'Model · sub'],
    ['Model', null, { backend: 'llamacpp', gguf_file: '' }, 'Model'],
    ['Model', model, { backend: 'llamacpp' }, 'Model'],
    [undefined, model, { backend: 'llamacpp', gguf_file: mainFile.rel_path }, ' · Q4_K_M'],
    ['Model', model, undefined, 'Model'],
    ['Model', model, null, 'Model'],
  ];
  for (const [shortName, m, fields, expected] of cases) {
    assert.equal(_serveTaskDisplayName(shortName, m, fields), expected, JSON.stringify([shortName, fields]));
  }
});

test('cached-list ordering sorts in place, parses size units and floats favorites stably', () => {
  const fixtures = () => [
    { repo_id: 'b', size: '2 GB', mtime: 1 },
    { repo_id: 'a', size: '800 MB', mtime: 3 },
    { repo_id: 'c', size: '1.5 gb', mtime: 2 },
    { repo_id: 'd', size: '5 KB' },
    { repo_id: 'e', size: '1.2 TB', mtime: 2 },
  ];
  const order = (sortVal, favorites = new Set()) => {
    const list = fixtures();
    assert.equal(_sortCachedModels(list, sortVal, favorites), list);
    return list.map(m => m.repo_id).join('');
  };
  assert.equal(order('name'), 'abcde');
  assert.equal(order('size-desc'), 'badce');
  assert.equal(order('size-asc'), 'ecdab');
  assert.equal(order('recent'), 'acebd');
  assert.equal(order('unknown'), 'bacde');
  assert.equal(order('size-desc', new Set(['c', 'd', 'missing'])), 'dcbae');
  assert.equal(order('name', new Set(['e'])), 'eabcd');
  assert.throws(() => _sortCachedModels([{ size: 5 }, { size: '1 GB' }], 'size-desc', new Set()), TypeError);
});

test('cached-model classification keeps tag precedence and first-match families', () => {
  const cases = [
    [{ repo_id: 'Qwen/Qwen3-8B-GGUF' }, 'llm', 'qwen'],
    [{ repo_id: 'cognitivecomputations/dolphin-2.9' }, 'llm', 'phi'],
    [{ repo_id: 'org/qwen-whisper-lora' }, 'stt', 'qwen'],
    [{ repo_id: 'org/Diffusion-Thing', backend: 'ollama' }, 'llm', 'ollama'],
    [{ repo_id: 'llama3.2', backend: 'ollama' }, 'llm', 'llama'],
    [{ repo_id: 'custom-model', is_ollama: true }, 'llm', 'ollama'],
    [{ repo_id: 'black-forest-labs/FLUX.1-dev', is_diffusion: true }, 'image', ''],
    [{ repo_id: 'org/video-model', is_video: true }, 'image', ''],
    [{ repo_id: 'org/embedding_image' }, 'image', ''],
    [{ repo_id: 'org/image-upscaler' }, 'image', ''],
    [{ repo_id: 'org/asr-small' }, 'stt', ''],
    [{ repo_id: 'org/cosyvoice2' }, 'tts', ''],
    [{ repo_id: 'BAAI/bge-m3' }, 'embedding', ''],
    [{ repo_id: 'intfloat/e5-large' }, 'embedding', ''],
    [{ repo_id: 'org/style-lora' }, 'lora', ''],
    [{ repo_id: 'mistralai/Mixtral-8x7B' }, 'llm', 'mistral'],
    [{ repo_id: '01-ai/Yi-1.5-9B' }, 'llm', 'yi'],
    [{ repo_id: 'CohereForAI/command-r' }, 'llm', 'cohere'],
    [{ repo_id: '' }, 'llm', ''],
    [{}, 'llm', ''],
  ];
  for (const [model, tag, family] of cases) {
    assert.deepEqual(_classifyCachedModel(model), { tag, family }, JSON.stringify(model));
    assert.equal(Object.hasOwn(model, '_tag') || Object.hasOwn(model, '_family'), false);
  }
  assert.throws(() => _classifyCachedModel({ repo_id: 5 }), TypeError);
  assert.throws(() => _classifyCachedModel(null), TypeError);
});

test('Cookbook Serve binds the extracted rules without redefining them or changing its API', () => {
  const serve = read('../static/js/cookbookServe.js');
  const ast = parse(serve, { ecmaVersion: 'latest', sourceType: 'module' });
  const imported = new Map();
  for (const node of ast.body.filter(n => n.type === 'ImportDeclaration')) {
    for (const spec of node.specifiers) imported.set(spec.local.name, [node.source.value, spec.imported?.name]);
  }
  const moved = {
    './cookbook/domain/serve/modelMetadata.js': ['_repoLooksAwqLike', '_repoLooksGgufLike', '_modelSizeGb', '_parseParamsB',
      '_knownModelContextMax', '_isMiniMaxM3Model', '_isMiniMaxM2Model', '_modelContextMaxForServe', '_sortCachedModels', '_classifyCachedModel'],
    './cookbook/domain/serve/ggufFiles.js': ['_ggufFilesForModel', '_runnableGgufFiles', '_selectedGgufSizeGb',
      '_projectorGgufFiles', '_ggufFileLabel', '_serveTaskDisplayName'],
  };
  const declared = new Set(ast.body.filter(n => n.type === 'FunctionDeclaration').map(n => n.id.name));
  for (const [specifier, names] of Object.entries(moved)) {
    for (const name of names) {
      assert.deepEqual(imported.get(name), [specifier, name], name);
      assert.equal(declared.has(name), false, `${name} must not be redefined`);
      assert.ok(new RegExp(`\\b${name}\\(`).test(serve.slice(serve.indexOf('// Shared state/functions injected by init()'))), `${name} is called`);
    }
  }
  for (const name of ['_modelIdentityText', '_formatGgufSize', '_ggufTaskDisplayPart', '_families', '_parseSize']) {
    assert.equal(new RegExp(`\\b${name}\\b`).test(serve), false, `${name} stays private to its domain module`);
  }

  const exported = ast.body.flatMap(n => n.type !== 'ExportNamedDeclaration' ? []
    : n.declaration ? [(n.declaration.id || n.declaration.declarations[0].id).name] : n.specifiers.map(s => s.exported.name)).sort();
  assert.deepEqual(exported, ['SERVE_FAVORITES_KEY', '_cachedAllModels', '_cancelCachedModelScan', '_deleteCachedModel', '_fetchCachedModels',
    '_filterCachedList', '_rerenderCachedModels', 'initServe', 'launchDownloadedRepo', 'openServePanelForRepo']);
  assert.match(serve, /^let _cachedAllModels = \[\];$/m);
  assert.match(serve, /^  _cachedAllModels = allModels;$/m);

  for (const module of ['modelMetadata.js', 'ggufFiles.js']) {
    const source = read(`../static/js/cookbook/domain/serve/${module}`);
    const body = parse(source, { ecmaVersion: 'latest', sourceType: 'module' }).body;
    assert.equal(body.some(n => n.type === 'ImportDeclaration'), false, `${module} is a dependency-free leaf`);
  }
});
