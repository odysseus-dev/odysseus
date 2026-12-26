// Exercise the real editor module without source extraction or a browser server.
import assert from 'node:assert/strict';
import * as review from '../static/js/document/ui/suggestions.js';

const draft = 'alpha beta';
for (const mode of ['accept', 'refused', 'overlap', 'ambiguous', 'changed', 'switched', 'legacy']) {
  const doc = {id: mode, content: draft, version: 1};
  const docs = new Map([[mode, doc]]);
  let id = mode, writes = 0;
  review.initSuggestions({getActiveDocId: () => id, getDocs: () => docs, isOpen: () => true,
    runSerializedWrite: (_, write) => write(), saveReview: async (target, proposed, revision) => {
      writes++;
      assert.equal(target, mode);
      assert.equal(revision.draft, draft);
      assert.equal(proposed, '$& beta'); // replacement metacharacters must remain literal
      if (mode === 'refused') throw new Error('409');
      if (mode === 'changed') doc.content = 'new local draft';
      if (mode === 'switched') id = 'other';
      return {id: target, current_content: proposed, version_count: 2,
        reviewed_revision: {doc_id: target, session_id: 's', version: 2, digest: 'post'}};
    }});
  const suggestions = [{id: 'one', find: 'alpha', replace: '$&'},
    {id: 'two', find: mode === 'overlap' ? 'alp' : 'beta', replace: 'b'}];
  await review.handleDocSuggestions({doc_id: mode, suggestions, reviewed_revision: mode === 'legacy' ? undefined :
    {doc_id: mode, session_id: 's', version: 1, digest: 'pre'}});
  if (mode === 'ambiguous') doc.content += ' alpha';
  if (mode === 'overlap') assert.deepEqual(await review._applySuggestions(review.getActiveSuggestions()), []);
  else await review.acceptSuggestion('one');
  assert.equal(writes, +!['overlap', 'ambiguous', 'legacy'].includes(mode));
  if (mode === 'accept') {
    assert.equal(doc.content, '$& beta');
    assert.equal(review.getActiveSuggestions().length, 1);
    assert.equal(review.getActiveSuggestions()[0].reviewed_revision.digest, 'post');
  } else {
    assert.equal(review.getActiveSuggestions().length, 2);
    assert.equal(doc.content, mode === 'changed' ? 'new local draft' : mode === 'ambiguous' ? draft + ' alpha' : draft);
  }
  review.suspendSuggestions();
}
