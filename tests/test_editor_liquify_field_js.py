import json
import subprocess
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIELD = (ROOT / "static/js/editor/liquify-field.js").as_uri()


def run_node(body: str):
    script = textwrap.dedent(
        f"""
        import {{
          LIQUIFY_TOOL_IDS, createLiquifyField, resetLiquifyField,
          liquifyFieldHasChanges, dabLiquifyField, warpLiquifyResampled,
        }} from {json.dumps(FIELD)};
        {body}
        """
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=ROOT,
        text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def test_all_photoshop_tools_are_exposed():
    result = run_node("console.log(JSON.stringify(LIQUIFY_TOOL_IDS));")
    assert result == [
        "forward", "smooth", "twirl", "pucker", "bloat", "pushleft",
        "mirror", "turbulence", "reconstruct", "freeze", "thaw",
    ]


def test_forward_warp_pushes_pixels_under_the_brush_only():
    result = run_node(
        """
        const field = createLiquifyField(40, 40);
        dabLiquifyField(field, { tool: 'forward', x: 20, y: 20, dx: 6, dy: 0, radius: 10, pressure: 1, density: 0.5 });
        const center = field.dx[20 * 40 + 20];
        const corner = field.dx[0];
        const outside = field.dx[20 * 40 + 34];
        console.log(JSON.stringify({ center, corner, outside, changed: liquifyFieldHasChanges(field) }));
        """
    )
    assert result["center"] < -1
    assert result["corner"] == 0
    assert result["outside"] == 0
    assert result["changed"] is True


def test_freeze_protects_pixels_and_thaw_releases_them():
    result = run_node(
        """
        const field = createLiquifyField(40, 40);
        dabLiquifyField(field, { tool: 'freeze', x: 20, y: 20, radius: 8, pressure: 1, density: 0.5 });
        const frozen = field.frozen[20 * 40 + 20];
        dabLiquifyField(field, { tool: 'forward', x: 20, y: 20, dx: 6, dy: 0, radius: 8, pressure: 1, density: 0.5 });
        const stillZero = field.dx[20 * 40 + 20];
        dabLiquifyField(field, { tool: 'thaw', x: 20, y: 20, radius: 8, pressure: 1, density: 0.5 });
        dabLiquifyField(field, { tool: 'forward', x: 20, y: 20, dx: 6, dy: 0, radius: 8, pressure: 1, density: 0.5 });
        const moved = field.dx[20 * 40 + 20];
        console.log(JSON.stringify({ frozen, stillZero, moved }));
        """
    )
    assert result["frozen"] == 255
    assert result["stillZero"] == 0
    assert result["moved"] < -1


def test_reset_clears_everything():
    result = run_node(
        """
        const field = createLiquifyField(24, 24);
        dabLiquifyField(field, { tool: 'bloat', x: 12, y: 12, radius: 6, pressure: 1, density: 0.5 });
        const before = liquifyFieldHasChanges(field);
        resetLiquifyField(field);
        const after = liquifyFieldHasChanges(field);
        console.log(JSON.stringify({ before, after, dx: field.dx[12 * 24 + 12] }));
        """
    )
    assert result == {"before": True, "after": False, "dx": 0}


def test_apply_replay_preserves_pixels_when_field_is_empty():
    result = run_node(
        """
        const w = 8, h = 1;
        const src = new Uint8ClampedArray(w * h * 4);
        for (let x = 0; x < w; x++) { src[x * 4] = x * 20; src[x * 4 + 3] = 255; }
        const field = createLiquifyField(w, h);
        const out = new Uint8ClampedArray(w * h * 4);
        warpLiquifyResampled(src, w, h, field, out);
        console.log(JSON.stringify(Array.from(out)));
        """
    )
    assert result[0::4] == [0, 20, 40, 60, 80, 100, 120, 140]
    assert result[3::4] == [255] * 8


def test_apply_replay_samples_through_the_displacement():
    result = run_node(
        """
        const w = 8, h = 1;
        const src = new Uint8ClampedArray(w * h * 4);
        for (let x = 0; x < w; x++) { src[x * 4] = x * 20; src[x * 4 + 3] = 255; }
        const field = createLiquifyField(w, h);
        field.dx.fill(2);
        const out = new Uint8ClampedArray(w * h * 4);
        warpLiquifyResampled(src, w, h, field, out);
        console.log(JSON.stringify(Array.from(out)));
        """
    )
    assert result[0::4][:5] == [40, 60, 80, 100, 120]
