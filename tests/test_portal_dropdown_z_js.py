"""Node-driven regression coverage for body-portaled dropdown z-order.

Tool-modal z climbs unbounded via modalManager's bring-to-front counter, so the
old hardcoded `z-index: 10001` shared by ~16 body-portaled dropdowns eventually
rendered them BEHIND their own modal in a long session (#4720). topPortalZ()
replaces every one of those literals with a value derived from the live
tool-window stack. These tests pin that it always clears both the modal stack
and the dock-chip floor, without importing the browser-heavy UI modules.
"""

import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from tests.helpers.stylesheets import app_css


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "static" / "js" / "toolWindowZOrder.js"
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")


def _node_eval(source: str):
    proc = subprocess.run(
        ["node", "--input-type=module"],
        input=source,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


def test_portal_z_clears_dock_chip_floor_when_no_modal_is_open():
    # No tool window raised → topToolWindowZ floors at 250, but a portaled
    # dropdown must still clear the dock chips pinned up to 10030, so it lands
    # just above that floor.
    values = _node_eval(
        textwrap.dedent(
            f"""
            import {{ topPortalZ }} from '{HELPER.as_uri()}';
            const root = {{ querySelectorAll() {{ return []; }} }};
            console.log(JSON.stringify({{ z: topPortalZ({{ root, getStyle: () => ({{}}) }}) }}));
            """
        )
    )

    assert values == {"z": 10031}


def test_portal_z_sits_above_a_modal_whose_counter_has_climbed_past_10001():
    # The #4720 scenario: a long session bumped the owning modal's bring-to-front
    # z to 99999. A hardcoded 10001 dropdown rendered BEHIND it; topPortalZ must
    # land one above the live modal z.
    values = _node_eval(
        textwrap.dedent(
            f"""
            import {{ topPortalZ }} from '{HELPER.as_uri()}';
            const cls = (...names) => ({{ contains: (name) => names.includes(name) }});
            const modal = {{ id: 'memory-modal', classList: cls(), style: {{ zIndex: '99999' }} }};
            const root = {{ querySelectorAll() {{ return [modal]; }} }};
            console.log(JSON.stringify({{ z: topPortalZ({{ root, getStyle: (el) => el.style }}) }}));
            """
        )
    )

    assert values == {"z": 100000}


def test_portal_z_uses_chip_floor_when_the_open_modal_sits_below_it():
    # A modal raised to 5000 is still below the dock-chip floor, so the floor
    # (10030) wins and the dropdown lands at 10031 — never below a pinned chip.
    values = _node_eval(
        textwrap.dedent(
            f"""
            import {{ topPortalZ }} from '{HELPER.as_uri()}';
            const cls = (...names) => ({{ contains: (name) => names.includes(name) }});
            const modal = {{ id: 'cookbook-modal', classList: cls(), style: {{ zIndex: '5000' }} }};
            const root = {{ querySelectorAll() {{ return [modal]; }} }};
            console.log(JSON.stringify({{ z: topPortalZ({{ root, getStyle: (el) => el.style }}) }}));
            """
        )
    )

    assert values == {"z": 10031}


# tasks.js and skills.js were not in #4724's batch; #4767 routes their portaled
# dropdowns through the same helper. Pin that they use topPortalZ() and carry no
# hardcoded portal z-index, so they cannot regress to the #4720 bug.
@pytest.mark.parametrize("rel", ["static/js/tasks.js", "static/js/skills.js"])
def test_late_routed_dropdowns_use_top_portal_z(rel):
    src = (ROOT / rel).read_text()
    assert "topPortalZ" in src, f"{rel} must import/use topPortalZ()"
    assert "topPortalZ()" in src, f"{rel} must call topPortalZ() for its dropdown z"


# The Ctrl+K search overlay kept the stylesheet's z-index: 300, so any tool
# window raised by the bring-to-front counter covered it (#2353). Pin that
# openSearch() takes its z from the live stack on every open.
def test_search_overlay_raises_above_tool_windows():
    src = (ROOT / "static/js/search-chat.js").read_text()
    assert "import { topPortalZ } from './toolWindowZOrder.js';" in src
    open_body = src.split("export function openSearch()", 1)[1].split("export function closeSearch()", 1)[0]
    assert "overlay.style.zIndex = String(topPortalZ());" in open_body


@pytest.mark.parametrize("rel", ["static/js/tasks.js", "static/js/skills.js", "app-css"])
def test_no_hardcoded_portal_z_literals_remain(rel):
    # "app-css" is the whole cascade: a moved rule must not escape this check
    # by landing in a stylesheet this list does not name.
    src = app_css() if rel == "app-css" else (ROOT / rel).read_text()
    # Match the exact 100000/100002 these dropdowns used; the trailing-digit
    # guard avoids false-matching an unrelated 1000000 elsewhere.
    hits = re.findall(r"z-index:\s*10000[02](?!\d)", src)
    assert not hits, f"{rel} still has hardcoded portal z: {hits}"


def test_editor_model_menu_opens_above_a_raised_editor():
    source = (ROOT / "static/js/editor/modelMenu.js").read_text(encoding="utf-8")
    assert "import { topPortalZ } from '../toolWindowZOrder.js';" in source
    assert "panel.style.zIndex = String(Math.max(10060, topPortalZ()));" in source


def test_editor_floating_layers_follow_the_editor_window():
    css = (ROOT / "static/css/13-image-editor.css").read_text(encoding="utf-8")
    block = css.split("/* Everything the editor floats on <body>.", 1)[1]
    for name in (
        ".ge-layer-thumb", ".ge-layer-lock-menu", ".ge-layers-merge-menu", ".ge-add-layer-menu",
        ".ge-swatch-menu", ".ge-fx-menu", ".ge-adj-popup", "#ge-history-panel", ".ge-float-window",
        ".ge-sam-overlay", ".ge-pcrop-overlay", ".ge-command-palette", "#ge-shortcuts-popover",
    ):
        assert name in block, name
    layers = [int(z) for z in re.findall(r"calc\((\d+) \+ var\(--ge-lift, 0\)\)", block)]
    assert layers and min(layers) >= 9999 and max(layers) <= 10030
