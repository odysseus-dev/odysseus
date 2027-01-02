"""A theme set from chat applies its background idempotently without re-running initThemeUI."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "static" / "js" / "chatStream.js"

STUBS = """
const calls = [];
globalThis.document = { addEventListener() {} };
globalThis.window = globalThis;
const uiModule = {}, Storage = {}, sessionModule = {}, documentModule = {};
const themeModule = {
  THEMES: { dark: { bg: '#282c34' } },
  getCustomThemes: () => ({ night: { bg: '#112233', bgPattern: 'embers' } }),
  applyThemeSelection: (name, colors) => calls.push(['applyThemeSelection', name, colors || null]),
  applyColors: (colors) => calls.push(['applyColors', colors.bg]),
  save: (name, colors, opts) => calls.push(['save', name, opts ? opts.bgPattern : null]),
  initThemeUI: () => calls.push(['initThemeUI']),
};
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
@pytest.mark.parametrize("name, expected_name", [("dark", "dark"), ("night", "night"), ("chatgpt", "gpt")])
def test_theme_event_uses_idempotent_apply_theme_selection_without_init_theme_ui(tmp_path, name, expected_name):
    source = re.sub(r"^import .*$", "", SOURCE.read_text(encoding="utf-8"), flags=re.M)
    script = tmp_path / "theme_event.mjs"
    event = json.dumps({"ui_event": "set_theme", "theme_name": name})
    script.write_text(f"{STUBS}{source}\nhandleUIControl({event});\nconsole.log(JSON.stringify(calls));\n",
                      encoding="utf-8")
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [["applyThemeSelection", expected_name, None]]


THEME_SOURCE = Path(__file__).resolve().parents[1] / "static" / "js" / "theme.js"


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_apply_theme_selection_updates_theme_user_grid_controls_and_resets_bg(tmp_path):
    raw = THEME_SOURCE.read_text(encoding="utf-8")
    stripped = re.sub(r"^import .*$", "", raw, flags=re.M)
    stripped = re.sub(r"^export\s+default\s+.*$", "", stripped, flags=re.M)
    stripped = re.sub(r"^export\s+", "", stripped, flags=re.M)
    harness = r"""
const saved = {};
const bodyClasses = new Set();
const styleProps = {};
function makeClassList(initial = []) {
  const s = new Set(initial);
  return {
    add: (...c) => c.forEach(x => s.add(x)),
    remove: (...c) => c.forEach(x => s.delete(x)),
    toggle: (c, on) => { if (on) s.add(c); else s.delete(c); },
    contains: (c) => s.has(c),
    toArray: () => [...s],
  };
}
function makeSwatch(name, active) {
  return { dataset: { theme: name }, classList: makeClassList(active ? ['theme-swatch', 'active'] : ['theme-swatch']) };
}
const darkSw = makeSwatch('dark', false);
const oceanSw = makeSwatch('ocean', false);
const nightSw = makeSwatch('night', true);
const elements = {
  'themeGrid': { querySelectorAll: () => [darkSw, oceanSw] },
  'themeUserGrid': { querySelectorAll: () => [nightSw] },
  'theme-font-select': { value: '' },
  'theme-density-select': { value: '' },
  'theme-bg-pattern-select': { value: 'embers' },
  'theme-bg-effect-color': { value: '#ff0000' },
  'theme-bg-intensity': { value: '50' },
  'theme-bg-size': { value: '50' },
  'theme-bg-speed': { value: '50' },
  'theme-frosted-toggle': { checked: true },
};
const Storage = {
  getJSON: (k, d) => {
    if (k === 'odysseus-custom-themes') return { night: { bg: '#112233', panel: '#223344', fg: '#eeeeee', border: '#334455', red: '#ff5555', bgPattern: 'embers', bgEffectColor: '#ffaa00', bgEffectIntensity: 0.4, frosted: true } };
    return saved[k] ?? d;
  },
  setJSON: (k, v) => { saved[k] = v; },
};
const uiModule = {};
const hexToRgb = (hex) => {
  const m = String(hex || '').replace('#', '').match(/^([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i);
  return m ? { r: parseInt(m[1], 16), g: parseInt(m[2], 16), b: parseInt(m[3], 16) } : null;
};
const runBgEffect = () => {};
const bgChance = () => false;
const bgCount = (n) => n;
const bgFade = (v) => v;
const initColorPickers = () => {};
const attachColorPicker = () => {};
const makeWindowDraggable = () => {};
const snapModalToZone = () => {};
const restoreMinimizedModal = () => {};
const showModal = () => {};
const hideModal = () => {};
globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });
globalThis.window = {
  location: { pathname: '/' },
  devicePixelRatio: 1,
  addEventListener() {},
  removeEventListener() {},
  innerWidth: 1024,
  innerHeight: 768,
  dispatchEvent() {},
};
const fakeCtx = new Proxy({}, { get: (_, p) => p === 'createRadialGradient' ? () => ({ addColorStop() {} }) : () => {} });
globalThis.document = {
  readyState: 'loading',
  addEventListener() {},
  getElementById: (id) => elements[id] || null,
  querySelectorAll: () => [],
  querySelector: () => null,
  createElement: () => ({ style: {}, dataset: {}, classList: makeClassList(), setAttribute() {}, remove() {}, getContext: () => fakeCtx }),
  head: { appendChild() {} },
  documentElement: {
    classList: makeClassList(),
    style: { setProperty: (k, v) => { styleProps[k] = v; }, removeProperty: (k) => { delete styleProps[k]; } },
  },
  body: { classList: makeClassList(['bg-pattern-embers', 'theme-frosted']), firstChild: null, appendChild() {}, prepend() {}, insertBefore() {}, style: { setProperty() {}, removeProperty() {} } },
};
"""
    footer = r"""
const bad = applyThemeSelection('constructor');
const toDark = applyThemeSelection('dark');
const afterDark = {
  darkActive: darkSw.classList.contains('active'),
  oceanActive: oceanSw.classList.contains('active'),
  nightActive: nightSw.classList.contains('active'),
  pattern: elements['theme-bg-pattern-select'].value,
  bodyEmbers: document.body.classList.contains('bg-pattern-embers'),
  frosted: elements['theme-frosted-toggle'].checked,
  bodyFrosted: document.body.classList.contains('theme-frosted'),
  savedName: saved['odysseus-theme'] && saved['odysseus-theme'].name,
  savedPattern: saved['odysseus-theme'] && saved['odysseus-theme'].bgPattern || null,
};
const toOcean = applyThemeSelection('ocean');
const afterOcean = {
  darkActive: darkSw.classList.contains('active'),
  oceanActive: oceanSw.classList.contains('active'),
  nightActive: nightSw.classList.contains('active'),
  pattern: elements['theme-bg-pattern-select'].value,
  bodyStarfield: document.body.classList.contains('bg-pattern-starfield-depth'),
  savedName: saved['odysseus-theme'] && saved['odysseus-theme'].name,
  savedPattern: saved['odysseus-theme'] && saved['odysseus-theme'].bgPattern || null,
};
const toNight = applyThemeSelection('night');
const afterNight = {
  darkActive: darkSw.classList.contains('active'),
  oceanActive: oceanSw.classList.contains('active'),
  nightActive: nightSw.classList.contains('active'),
  pattern: elements['theme-bg-pattern-select'].value,
  intensity: elements['theme-bg-intensity'].value,
  bodyEmbers: document.body.classList.contains('bg-pattern-embers'),
  frosted: elements['theme-frosted-toggle'].checked,
  bodyFrosted: document.body.classList.contains('theme-frosted'),
  savedName: saved['odysseus-theme'] && saved['odysseus-theme'].name,
  savedPattern: saved['odysseus-theme'] && saved['odysseus-theme'].bgPattern || null,
};
console.log(JSON.stringify({ bad, toDark, afterDark, toOcean, afterOcean, toNight, afterNight }));
"""
    script = tmp_path / "apply_theme_selection.mjs"
    script.write_text(harness + stripped + footer, encoding="utf-8")
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["bad"] is False
    assert out["toDark"] is True
    assert out["afterDark"]["darkActive"] is True
    assert out["afterDark"]["oceanActive"] is False
    assert out["afterDark"]["nightActive"] is False
    assert out["afterDark"]["pattern"] == "none"
    assert out["afterDark"]["bodyEmbers"] is False
    assert out["afterDark"]["frosted"] is False
    assert out["afterDark"]["bodyFrosted"] is False
    assert out["afterDark"]["savedName"] == "dark"
    assert out["afterDark"]["savedPattern"] is None
    assert out["toOcean"] is True
    assert out["afterOcean"]["darkActive"] is False
    assert out["afterOcean"]["oceanActive"] is True
    assert out["afterOcean"]["nightActive"] is False
    assert out["afterOcean"]["pattern"] == "starfield-depth"
    assert out["afterOcean"]["bodyStarfield"] is True
    assert out["afterOcean"]["savedName"] == "ocean"
    assert out["afterOcean"]["savedPattern"] == "starfield-depth"
    assert out["toNight"] is True
    assert out["afterNight"]["darkActive"] is False
    assert out["afterNight"]["oceanActive"] is False
    assert out["afterNight"]["nightActive"] is True
    assert out["afterNight"]["pattern"] == "embers"
    assert out["afterNight"]["intensity"] == "40"
    assert out["afterNight"]["bodyEmbers"] is True
    assert out["afterNight"]["frosted"] is True
    assert out["afterNight"]["bodyFrosted"] is True
    assert out["afterNight"]["savedName"] == "night"
    assert out["afterNight"]["savedPattern"] == "embers"
