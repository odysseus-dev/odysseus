"""Symmetry painting, History Brush source, Magic Eraser and layer search."""
import json
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDITOR = ROOT / "static/js/editor"


def run_node(body: str):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", textwrap.dedent(body)],
        cwd=ROOT, text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def _uri(name: str) -> str:
    return json.dumps((EDITOR / name).as_uri())


def test_symmetry_mirrors_around_the_document_centre():
    got = run_node(f"""
    import {{ symmetryPoints }} from {_uri('paint-symmetry.js')};
    const size = {{ width: 100, height: 60 }};
    const at = (mode, extra = {{}}) => symmetryPoints({{ x: 10, y: 20 }}, mode, {{ ...size, ...extra }})
      .map(p => [Math.round(p.x), Math.round(p.y)]);
    console.log(JSON.stringify({{
      off: at('off'), unknown: at('nonsense'), vertical: at('vertical'), horizontal: at('horizontal'),
      both: at('both'), pixel: at('vertical', {{ pixel: true }}),
      half: at('radial', {{ segments: 2 }}), many: at('radial', {{ segments: 99 }}).length,
    }}));
    """)
    assert got["off"] == got["unknown"] == [[10, 20]]
    assert got["vertical"] == [[10, 20], [90, 20]]
    assert got["horizontal"] == [[10, 20], [10, 40]]
    assert got["both"] == [[10, 20], [90, 20], [10, 40], [90, 40]]
    assert got["pixel"] == [[10, 20], [89, 20]]
    assert got["half"] == [[10, 20], [90, 40]]
    assert got["many"] == 24


def test_history_brush_uses_the_oldest_version_of_the_layer():
    got = run_node(f"""
    import {{ historySourceFor }} from {_uri('history-brush.js')};
    const image = (width, tag) => ({{ width, height: 2, tag }});
    const layer = {{ id: 'b', canvas: {{ width: 2, height: 2 }} }};
    const entry = (id, imageData) => ({{ layers: [{{ id, imageData }}] }});
    const pick = undoStack => {{
      const r = historySourceFor({{ undoStack }}, layer);
      return r.error ? 'error' : r.imageData.tag;
    }};
    console.log(JSON.stringify([
      pick([entry('a', image(2, 'other')), entry('b', image(2, 'first')), entry('b', image(2, 'later'))]),
      pick([]), pick([entry('b', image(9, 'resized'))]),
    ]));
    """)
    assert got == ["first", "error", "error"]


def test_history_brush_mixes_back_exact_pixels():
    got = run_node(f"""
    import {{ blendTowards }} from {_uri('history-brush.js')};
    const red = () => new Uint8ClampedArray(Array(9).fill([255,0,0,255]).flat());
    const old = new Uint8ClampedArray(Array(9).fill([10,20,30,255]).flat());
    const brush = {{ cx: 1.5, cy: 1.5, radius: 9, core: 0.99, alpha: 1 }};
    const full = red(); for (let n = 0; n < 5; n++) blendTowards(full, old, 3, 3, brush);
    const clear = red(); blendTowards(clear, new Uint8ClampedArray(36), 3, 3, brush);
    const locked = red(); blendTowards(locked, new Uint8ClampedArray(36), 3, 3, {{ ...brush, keepAlpha: true }});
    const small = red(); blendTowards(small, old, 3, 3, {{ ...brush, radius: 0.9 }});
    console.log(JSON.stringify({{ full: [...full] + '' === [...old] + '', clear: clear[3], locked: locked[3],
      corner: [...small.slice(0, 4)], centre: [...small.slice(16, 20)] }}));
    """)
    assert got == {"full": True, "clear": 0, "locked": 255, "corner": [255, 0, 0, 255], "centre": [10, 20, 30, 255]}


def test_magic_eraser_clears_only_the_connected_colour():
    got = run_node(f"""
    import {{ floodFillImageData }} from {_uri('tools/bucket.js')};
    const row = [[255,255,255,255],[250,250,250,255],[0,0,0,255],[255,255,255,255]];
    const data = new Uint8ClampedArray(row.flat());
    const count = floodFillImageData(data, 4, 1, 0, 0, [0,0,0], {{ tolerance: 10, erase: true }});
    const again = floodFillImageData(data, 4, 1, 0, 0, [0,0,0], {{ tolerance: 10, erase: true }});
    console.log(JSON.stringify({{ count, again, alpha: [0,1,2,3].map(i => data[i * 4 + 3]) }}));
    """)
    assert got == {"count": 2, "again": 0, "alpha": [0, 0, 255, 255]}


def test_layer_search_matches_name_text_and_kind():
    got = run_node(f"""
    import {{ layerFilterActive, layerMatchesFilter }} from {_uri('layer-filter.js')};
    const layers = [
      {{ name: 'Sky', kind: 'raster' }}, {{ name: 'Title', kind: 'text', text: {{ content: 'Hello sky' }} }},
      {{ name: 'Old', visible: false, masks: [{{}}] }},
    ];
    const find = filter => layers.filter(l => layerMatchesFilter(l, filter)).map(l => l.name);
    console.log(JSON.stringify({{
      word: find({{ query: 'SKY' }}), both: find({{ query: 'sky', kind: 'text' }}),
      pixel: find({{ kind: 'raster' }}), hidden: find({{ kind: 'hidden' }}), masked: find({{ kind: 'masked' }}),
      active: [layerFilterActive({{}}), layerFilterActive({{ query: ' ' }}), layerFilterActive({{ kind: 'text' }})],
    }}));
    """)
    assert got["word"] == ["Sky", "Title"]
    assert got["both"] == ["Title"]
    assert got["pixel"] == ["Sky", "Old"]
    assert got["hidden"] == got["masked"] == ["Old"]
    assert got["active"] == [False, False, True]


def test_hard_sampled_stamps_keep_a_visible_core():
    source = (EDITOR / "stroke-pipeline.js").read_text(encoding="utf-8")
    assert "Math.min(0.99, 1 - softness / 300)" in source
    assert source.count("stampCore(") == 4
