"""The user's own editor settings: tool keys, undo steps and View menu choices."""
import json
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDITOR = ROOT / "static/js/editor"


def run_node(body: str):
    script = f"""
    import * as prefs from {json.dumps((EDITOR / 'preferences.js').as_uri())};
    const box = {{}};
    const storage = {{ getItem: k => box[k] ?? null, setItem: (k, v) => {{ box[k] = v; }} }};
    """ + body
    result = subprocess.run(
        ["node", "--input-type=module", "-e", textwrap.dedent(script)],
        cwd=ROOT, text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def test_a_new_key_is_taken_from_the_tool_that_had_it():
    got = run_node("""
    const first = prefs.setToolKey('historybrush', 'b', storage);
    const keys = prefs.toolKeys(prefs.loadPreferences(storage));
    prefs.setToolKey('brush', 'B', storage);
    const back = prefs.toolKeys(prefs.loadPreferences(storage));
    console.log(JSON.stringify({ first, history: keys.historybrush, brush: keys.brush ?? null,
      brushBack: back.brush, historyBack: back.historybrush ?? null }));
    """)
    assert got == {"first": {"previousOwner": "brush"}, "history": "B", "brush": None, "brushBack": "B", "historyBack": None}


def test_keys_the_editor_already_uses_are_refused_with_the_reason():
    got = run_node("""
    console.log(JSON.stringify([prefs.setToolKey('pixel', 'q', storage), prefs.toolKeyProblem('5'),
      prefs.toolKeyProblem('n'), prefs.toolKeys(prefs.loadPreferences(storage)).pixel ?? null]));
    """)
    assert got[0]["error"].startswith("Q is used for Quick Mask.")
    assert got[1:] == ["Press a single letter.", "", None]


def test_damaged_settings_fall_back_to_the_defaults():
    got = run_node("""
    const read = text => { box[prefs.PREFERENCES_KEY] = text; return prefs.loadPreferences(storage); };
    console.log(JSON.stringify([read('{nope'), read('[1]'),
      read(JSON.stringify({ keys: { brush: 'Q', pixel: 'N' }, undoSteps: 9999, view: { gridSize: 99999, gridVisible: 'yes', snapEnabled: true } }))]));
    """)
    empty = {"keys": {}, "undoSteps": 30, "view": {}}
    assert got == [empty, empty, {"keys": {"pixel": "N"}, "undoSteps": 30, "view": {"gridSize": 1000, "snapEnabled": True}}]


def test_more_undo_steps_get_more_memory_and_reset_restores_everything():
    got = run_node("""
    prefs.savePreferences({ undoSteps: 120 }, storage);
    const limits = prefs.undoLimits(prefs.loadPreferences(storage));
    prefs.rememberView({ gridVisible: true, gridSize: 8, rulersVisible: false, snapEnabled: false, snapToGrid: false }, storage);
    const view = prefs.loadPreferences(storage).view;
    prefs.resetPreferences(storage);
    console.log(JSON.stringify({ limits, grid: view.gridSize, after: prefs.loadPreferences(storage) }));
    """)
    assert got == {"limits": {"entries": 120, "bytes": 768 * 1024 * 1024}, "grid": 8, "after": {"keys": {}, "undoSteps": 30, "view": {}}}
