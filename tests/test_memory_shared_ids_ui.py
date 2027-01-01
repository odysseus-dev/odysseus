"""The memory page separates memories that share an id before it changes one. A stubbed browser, no network."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
def test_a_change_waits_until_the_memories_have_ids_of_their_own():
    source = (Path(__file__).parents[1] / "static/js/memory.js").read_text(encoding="utf-8")
    separate = source[source.index("const sharesId ="):source.index("// ---- Earlier versions ----")]
    pin = source[source.index("async function togglePin("):source.index("export async function deleteMemory(")]
    subprocess.run(["node", "--input-type=module", "-"], check=True, input=separate + pin + """
import assert from 'node:assert/strict';
const window = { location: { origin: '' } };
let memories = [{ id: 'a/b', text: 'tea' }, { id: 'a/b', text: 'coffee' }, { id: 'x', text: 'cake' }];
let agree = true, status = 200, calls = [], notices = [], loads = 0;
const uiModule = { styledConfirm: async () => agree };
const showToast = message => notices.push(message), showError = showToast;
const loadMemories = async () => { loads++; }, renderMemoryList = () => {};
const fetch = async url => { calls.push(url); return { ok: status === 200, status, json: async () => ({ ok: true }) }; };
console.error = () => {};

assert.equal(await separateFirst(['x']), false);
assert.deepEqual([calls, loads], [[], 0]);

agree = false;
await togglePin('a/b', true);
assert.deepEqual([calls, loads], [[], 0], 'declining changes nothing');

agree = true;
await togglePin('a/b', true);
assert.deepEqual([calls, loads], [['/api/memory/a%2Fb/separate'], 1], 'the pin itself is not sent');
assert.match(notices.pop(), /Separated/);

calls = []; status = 500;
assert.equal(await separateFirst(new Set(['a/b', 'x', 'a/b'])), true);
assert.deepEqual([calls.length, loads], [1, 2]);
assert.match(notices.pop(), /Failed/);

calls = []; status = 200;
await togglePin('x', true);
assert.deepEqual(calls, ['/api/memory/x/pin']);
""", text=True, timeout=10)
