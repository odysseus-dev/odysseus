"""Behaviour contract for the image editor's Filter menu command catalog.

Drives `static/js/editor/filters/filter-commands.js` in Node with stub
coordinator functions. Each command must open the live filter dialog with
the same title, label, parameters and renderer as before, the four local
renderers must produce the same pixels, and the edge feather command must
keep its lock check, undo label and output.

The catalog snapshot lives in `tests/fixtures/editor_filter_commands.json`.
It was recorded from the code as it stood inside galleryEditor.js, so a
change to any menu label, slider range or default shows up here.
"""

import json
import subprocess
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "static/js/editor/filters/filter-commands.js").as_uri()
EFFECTS = (ROOT / "static/js/editor/filters/effects.js").as_uri()
BLUR = (ROOT / "static/js/editor/filters/blur.js").as_uri()
EDGE = (ROOT / "static/js/editor/filters/edge-feather.js").as_uri()
FIXTURE = ROOT / "tests/fixtures/editor_filter_commands.json"

PRELUDE = """
globalThis.ImageData = class ImageData {
  constructor(data, width, height) { this.data = data; this.width = width; this.height = height; }
};
// Minimal 2D canvas: a pixel buffer plus a log of drawImage calls.
function makeCanvas(width, height, fill) {
  const canvas = { width, height, draws: [], data: new Uint8ClampedArray(width * height * 4) };
  if (fill) for (let i = 0; i < canvas.data.length; i += 1) canvas.data[i] = fill(i);
  const ctx = {
    canvas,
    getImageData: (x, y, w, h) => new ImageData(new Uint8ClampedArray(canvas.data), w, h),
    putImageData: (img) => { canvas.data = new Uint8ClampedArray(img.data); },
    clearRect: () => { canvas.data = new Uint8ClampedArray(canvas.width * canvas.height * 4); canvas.draws.push(['clear']); },
    drawImage: (src, x, y) => { canvas.draws.push(['draw', src === undefined ? null : (src.tag || 'canvas'), x, y]); },
  };
  canvas.getContext = () => ctx;
  return canvas;
}
globalThis.document = { createElement: () => makeCanvas(0, 0) };
const hash = (bytes) => {
  let h = 2166136261 >>> 0;
  for (let i = 0; i < bytes.length; i += 1) { h ^= bytes[i]; h = Math.imul(h, 16777619) >>> 0; }
  return h.toString(16).padStart(8, '0');
};
// Deterministic 9x7 RGBA source with a transparent corner.
const W = 9, H = 7;
const source = () => {
  const c = makeCanvas(W, H, (i) => {
    const px = i >> 2, ch = i & 3, x = px % W, y = Math.floor(px / W);
    if (ch === 3) return (x < 2 && y < 2) ? 0 : 255;
    return (x * 37 + y * 53 + ch * 91 + ((x * y) % 5) * 29) % 256;
  });
  c.tag = 'snap';
  return c;
};

const calls = [];
let canMutate = true;
const saved = [];
const deps = {
  _applyLiveBlur: (opts) => { calls.push(opts); },
  _saveState: (label) => { saved.push(label); },
  _canMutateLayerPixels: async (layer, action) => { saved.push(`check:${action}`); return canMutate; },
};
"""


def _run(body):
    script = textwrap.dedent(
        f"""
        import {{ createFilterCommands }} from '{MODULE}';
        import * as effects from '{EFFECTS}';
        import * as blur from '{BLUR}';
        import {{ edgeFeather }} from '{EDGE}';
        {PRELUDE}
        const commands = createFilterCommands(deps);
        const rendererName = (fn) => {{
          for (const [name, value] of Object.entries(effects)) if (value === fn) return `effects.${{name}}`;
          for (const [name, value] of Object.entries(blur)) if (value === fn) return `blur.${{name}}`;
          return `local.${{fn.name}}`;
        }};
        const catalog = () => Object.keys(commands).filter(k => k !== '_applyEdgeFeather').map((name) => {{
          calls.length = 0;
          const ret = commands[name]();
          if (calls.length !== 1) throw new Error(`${{name}} called the live dialog ${{calls.length}} times`);
          const {{ renderer, ...rest }} = calls[0];
          return {{ name, returns: ret === undefined ? 'undefined' : typeof ret, ...rest, renderer: rendererName(renderer) }};
        }});
        const localRenderer = (name) => {{
          calls.length = 0;
          commands[name]();
          return calls[0].renderer;
        }};
        {body}
        """
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_factory_returns_the_same_command_names_as_the_snapshot():
    snapshot = json.loads(FIXTURE.read_text())
    names = _run("console.log(JSON.stringify(Object.keys(commands)));")
    assert names == [entry["name"] for entry in snapshot["commands"]] + ["_applyEdgeFeather"]
    assert len(names) == 58


def test_every_command_opens_the_live_dialog_exactly_as_before():
    snapshot = json.loads(FIXTURE.read_text())
    catalog = _run("console.log(JSON.stringify(catalog()));")
    assert catalog == snapshot["commands"]


def test_titles_match_undo_labels_and_renderers_are_shared_modules():
    catalog = _run("console.log(JSON.stringify(catalog()));")
    local = {entry["renderer"] for entry in catalog if entry["renderer"].startswith("local.")}
    assert local == {"local._offset", "local._boxBlur", "local._surfaceBlur", "local._glowingEdges"}
    for entry in catalog:
        assert entry["title"] == entry["label"], entry["name"]
        assert entry["params"], entry["name"]


def test_local_renderers_produce_the_recorded_pixels():
    snapshot = json.loads(FIXTURE.read_text())
    out = _run(
        """
        const result = {};
        const run = (cmd, values) => {
          const dst = makeCanvas(W, H);
          localRenderer(cmd)(source(), values, dst.getContext());
          return { pixels: hash(dst.data), draws: dst.draws };
        };
        result.boxBlur = run('_applyBoxBlur', { radius: 2 });
        result.boxBlurZero = run('_applyBoxBlur', { radius: 0 });
        result.surfaceBlur = run('_applySurfaceBlur', { radius: 2, threshold: 100 });
        result.glowingEdges = run('_applyGlowingEdges', { amount: 100 });
        result.offset = run('_applyOffset', { dx: 12, dy: -3 });
        result.source = hash(source().data);
        console.log(JSON.stringify(result));
        """
    )
    assert out == snapshot["localRenderers"]
    # Radius 0 is a straight copy of the source.
    assert out["boxBlurZero"]["pixels"] == out["source"]
    assert out["boxBlur"]["pixels"] != out["source"]
    assert out["surfaceBlur"]["pixels"] not in (out["source"], out["boxBlur"]["pixels"])
    # Offset wraps: 12 % 9 = 3 and -3 mod 7 = 4, drawn four times around the seam.
    assert out["offset"]["draws"] == [
        ["clear"],
        ["draw", "snap", 3, 4], ["draw", "snap", -6, 4],
        ["draw", "snap", 3, -3], ["draw", "snap", -6, -3],
    ]


def test_edge_feather_checks_the_lock_saves_undo_and_writes_the_feathered_pixels():
    snapshot = json.loads(FIXTURE.read_text())
    out = _run(
        """
        const result = {};
        for (const hardDelete of [false, true]) {
          saved.length = 0;
          const layer = { canvas: source() };
          layer.ctx = layer.canvas.getContext();
          const expected = new ImageData(new Uint8ClampedArray(layer.canvas.data), W, H);
          edgeFeather(expected, 3, hardDelete);
          const ok = await commands._applyEdgeFeather(layer, 3, hardDelete);
          result[hardDelete ? 'delete' : 'feather'] = {
            ok, saved: [...saved], pixels: hash(layer.canvas.data),
            matchesEdgeFeather: hash(layer.canvas.data) === hash(expected.data),
          };
        }
        canMutate = false;
        saved.length = 0;
        const locked = { canvas: source() };
        locked.ctx = locked.canvas.getContext();
        const before = hash(locked.canvas.data);
        const ok = await commands._applyEdgeFeather(locked, 3, false);
        result.locked = { ok, saved: [...saved], unchanged: hash(locked.canvas.data) === before };
        console.log(JSON.stringify(result));
        """
    )
    assert out == snapshot["edgeFeather"]
    assert out["feather"]["saved"] == ["check:feathering pixels", "Feather edges"]
    assert out["delete"]["saved"] == ["check:feathering pixels", "Delete edges"]
    assert out["feather"]["matchesEdgeFeather"] and out["delete"]["matchesEdgeFeather"]
    assert out["locked"] == {"ok": False, "saved": ["check:feathering pixels"], "unchanged": True}
