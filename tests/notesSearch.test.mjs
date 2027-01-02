import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { noteMatchesSearch, searchWords, singularForm } from '../frontend/src/features/notes/domain/noteSearch.js';

// The panel's match vectors. The token vectors in the same file are checked
// by tests/test_notes_search_vectors.py against the agent's tokenizer.
const vectors = JSON.parse(fs.readFileSync(new URL('./fixtures/notes_search_vectors.json', import.meta.url), 'utf8'));

test('noteMatchesSearch matches the shared match vectors', () => {
  for (const v of vectors.matches) {
    assert.equal(noteMatchesSearch(v.note, v.query), v.match, v.name);
  }
});

test('searchWords lower-cases and splits on whitespace', () => {
  assert.deepEqual(searchWords(' Trip  LISBON '), ['trip', 'lisbon']);
  assert.deepEqual(searchWords('   '), []);
});

test('singularForm follows the agent tokenizer rule', () => {
  assert.equal(singularForm('cherries'), 'cherry');
  assert.equal(singularForm('recipes'), 'recipe');
  assert.equal(singularForm('class'), 'class');
  assert.equal(singularForm('is'), 'is');
});
