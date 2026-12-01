"""Quick Edit support for the Photoshop Filter menu's specialty filters.

The `filters.apply {id}` control op already carried the full Filter-menu alias
map (pixelate, emboss, twirl, pinch, spherize, ripple, solarize, find-edges,
crystallize, noise, despeckle, unsharp mask, ...), but the Quick Edit client
fast path never routed them, so "pixelate the image" fell through to
"No built-in quick action matched". These tests pin the new deterministic
branch in `_executeQuickEditLocal` (editor/quick-edit/quick-edit.js).
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTROL_COMMANDS = (ROOT / "static" / "js" / "editor" / "control-commands.js").read_text(encoding="utf-8")
QUICK_EDIT = (ROOT / "static" / "js" / "editor" / "quick-edit" / "quick-edit.js").read_text(encoding="utf-8")
COVERAGE = (ROOT / "docs" / "QUICKEDIT_COVERAGE.md").read_text(encoding="utf-8")


def test_specialty_filter_branch_exists():
    assert "// --- Filter menu: specialty filters (deterministic, no model call) ---" in QUICK_EDIT
    assert "const hit = SPECIALTY_FILTERS.find(([re]) => (re ? re.test(p) : _specNoise));" in QUICK_EDIT
    assert "_runQuickControlOp('filters.apply', { id: hit[1] });" in QUICK_EDIT
    assert "_setAiCommandStatus(`Applied the ${hit[2]} filter.`, 'done');" in QUICK_EDIT


def test_specialty_filter_maps_every_id():
    for filter_id in (
        "unsharp-mask",
        "pixelate-mosaic",
        "pixelate-crystallize",
        "stylize-emboss",
        "stylize-find-edges",
        "stylize-solarize",
        "distort-twirl",
        "distort-pinch",
        "distort-spherize",
        "distort-ripple",
        "noise-despeckle",
        "noise-add",
    ):
        assert f"'{filter_id}'" in CONTROL_COMMANDS, filter_id


def test_noise_requires_an_adding_verb():
    assert "\\b(?:add|apply|give|more)\\b[^.]*\\b(?:film\\s+)?(?:noise|grain)\\b" in QUICK_EDIT
    assert "|| /\\bfilm\\s+grain\\b/.test(p);" in QUICK_EDIT


def test_filter_branch_guards_against_generative_and_ordering():
    assert "if (hit && !_looksGenerative(p)) {" in QUICK_EDIT
    vignette_idx = QUICK_EDIT.index("// Vignette / darken-edges.")
    filter_idx = QUICK_EDIT.index("// --- Filter menu: specialty filters (deterministic, no model call) ---")
    punch_idx = QUICK_EDIT.index('// "punchy / pop" → vibrance')
    assert vignette_idx < filter_idx < punch_idx


def test_filters_apply_implements_every_id():
    apply_idx = CONTROL_COMMANDS.index("'filters.apply': {")
    block = CONTROL_COMMANDS[apply_idx:apply_idx + 4000]
    for filter_id in (
        "unsharp-mask",
        "pixelate-mosaic",
        "pixelate-crystallize",
        "stylize-emboss",
        "stylize-find-edges",
        "stylize-solarize",
        "distort-twirl",
        "distort-pinch",
        "distort-spherize",
        "distort-ripple",
        "noise-despeckle",
        "noise-add",
    ):
        assert filter_id in block, filter_id


def test_coverage_row_marked_ok():
    assert "| Filter → every filter (30+) | \"pixelate the image\" | `filters.apply` | ✔ | ✔ | ✔ | OK" in COVERAGE
