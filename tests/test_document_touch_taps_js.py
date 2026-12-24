"""A tap on a document editor button runs its action exactly once."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SOURCE = _REPO / "frontend/src/features/documents/ui/panel/paneLayout.js"

# Imports are stubbed by name: only the pointer handling is under test.
_SCRIPT = """
import fs from 'node:fs';
import { SourceTextModule, SyntheticModule } from 'node:vm';
const source = fs.readFileSync(SOURCE, 'utf8');
const names = {};
for (const [, list, from] of source.matchAll(/import\\s*{([^}]*)}\\s*from\\s*['"]([^'"]+)['"]/g))
  names[from] = [...(names[from] || []), ...list.split(',').map(n => n.trim().split(/\\s+as\\s+/)[0]).filter(Boolean)];
const module = new SourceTextModule(source, { initializeImportMeta() {} });
await module.link(async from => {
  const exports = [...new Set([...(names[from] || []), 'default'])];
  return new SyntheticModule(exports, function () { exports.forEach(n => this.setExport(n, () => {})); });
});

const listeners = {};
let now = 1000;
Date.now = () => now;
globalThis.MouseEvent = class { constructor(type) { this.type = type; this.isTrusted = false; } };
const button = { dispatchEvent(event) { event.target = target; fire('click', event); } };
const target = { closest: () => button };
let actions = 0;
function fire(type, event) {
  let stopped = false;
  Object.assign(event, { target: event.target || target, preventDefault() { this.defaultPrevented = true; },
    stopImmediatePropagation() { stopped = true; } });
  for (const handler of listeners[type] || []) { if (!stopped) handler(event); }
  if (type === 'click' && !stopped) actions += 1;
  return event;
}
globalThis.document = { activeElement: { tagName: FOCUSED } };
await module.evaluate();
module.namespace.bindPaneLayoutPointerSupport({
  pane: { addEventListener: (type, handler) => (listeners[type] ||= []).push(handler) },
});

const tap = nativeClick => {
  const before = actions;
  const down = fire('pointerdown', { pointerType: 'touch' });
  fire('pointerup', {});
  if (nativeClick) fire('click', { isTrusted: true });
  return { actions: actions - before, keptFocus: !!down.defaultPrevented };
};
const result = { native: tap(true), secondTap: tap(true), noNative: tap(false) };
now += 5000;
const before = actions;
fire('click', { isTrusted: true });
result.keyboardLater = actions - before;
console.log(JSON.stringify(result));
"""


def _run(focused):
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = _SCRIPT.replace("SOURCE", json.dumps(str(_SOURCE)), 1).replace("FOCUSED", json.dumps(focused), 1)
    result = subprocess.run(
        ["node", "--experimental-vm-modules", "--no-warnings", "--input-type=module"],
        input=script, capture_output=True, text=True, cwd=_REPO, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("focused", ["INPUT", "TEXTAREA"])
def test_a_tap_with_a_focused_field_acts_once_and_keeps_focus(focused):
    once = {"actions": 1, "keptFocus": True}

    assert _run(focused) == {"native": once, "secondTap": once, "noNative": once, "keyboardLater": 1}


def test_a_tap_without_a_focused_field_is_left_to_the_browser():
    result = _run("BODY")

    assert result["native"] == {"actions": 1, "keptFocus": False}
