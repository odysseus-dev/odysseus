import test from 'node:test';
import assert from 'node:assert/strict';
import {
  _downloadRepoKey,
  _downloadHostKey,
  _downloadDedupeKey,
  _pruneQueuedDownloadDuplicates,
} from '../static/js/cookbook/domain/running/downloadQueueRules.js';

test('download repo and host keys preserve field precedence and defaults', () => {
  assert.equal(_downloadRepoKey({ payload: { repo_id: ' org/a ' }, repo_id: 'org/b', repo: 'org/c', name: 'd' }), 'org/a');
  assert.equal(_downloadRepoKey({ repo_id: ' org/b ', repo: 'org/c', name: 'd' }), 'org/b');
  assert.equal(_downloadRepoKey({ repo: ' org/c ', name: 'd' }), 'org/c');
  assert.equal(_downloadRepoKey({ name: ' d ' }), 'd');
  assert.equal(_downloadRepoKey({}), '');
  assert.equal(_downloadRepoKey(null), '');

  assert.equal(_downloadHostKey({ remoteHost: ' gpu-1 ', payload: { remote_host: 'gpu-2' } }), 'gpu-1');
  assert.equal(_downloadHostKey({ payload: { remote_host: ' gpu-2 ' } }), 'gpu-2');
  assert.equal(_downloadHostKey({ remoteHost: '   ', payload: { remote_host: '' } }), 'local');
  assert.equal(_downloadHostKey({}), 'local');
  assert.equal(_downloadHostKey(undefined), 'local');
});

test('download dedupe keys separate non-downloads, hosts, repos and quants', () => {
  assert.equal(_downloadDedupeKey(null), '');
  assert.equal(_downloadDedupeKey({ type: 'serve', payload: { repo_id: 'org/model' } }), '');
  assert.equal(_downloadDedupeKey({ type: 'download', payload: {} }), '');

  const localQ4 = _downloadDedupeKey({ type: 'download', payload: { repo_id: 'org/model', include: '*Q4_K_M*' } });
  const localQ8 = _downloadDedupeKey({ type: 'download', payload: { repo_id: 'org/model', include: '*Q8_0*' } });
  const remoteQ4 = _downloadDedupeKey({ type: 'download', remoteHost: 'box', payload: { repo_id: 'org/model', include: '*Q4_K_M*' } });
  assert.equal(localQ4, 'local\norg/model\n*Q4_K_M*');
  assert.notEqual(localQ4, localQ8);
  assert.notEqual(localQ4, remoteQ4);
  assert.equal(
    localQ4,
    _downloadDedupeKey({ type: 'download', payload: { repo_id: 'org/model', remote_host: 'local', include: '*Q4_K_M*' } }),
  );
});

test('pruning keeps array identity when nothing is removed', () => {
  assert.deepEqual(_pruneQueuedDownloadDuplicates(null), []);
  assert.deepEqual(_pruneQueuedDownloadDuplicates(undefined), []);

  const empty = [];
  assert.strictEqual(_pruneQueuedDownloadDuplicates(empty), empty);

  const unchanged = [
    { type: 'serve', status: 'queued', payload: { repo_id: 'org/model' } },
    { type: 'serve', status: 'running', payload: { repo_id: 'org/model' } },
    { type: 'download', status: 'queued', payload: { repo_id: 'org/model', include: '*Q4_K_M*' } },
    { type: 'download', status: 'queued', payload: { repo_id: 'org/model', include: '*Q8_0*' } },
    { type: 'download', status: 'queued', remoteHost: 'box', payload: { repo_id: 'org/model', include: '*Q4_K_M*' } },
    { type: 'download', status: 'queued' },
    { type: 'download', status: 'queued' },
  ];
  assert.strictEqual(_pruneQueuedDownloadDuplicates(unchanged), unchanged);
});

test('pruning drops queued duplicates of launched or earlier queued downloads', () => {
  for (const status of ['running', 'done', 'completed', 'crashed', 'stopped']) {
    const tasks = [
      { id: 'launched', type: 'download', status, payload: { repo_id: 'org/model', include: '*Q4_K_M*' } },
      { id: 'dup', type: 'download', status: 'queued', payload: { repo_id: 'org/model', include: '*Q4_K_M*' } },
      { id: 'other-quant', type: 'download', status: 'queued', payload: { repo_id: 'org/model', include: '*Q8_0*' } },
      { id: 'other-quant-dup', type: 'download', status: 'queued', payload: { repo_id: 'org/model', include: '*Q8_0*' } },
      { id: 'serve', type: 'serve', status: 'queued', payload: { repo_id: 'org/model' } },
    ];
    const out = _pruneQueuedDownloadDuplicates(tasks);
    assert.notStrictEqual(out, tasks);
    assert.deepEqual(out.map(t => t.id), ['launched', 'other-quant', 'serve']);
  }
});
