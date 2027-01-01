"""The result of a provider test stays on screen in Search settings."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

_SCRIPT = r"""
const elements = new Map();
class Element {
  constructor() {
    this.style = {}; this.dataset = {}; this.options = []; this.listeners = {};
    this.value = ''; this.textContent = ''; this.innerHTML = '';
  }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  appendChild() {}
  querySelector() { return null; }
}
const byId = id => {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
};
globalThis.document = { querySelector: () => null, createElement: () => new Element() };
// What the module imports.
const el = byId;
const _postSettings = async () => {};
const searchModule = {};
const _SEARCH_PROVIDER_LOGOS = {};
const timers = new Map();
let nextTimer = 1;
globalThis.setTimeout = fn => { timers.set(nextTimer, fn); return nextTimer++; };
globalThis.clearTimeout = id => timers.delete(id);
const settings = { search_provider: 'exa', search_result_count: 5, search_fallback_chain: [] };
globalThis.fetch = async url => ({
  ok: true, status: 200,
  json: async () => url === '/api/search/query' ? { results: [{ title: 'A guide' }] } : { ...settings },
});
const settle = () => new Promise(resolve => setImmediate(() => setImmediate(resolve)));

/* MODULE */
byId('set-searchResultCount').value = '5';
await initSearchSettings();
await settle();
const status = byId('set-searchMsg');

byId('set-searchProvider').listeners.change.forEach(fn => fn.call(byId('set-searchProvider')));
await settle();
if (!timers.size) throw new Error('a save no longer schedules a status refresh');

await byId('set-searchTestBtn').listeners.click[0]();
await settle();
for (const fn of [...timers.values()]) await fn();
await settle();
process.stdout.write(status.textContent);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_status_refresh_does_not_replace_the_test_result():
    source = (ROOT / "static/js/settings/searchProviders.js").read_text(encoding="utf-8")
    module = re.sub(r"^import .*$", "", source, flags=re.M)
    done = subprocess.run(
        ["node", "--input-type=module", "-e", _SCRIPT.replace("/* MODULE */", module)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert "Exa works: 1 result" in done.stdout
