"""The view can be turned without changing the picture."""
import json
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDITOR = ROOT / "static/js/editor"


def run_node(body: str):
    imports = "".join(
        f"import * as {name} from {json.dumps((EDITOR / file).as_uri())};\n"
        for name, file in (("view", "view-rotation.js"), ("coords", "canvas-coords.js"), ("store", "state.js"))
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", imports + textwrap.dedent(body)],
        cwd=ROOT, text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


# A 400 x 200 canvas shown at half size whose middle is at (300, 200) on screen.
CANVAS = """
    const canvas = {
      width: 400, height: 200, style: { width: '200px', height: '100px' },
      getBoundingClientRect() {
        const a = (store.state.viewAngle || 0) * Math.PI / 180;
        const width = Math.abs(200 * Math.cos(a)) + Math.abs(100 * Math.sin(a));
        const height = Math.abs(200 * Math.sin(a)) + Math.abs(100 * Math.cos(a));
        return { left: 300 - width / 2, top: 200 - height / 2, width, height };
      },
    };
    const round = point => [Math.round(point.x * 100) / 100, Math.round(point.y * 100) / 100];
"""


def test_pointer_lands_on_the_same_pixel_at_every_angle():
    got = run_node(CANVAS + """
        const out = [];
        for (const angle of [0, 30, 90, -135, 180]) {
          store.state.viewAngle = angle;
          coords.invalidateCanvasCoordsCache();
          const at = view.canvasToClient(view.canvasFrame(canvas), canvas, 60, 150);
          out.push(round(coords.canvasCoords({ clientX: at.x, clientY: at.y }, canvas)));
        }
        console.log(JSON.stringify(out));
    """)
    assert got == [[60, 150]] * 5


def test_a_quarter_turn_moves_the_corner():
    assert run_node(CANVAS + """
        store.state.viewAngle = 90;
        console.log(JSON.stringify(round(view.canvasToClient(view.canvasFrame(canvas), canvas, 0, 0))));
    """) == [350, 100]


def test_angles_are_bounded():
    assert run_node("""
        console.log(JSON.stringify([0, 190, -190, 360, 180, -180, 12.34, 'x'].map(view.normalizeViewAngle)));
    """) == [0, -170, 170, 0, 180, 180, 12.3, 0]


def test_turning_keeps_the_middle_of_the_workspace_in_place():
    got = run_node(CANVAS + """
        store.state.mainCanvas = canvas;
        store.state.panX = 40; store.state.panY = 0;
        const area = { dataset: {}, getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 400 }) };
        view.setViewAngle(area, 90);
        console.log(JSON.stringify([store.state.panX, store.state.panY].map(Math.round).concat(canvas.style.transform)));
    """)
    # The canvas middle was 100 px right of the workspace middle, and is now 100 px below it.
    assert got[:2] == [-60, 100]
    assert got[2].endswith("rotate(90deg)")


def test_tool_is_offered_and_never_paints():
    assert "['hand', 'rotateview', 'zoom']" in (EDITOR / "build/toolbar.js").read_text()
    assert "rotateview: 'R'" in (EDITOR / "tool-shortcuts.js").read_text()
    begin = (EDITOR / "draw-dispatch.js").read_text().split("function _beginDraw(e) {", 1)[1]
    assert begin.lstrip().startswith("if (state.tool === 'rotateview') return;")


def test_navigator_gets_the_workspace_it_moves():
    editor = (ROOT / "static/js/galleryEditor.js").read_text()
    panels = editor.split("createColorPanels({", 2)[-1].split("});", 1)[0]
    assert "\n    canvasArea,\n" in panels
