"""Behaviour contract for the canvas size dialog parsers.

Drives `_parseCanvasSizePrompt` and `_parsePercentSizePrompt` from
`static/js/editor/canvas-size-prompt.js` in Node over a grid of width and
height texts (whole pixels, ratios, percentages, padding, out-of-range and
invalid input) for three starting sizes.

The snapshot lives in `tests/fixtures/editor_canvas_size_parsers.json`. It
was recorded by evaluating the two declarations as they stood inside
galleryEditor.js, so a change to a bound, the ratio syntax or the rounding
shows up here.
"""

import functools
import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "static/js/editor/canvas-size-prompt.js").as_uri()
FIXTURE = ROOT / "tests/fixtures/editor_canvas_size_parsers.json"

TEXTS = [
    "", " ", "0", "1", "64", "1024", " 768 ", "8192", "8193", "-5", "1.5", "1e3",
    "abc", "16:9", "16x9", "16X9", "16×9", "4 / 3", "1.5:1", "0:5", "3:2:1",
    "100", "1000", "1001", "0.5", "100%", None,
]
STARTS = [[1024, 1024], [1920, 1080], [3, 7]]

PROBE = """
const fmt = (d) => (d ? `${d.w}x${d.h}` : null);
const out = { pixels: [], percent: [] };
for (const [iw, ih] of STARTS) {
  const px = [];
  const pc = [];
  for (const a of TEXTS) for (const b of TEXTS) {
    px.push(fmt(_parseCanvasSizePrompt(a, b, iw, ih)));
    pc.push(fmt(_parsePercentSizePrompt(a, b, iw, ih)));
  }
  out.pixels.push(px);
  out.percent.push(pc);
}
out.defaults = [fmt(_parseCanvasSizePrompt('16:9', '')), fmt(_parseCanvasSizePrompt('640', '480'))];
console.log(JSON.stringify(out));
"""


@functools.lru_cache(maxsize=None)
def _probe():
    script = (
        f"import {{ _parseCanvasSizePrompt, _parsePercentSizePrompt }} from '{MODULE}';\n"
        f"const TEXTS = {json.dumps(TEXTS)};\nconst STARTS = {json.dumps(STARTS)};\n"
        + PROBE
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


def _snapshot():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _cell(table, start, width, height):
    return table[STARTS.index(start)][TEXTS.index(width) * len(TEXTS) + TEXTS.index(height)]


def test_pixel_parser_matches_the_recorded_grid():
    got = _probe()
    assert got["pixels"] == _snapshot()["pixels"]
    assert got["defaults"] == _snapshot()["defaults"] == ["1024x576", "640x480"]


def test_percent_parser_matches_the_recorded_grid():
    assert _probe()["percent"] == _snapshot()["percent"]


def test_pixel_parser_takes_whole_pixels_within_bounds():
    pixels = _probe()["pixels"]
    assert _cell(pixels, [1024, 1024], "1024", " 768 ") == "1024x768"
    assert _cell(pixels, [1024, 1024], "1", "8192") == "1x8192"
    for bad in ("0", "8193", "-5", "1.5", "1e3", "abc", "", None):
        assert _cell(pixels, [1024, 1024], bad, "1024") is None
        assert _cell(pixels, [1024, 1024], "1024", bad) is None


def test_pixel_parser_reads_a_ratio_in_either_field_against_the_start_width():
    pixels = _probe()["pixels"]
    for ratio in ("16:9", "16x9", "16X9", "16×9"):
        assert _cell(pixels, [1920, 1080], ratio, "abc") == "1920x1080"
        assert _cell(pixels, [1920, 1080], "abc", ratio) == "1920x1080"
    assert _cell(pixels, [1024, 1024], "4 / 3", "") == "1024x768"
    assert _cell(pixels, [3, 7], "1.5:1", "") == "3x2"
    assert _cell(pixels, [1024, 1024], "0:5", "") is None
    assert _cell(pixels, [1024, 1024], "3:2:1", "") is None


def test_percent_parser_scales_the_start_size_and_rejects_out_of_range():
    percent = _probe()["percent"]
    assert _cell(percent, [1920, 1080], "100", "100") == "1920x1080"
    assert _cell(percent, [1920, 1080], "1", "1000") == "19x8192"
    assert _cell(percent, [3, 7], "1", "1") == "1x1"
    for bad in ("0", "0.5", "1001", "-5", "abc", "100%", "16:9"):
        assert _cell(percent, [1024, 1024], bad, "100") is None
    assert _cell(percent, [1024, 1024], "", "100") is None
