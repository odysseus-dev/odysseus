"""Exercise the audit response branches with a stubbed browser and no network."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_partial_memory_audit_refreshes_and_reports_incomplete():
    source = (Path(__file__).parents[1] / "static/js/memory.js").read_text(encoding="utf-8")
    tidy = source[source.index("export async function tidyMemories"):source.index("function sleep(")]
    subprocess.run(["node", "--input-type=module", "-"], check=True, input=tidy + """
import assert from 'node:assert/strict';
const window = { location: { origin: '' } };
const document = { getElementById: () => null };
let memories = [], notices = [], refreshes = 0, result;
const showToast = message => notices.push(message), showError = showToast;
const loadMemories = async () => { refreshes++; };
const fetch = async url => {
  assert.equal(url, '/api/memory/audit');
  return { ok: true, json: async () => result };
};
for (const removed of [0, 1]) {
  result = {ok: false, removed};
  await tidyMemories();
  assert.match(notices.pop(), new RegExp('Merged ' + removed + '.*incomplete', 'i'));
}
result = {ok: true, removed: 0};
await tidyMemories();
assert.deepEqual(notices, ['Already clean']);
assert.equal(refreshes, 2);
""", text=True, timeout=10)
