"""Blend If hides a layer by its own brightness or by what lies below it."""
import json
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDITOR = ROOT / "static/js/editor"


def run_node(body: str):
    script = f"import * as lib from {json.dumps((EDITOR / 'blend-if.js').as_uri())};\n" + textwrap.dedent(body)
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=ROOT, text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def test_settings_that_hide_nothing_are_not_kept():
    assert run_node("""
        console.log(JSON.stringify([null, {}, { soft: 50 }, { layerDark: 0, belowBright: 255 }, 'x']
          .map(lib.normalizeBlendIf)));
    """) == [None] * 5


def test_settings_are_bounded():
    assert run_node("console.log(JSON.stringify(lib.normalizeBlendIf({ layerDark: -5, belowDark: 900, soft: 'x' })))") == {
        "layerDark": 0, "layerBright": 255, "belowDark": 255, "belowBright": 255, "soft": 20,
    }


def test_alpha_follows_the_layer_and_what_is_below():
    got = run_node("""
        const grey = (...values) => Uint8ClampedArray.from(values.flatMap(([v, a = 255]) => [v, v, v, a]));
        const alpha = (layer, below, settings) => {
          const data = lib.applyBlendIf(grey(...layer), grey(...below), lib.normalizeBlendIf(settings));
          return [3, 7, 11].map(i => data[i]);
        };
        const mid = [[128], [128], [128]];
        console.log(JSON.stringify({
          own: alpha([[10], [110], [250]], mid, { layerDark: 100, layerBright: 200, soft: 20 }),
          below: alpha(mid, [[10], [110], [250]], { belowDark: 100, soft: 20 }),
          hard: alpha(mid, [[99], [100], [101]], { belowDark: 100, soft: 0 }),
          nothingBelow: alpha(mid, [[10, 0], [10, 0], [10, 255]], { belowDark: 100, soft: 20 }),
        }));
    """)
    assert got == {"own": [0, 128, 0], "below": [0, 128, 255], "hard": [0, 255, 255], "nothingBelow": [255, 255, 0]}


def test_every_copy_of_a_layer_keeps_the_settings():
    for name, count in (("history.js", 2), ("document-codec.js", 2), ("draft-restore.js", 1), ("layer-panel.js", 1)):
        source = (EDITOR / name).read_text()
        assert source.count("blendIf: ") + source.count(".blendIf = ") == count, name
    merge = (EDITOR / "wire-merge-buttons.js").read_text()
    assert merge.count(".blendIf = null;") == merge.count(".blendMode = 'source-over';")


def test_properties_follow_the_selected_layer():
    host = (EDITOR / "layer-panel-host.js").read_text()
    selected = host.split("onSelectLayer: () => {", 1)[1].split("},", 1)[0]
    assert "_scheduleSidePanelRefresh()" in selected
    assert "studioPanels.refresh()" in (ROOT / "static/js/galleryEditor.js").read_text()
