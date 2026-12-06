"""Behaviour contract for the Quick Edit suggestion catalog and matchers.

Drives `static/js/editor/quick-edit/quick-edit.js` in Node with stub
coordinator functions. The tool and command catalog, `_matchTool`,
`_matchAiCommandSuggestions` and the recent-prompt helpers must give the
same answers as before. The starter prompt examples were intentionally
removed from the quick-edit box.

The snapshot lives in `tests/fixtures/editor_quick_edit_contract.json`. It
was recorded from these declarations as they stood inside galleryEditor.js,
so a change to a label, an alias, the ranking or the recent-prompt cap shows
up here.
"""

import functools
import json
import subprocess
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "static/js/editor/quick-edit/quick-edit.js").as_uri()
FIXTURE = ROOT / "tests/fixtures/editor_quick_edit_contract.json"

DEPS = [
    "flatten", "_saveState", "createLayer", "composite", "_renderLayerPanel",
    "_openCookbookForDependency", "_openCookbookForImg2img", "_fitZoom",
    "_editorSessionSignal", "_onEditorSessionEnd", "_runQuickControlOp",
    "_layerReorderDirection", "_detectAdjustmentType", "activeLayer",
    "_findColorPoint", "_namedRgb", "_reselectSelection", "_saveNamedSelection",
    "_loadNamedSelection", "_selectionMaskAsDocument", "_rerenderTextLayer",
    "_selectionBounds", "_contentBounds", "_startSelectionTransform",
    "_isGenOfflineMsg", "uiModule",
]

PROBE = """
        const store = new Map();
        globalThis.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => { store.set(k, String(v)); }, removeItem: (k) => { store.delete(k); } };
        const hash = (s) => { let h = 2166136261 >>> 0; for (let i = 0; i < s.length; i += 1) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619) >>> 0; } return h.toString(16).padStart(8, '0'); };
        const deps = Object.fromEntries(DEPS.map((name) => [name, () => { throw new Error(`unexpected call to ${name}`); }]));
        const qe = createQuickEdit(deps);
        // expects: qe = { _QUICK_EDIT_CATALOG, _matchTool, _matchAiCommandSuggestions, _getRecentPrompts, _pushRecentPrompt }, store (localStorage backing Map)
        const out = {};
        out.catalog = qe._QUICK_EDIT_CATALOG.map((i) => ({ label: i.label, insert: i.insert, hint: i.hint, kind: i.kind, toolId: i.toolId || null, toolAction: i.toolAction || null, aliases: i.aliases || [], icon: i.icon ? hash(i.icon) : '' }));
        out.examplesRemoved = typeof qe._AI_EXAMPLE_PROMPTS === 'undefined';
        const toolQueries = [];
        for (const i of qe._QUICK_EDIT_CATALOG) if (i.toolId) toolQueries.push(i.label, i.label.toUpperCase(), i.toolId, `use the ${i.label.toLowerCase()} tool`, `switch to ${i.toolId}`, `select ${i.label.toLowerCase()}`, `pick the ${i.toolId} brush`);
        toolQueries.push('', '   ', null, 'make it brighter', 'use the magic tool', 'apply sepia', 'open the pod bay doors', 'Brush', 'switch to   brush', 'remove background');
        out.matchTool = toolQueries.map((q) => [q, qe._matchTool(q)]);
        const sugQueries = ['', ' ', 'u', 'un', 'ro', 'rot', 'flip', 'fill', 'f', 'b', 'bl', 'layer', 'merge', 'ai', 'remove', 'up', '2x', 'face', 'style', 'harm', 'blend', 'clean up', 'x', 'zzz', 'BRUSH', ' eraser ', 'cut out', 'e', 'a', 's', 'c', 't', 'm', 'l', 'p', 'h', 'd', 'g', 'r'];
        out.suggestions = sugQueries.map((q) => [q, qe._matchAiCommandSuggestions(q).map((i) => i.label + '|' + i.kind)]);
        const recent = [];
        store.clear();
        recent.push(['empty', qe._getRecentPrompts()]);
        for (const p of ['first', '  second  ', '', '   ', null, 'FIRST', 'third', 'a', 'b', 'c', 'd', 'e', 'f', 'g', 'Second']) { qe._pushRecentPrompt(p); recent.push([p, qe._getRecentPrompts(), store.get('ge-ai-command-recent') || null]); }
        store.set('ge-ai-command-recent', '{"not":"an array"}'); recent.push(['object', qe._getRecentPrompts()]);
        store.set('ge-ai-command-recent', 'not json'); recent.push(['garbage', qe._getRecentPrompts()]);
        store.set('ge-ai-command-recent', JSON.stringify(['ok', 3, '', '  ', null, 'two', 'x1', 'x2', 'x3', 'x4', 'x5', 'x6', 'x7'])); recent.push(['mixed', qe._getRecentPrompts()]);
        out.recent = recent;
        console.log(JSON.stringify(out));
"""


@functools.lru_cache(maxsize=None)
def _probe():
    script = textwrap.dedent(
        f"""
        import {{ createQuickEdit }} from '{MODULE}';
        const DEPS = {json.dumps(DEPS)};
        """
    ) + textwrap.dedent(PROBE)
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
    return json.loads(FIXTURE.read_text())


def test_catalog_lists_every_tool_then_every_command_as_before():
    catalog = _probe()["catalog"]
    assert catalog == _snapshot()["catalog"]
    kinds = [entry["kind"] for entry in catalog]
    assert kinds.index("Local") == kinds.count("Tool")
    assert {entry["toolAction"] for entry in catalog if entry["kind"] == "Tool"} == {None, "#ge-rembg-run"}


def test_starter_prompt_examples_are_removed():
    assert _probe()["examplesRemoved"] is True


def test_match_tool_resolves_the_same_tool_for_every_query():
    got = _probe()["matchTool"]
    assert got == _snapshot()["matchTool"]
    assert dict((q, v) for q, v in got if q in ("make it brighter", "remove background", "", None)) == {
        "make it brighter": None, "remove background": None, "": None, None: None,
    }


def test_suggestions_rank_and_cap_as_before():
    got = _probe()["suggestions"]
    assert got == _snapshot()["suggestions"]
    assert all(len(hits) <= 4 for _, hits in got)


def test_recent_prompts_dedupe_cap_and_survive_bad_storage():
    got = _probe()["recent"]
    assert got == _snapshot()["recent"]
    assert max(len(entry[1]) for entry in got) == 8
