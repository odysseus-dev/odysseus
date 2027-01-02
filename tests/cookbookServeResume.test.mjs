import test from 'node:test';
import assert from 'node:assert/strict';
import {
  _ggufQuantLabel,
  _hasReadyGgufModel,
  _resumeDownloadFilter,
} from '../static/js/cookbook/domain/serve/ggufFiles.js';
import { ajaxDownloadFilter } from '../static/js/cookbookAjax.js';

const ajaxQ4 = {
  rel_path: 'abc123/ajax-base-Q4_K_M.gguf',
  name: 'ajax-base-Q4_K_M.gguf',
  role: 'model',
  size_bytes: 5.5 * 1024 ** 3,
};
const ajaxQ8 = {
  rel_path: 'abc123/ajax-base-Q8_0.gguf',
  name: 'ajax-base-Q8_0.gguf',
  role: 'model',
  size_bytes: 9.5 * 1024 ** 3,
};
const ajaxAdapter = {
  rel_path: 'abc123/ajax-adapter-f32.gguf',
  name: 'ajax-adapter-f32.gguf',
  role: 'adapter',
  size_bytes: 200 * 1024 ** 2,
};
const ajaxProjector = {
  rel_path: 'abc123/mmproj-ajax-f16.gguf',
  name: 'mmproj-ajax-f16.gguf',
  role: 'projector',
  size_bytes: 900 * 1024 ** 2,
};

test('GGUF quant label extraction matches backend naming patterns', () => {
  const cases = [
    ['ajax-base-Q4_K_M.gguf', 'Q4_K_M'],
    ['ajax-base-Q8_0.gguf', 'Q8_0'],
    ['Q5_K_S/model-00001-of-00002.gguf', 'Q5_K_S'],
    ['model-UD-IQ2_XXS.gguf', 'UD-IQ2_XXS'],
    ['sub/model-fp16.gguf', 'FP16'],
    ['mmproj-ajax-f16.gguf', 'F16'],
    ['plain-model.gguf', ''],
    ['', ''],
    [null, ''],
  ];
  for (const [path, expected] of cases) {
    assert.equal(_ggufQuantLabel(path), expected, String(path));
  }
});

test('ready GGUF detection requires a primary model file and adapter for Ajax', () => {
  assert.equal(
    _hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [ajaxQ4, ajaxAdapter, ajaxProjector] }, true),
    true,
  );
  assert.equal(
    _hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [ajaxQ4, ajaxProjector] }, true),
    false,
  );
  assert.equal(
    _hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [ajaxAdapter, ajaxProjector] }, true),
    false,
  );
  assert.equal(
    _hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [ajaxAdapter, ajaxProjector] }, false),
    false,
  );
  assert.equal(
    _hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [{ rel_path: 'MMPROJ-f16.gguf' }] }, false),
    false,
  );
  assert.equal(
    _hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [ajaxQ4] }, false),
    true,
  );
  assert.equal(
    _hasReadyGgufModel({ is_gguf: false, has_incomplete: true, gguf_files: [ajaxQ4] }, false),
    false,
  );
  assert.equal(_hasReadyGgufModel(null, false), false);
});

test('resume filter prefers host-matching newest task, then any host, then single cached quant', () => {
  const ajaxModel = { repo_id: 'pewdsiepie/Ajax-9B-GGUF', is_gguf: true, gguf_files: [ajaxQ4, ajaxQ8, ajaxAdapter] };
  const tasks = [
    { type: 'download', ts: 10, remoteHost: 'gpu-1', payload: { repo_id: 'pewdsiepie/Ajax-9B-GGUF', exclude: '*Q4_K_M.gguf' } },
    { type: 'download', ts: 20, payload: { repo_id: 'pewdsiepie/Ajax-9B-GGUF', exclude: '*Q8_0.gguf' } },
    { type: 'download', ts: 30, payload: { repo_id: 'pewdsiepie/Ajax-9B-GGUF', include: '   ' } },
    { type: 'serve', ts: 99, payload: { repo_id: 'pewdsiepie/Ajax-9B-GGUF', exclude: '*Q4_K_M.gguf' } },
  ];
  assert.deepEqual(_resumeDownloadFilter(ajaxModel, tasks, ''), { exclude: '*Q8_0.gguf' });
  assert.deepEqual(_resumeDownloadFilter(ajaxModel, tasks, 'local'), { exclude: '*Q8_0.gguf' });
  assert.deepEqual(_resumeDownloadFilter(ajaxModel, tasks, 'gpu-1'), { exclude: '*Q4_K_M.gguf' });
  assert.deepEqual(_resumeDownloadFilter(ajaxModel, tasks, 'other-host'), { exclude: '*Q8_0.gguf' });

  const includeTasks = [
    { type: 'download', ts: 50, payload: { repo_id: 'pewdsiepie/Ajax-9B-GGUF', include: '*Q4_K_M*' } },
  ];
  const recovered = _resumeDownloadFilter(ajaxModel, includeTasks, '');
  assert.deepEqual(recovered, { include: '*Q4_K_M*' });
  assert.deepEqual(ajaxDownloadFilter(ajaxModel.repo_id, recovered.include), { exclude: '*Q8_0.gguf' });

  // Single runnable quant on disk without task history
  const singleQuantModel = { repo_id: 'pewdsiepie/Ajax-9B-GGUF', is_gguf: true, gguf_files: [ajaxQ4, ajaxAdapter, ajaxProjector] };
  assert.deepEqual(_resumeDownloadFilter(singleQuantModel, [], ''), { include: '*Q4_K_M*' });
  assert.deepEqual(ajaxDownloadFilter(singleQuantModel.repo_id, '*Q4_K_M*'), { exclude: '*Q8_0.gguf' });

  // Multiple runnable quants or none on disk without task history -> null (open picker)
  assert.equal(_resumeDownloadFilter(ajaxModel, [], ''), null);
  assert.equal(_resumeDownloadFilter({ repo_id: 'pewdsiepie/Ajax-9B-GGUF', is_gguf: true, gguf_files: [] }, [], ''), null);
  assert.equal(_resumeDownloadFilter({ repo_id: '', is_gguf: true, gguf_files: [ajaxQ4] }, tasks, ''), null);

  // Unfinished task beats a newer already-completed download on the same host
  const statusTasks = [
    { type: 'download', status: 'crashed', ts: 50, payload: { repo_id: 'org/repo', include: '*Q8_0*' } },
    { type: 'download', status: 'done', ts: 100, payload: { repo_id: 'org/repo', include: '*Q4_K_M*' } },
  ];
  assert.deepEqual(
    _resumeDownloadFilter({ repo_id: 'org/repo', is_gguf: true, gguf_files: [ajaxQ4] }, statusTasks, ''),
    { include: '*Q8_0*' },
  );

  // Anchored quant label (including parent folder) takes precedence over unanchored backend quant field
  const misleadingQuant = {
    rel_path: 'abc123/base-BF16-to-Q4_K_M.gguf',
    name: 'base-BF16-to-Q4_K_M.gguf',
    role: 'model',
    quant: 'BF16',
  };
  assert.deepEqual(
    _resumeDownloadFilter({ repo_id: 'org/repo', is_gguf: true, gguf_files: [misleadingQuant] }, [], ''),
    { include: '*Q4_K_M*' },
  );
  const folderQuant = {
    rel_path: 'abc123/Q5_K_S/model-00001-of-00002.gguf',
    name: 'model-00001-of-00002.gguf',
    role: 'model',
    quant: '',
  };
  assert.deepEqual(
    _resumeDownloadFilter({ repo_id: 'org/repo', is_gguf: true, gguf_files: [folderQuant] }, [], ''),
    { include: '*Q5_K_S*' },
  );
});

test('incomplete split shards and helper GGUFs are not treated as ready models', () => {
  const partialSplit = {
    rel_path: 'abc123/model-Q4_K_M-00001-of-00003.gguf',
    name: 'model-Q4_K_M-00001-of-00003.gguf',
    role: 'model',
    split: true,
    parts: 3,
    parts_present: 1,
    parts_complete: false,
  };
  const completeSplit = { ...partialSplit, parts_present: 3, parts_complete: true };
  const helperImatrix = { rel_path: 'abc123/model-imatrix-Q4_K_M.gguf', name: 'model-imatrix-Q4_K_M.gguf', role: 'model' };
  const helperDraft = { rel_path: 'abc123/draft-Q4_K_M.gguf', name: 'draft-Q4_K_M.gguf', role: 'model' };

  assert.equal(_hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [partialSplit] }, false), false);
  assert.equal(_hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [completeSplit] }, false), true);
  assert.equal(_hasReadyGgufModel({ is_gguf: true, has_incomplete: true, gguf_files: [helperImatrix, helperDraft] }, false), false);
  assert.deepEqual(
    _resumeDownloadFilter({ repo_id: 'org/repo', is_gguf: true, gguf_files: [ajaxQ8, partialSplit] }, [], ''),
    { include: '*Q4_K_M*' },
  );
  assert.deepEqual(
    _resumeDownloadFilter({ repo_id: 'org/repo', is_gguf: true, gguf_files: [partialSplit] }, [], ''),
    { include: '*Q4_K_M*' },
  );
});
