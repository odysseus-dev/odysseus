"""Pin type-to-focus behavior on the chat composer (static/js/composerTypeToFocus.js).

Driven through `node --input-type=module` (same pattern as
test_composer_arrow_up_recall_js.py). Skips cleanly if `node` is unavailable.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_HELPER = _REPO / "static" / "js" / "composerTypeToFocus.js"
_HELPER_URL = _HELPER.as_uri()
_HAS_NODE = shutil.which("node") is not None

_HARNESS = r"""
import { wireTypeToFocus } from 'HELPER_PATH';

function makeEl(opts = {}) {
  const classes = new Set(opts.classes || []);
  const attrs = opts.attrs || {};
  const el = {
    tagName: opts.tagName || 'DIV',
    disabled: !!opts.disabled,
    readOnly: !!opts.readOnly,
    isContentEditable: !!opts.isContentEditable,
    style: opts.style || {},
    classList: {
      contains(c) { return classes.has(c); },
    },
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name); },
    getAttribute(name) { return attrs[name] ?? null; },
    closest(sel) {
      if (opts.closestHidden && sel.includes('.hidden')) return {};
      if (opts.closestEditable && sel.includes('input')) return {};
      return null;
    },
  };
  return el;
}

function runCase(c) {
  let focused = 0;
  let prevented = false;
  const listeners = [];

  const composer = makeEl({
    tagName: 'TEXTAREA',
    disabled: c.composerDisabled,
    readOnly: c.composerReadOnly,
    classes: c.composerClasses || [],
    style: c.composerStyle || {},
    closestHidden: c.composerClosestHidden,
  });
  composer.focus = () => { focused += 1; };

  const overlays = (c.overlays || []).map((o) => makeEl(o));
  const target = c.target ? makeEl(c.target) : makeEl({ tagName: 'DIV' });
  const activeElement = c.activeIsComposer
    ? composer
    : (c.activeElement ? makeEl(c.activeElement) : target);

  const doc = {
    activeElement,
    defaultView: {
      getComputedStyle(el) {
        return {
          display: el.style?.display || 'block',
          visibility: el.style?.visibility || 'visible',
        };
      },
    },
    querySelectorAll() { return overlays; },
    addEventListener(type, fn) {
      if (type === 'keydown') listeners.push(fn);
    },
  };

  wireTypeToFocus(composer, { doc });
  // Ensure duplicate wiring is a no-op.
  wireTypeToFocus(composer, { doc });

  const event = {
    key: c.key ?? 'a',
    keyCode: c.keyCode ?? 65,
    ctrlKey: !!c.ctrlKey,
    metaKey: !!c.metaKey,
    altKey: !!c.altKey,
    shiftKey: !!c.shiftKey,
    isComposing: !!c.isComposing,
    defaultPrevented: !!c.defaultPrevented,
    target,
    preventDefault() { prevented = true; },
  };

  for (const fn of listeners) fn(event);
  return { focused, prevented, listenerCount: listeners.length };
}

const cases = CASES_JSON;
console.log(JSON.stringify(cases.map(runCase)));
""".replace("HELPER_PATH", _HELPER_URL)


def _run(cases: list) -> list:
    js = _HARNESS.replace("CASES_JSON", json.dumps(cases))
    proc = subprocess.run(
        ["node", "--input-type=module"],
        input=js,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(_REPO),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_printable_key_focuses_composer_without_prevent_default():
    results = _run([
        {"key": "h"},
        {"key": "H", "shiftKey": True},
        {"key": "/", "target": {"tagName": "BUTTON"}},
        {"key": "e", "overlays": [{"tagName": "DIV", "classes": ["modal", "hidden"]}]},
        {"key": "e", "overlays": [{"tagName": "DIV", "classes": ["modal", "modal-minimized"]}]},
    ])
    for res in results:
        assert res == {"focused": 1, "prevented": False, "listenerCount": 1}


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_ignores_shortcuts_ime_non_printable_and_space():
    results = _run([
        {"key": "c", "ctrlKey": True},
        {"key": "k", "metaKey": True},
        {"key": "e", "altKey": True},
        {"key": "a", "ctrlKey": True, "altKey": True},
        {"key": "a", "isComposing": True},
        {"key": "a", "keyCode": 229},
        {"key": "a", "defaultPrevented": True},
        {"key": " "},
        {"key": "Enter"},
        {"key": "Escape"},
        {"key": "ArrowUp"},
        {"key": "Shift"},
    ])
    for res in results:
        assert res["focused"] == 0
        assert res["prevented"] is False


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_ignores_editable_targets_and_open_overlays():
    results = _run([
        {"key": "a", "activeIsComposer": True},
        {"key": "a", "composerDisabled": True},
        {"key": "a", "composerReadOnly": True},
        {"key": "a", "composerClosestHidden": True},
        {"key": "a", "composerStyle": {"display": "none"}},
        {"key": "a", "target": {"tagName": "INPUT"}},
        {"key": "a", "target": {"tagName": "TEXTAREA"}},
        {"key": "a", "target": {"tagName": "SELECT"}},
        {"key": "a", "target": {"tagName": "DIV", "isContentEditable": True}},
        {"key": "a", "target": {"tagName": "DIV", "attrs": {"contenteditable": "true"}}},
        {"key": "a", "target": {"tagName": "SPAN", "closestEditable": True}},
        {"key": "a", "activeElement": {"tagName": "INPUT"}},
        {"key": "a", "overlays": [{"tagName": "DIV", "classes": ["modal"]}]},
        {"key": "a", "overlays": [{"tagName": "DIV", "attrs": {"role": "dialog"}}]},
    ])
    for res in results:
        assert res["focused"] == 0
        assert res["prevented"] is False
