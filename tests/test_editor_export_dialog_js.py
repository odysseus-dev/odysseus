import json
import subprocess
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "static/js/editor/export-dialog.js").as_uri()


def run_node(body: str):
    script = textwrap.dedent(
        f"""
        import {{
          encodeExportCanvas, normalizeExportSettings, prepareExportCanvas,
        }} from {json.dumps(MODULE)};
        function canvas(width, height, tag='canvas') {{
          const value = {{width,height,tag,calls:[],encoded:null}};
          const ctx = {{
            fillStyle:'', imageSmoothingEnabled:false, imageSmoothingQuality:'low',
            fillRect(...args) {{ value.calls.push(['fill',this.fillStyle,...args]); }},
            drawImage(...args) {{ value.calls.push(['draw',args[0]?.tag,...args.slice(1)]); }},
          }};
          value.getContext = () => ctx;
          value.toBlob = (callback,mime,quality) => {{
            value.encoded = {{mime,quality}};
            callback({{size:321,type:mime}});
          }};
          return value;
        }}
        const created = [];
        globalThis.document = {{createElement:() => {{ const c=canvas(0,0,`out-${{created.length+1}}`); created.push(c); return c; }}}};
        {body}
        """
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_export_settings_are_bounded_and_jpeg_forces_matte():
    result = run_node(
        """
        const source = canvas(800,600,'source');
        const settings = normalizeExportSettings({
          format:'jpeg', width:0, height:99999, quality:2,
          transparency:true, matte:'#123456', filename:'  cover  ',
        }, source.width, source.height);
        const output = prepareExportCanvas(source, settings);
        console.log(JSON.stringify({settings,size:[output.width,output.height],calls:output.calls}));
        """
    )

    assert result["settings"] == {
        "format": "jpeg", "width": 1, "height": 16384, "quality": 1,
        "transparency": False, "matte": "#123456", "filename": "cover",
    }
    assert result["size"] == [1, 16384]
    assert result["calls"][0] == ["fill", "#123456", 0, 0, 1, 16384]
    assert result["calls"][1] == ["draw", "source", 0, 0, 1, 16384]


def test_png_preserves_transparency_and_webp_uses_quality():
    result = run_node(
        """
        const source = canvas(320,200,'source');
        const png = prepareExportCanvas(source,{format:'png',width:160,height:100,transparency:true});
        const encoded = await encodeExportCanvas(source,{format:'webp',width:320,height:200,quality:0.73});
        console.log(JSON.stringify({png:png.calls,encoded,meta:created.at(-1).encoded}));
        """
    )

    assert result["png"] == [["draw", "source", 0, 0, 160, 100]]
    assert result["encoded"]["extension"] == "webp"
    assert result["encoded"]["settings"]["quality"] == 0.73
    assert result["meta"] == {"mime": "image/webp", "quality": 0.73}


def test_export_dialog_is_wired_to_save_menu_and_offline_graph():
    editor = (ROOT / "static/js/editor/export-commands.js").read_text(encoding="utf-8")
    topbar = (ROOT / "static/js/editor/build/topbar.js").read_text(encoding="utf-8")
    service_worker = (ROOT / "static/sw.js").read_text(encoding="utf-8")

    assert "_openExportDialog({" in editor
    assert "_encodeExportCanvas(source, settings)" in editor
    assert "Export image..." in topbar
    assert "/static/js/editor/export-dialog.js" in service_worker


FORMATS = (ROOT / "static/js/editor/export-formats.js").as_uri()


def encode(tmp_path, name, width, height, pixel):
    """Encode a small generated picture and open it with Pillow."""
    from PIL import Image

    out = tmp_path / name
    encoder = {"bmp": "encodeBmp", "tif": "encodeTiff", "gif": "encodeGif"}[out.suffix[1:]]
    subprocess.run(
        ["node", "--input-type=module", "-e", f"""
        import fs from 'node:fs';
        import {{ {encoder} }} from {json.dumps(FORMATS)};
        const [width, height] = [{width}, {height}];
        const data = new Uint8ClampedArray(width * height * 4);
        const pixel = {pixel};
        for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) data.set(pixel(x, y), (y * width + x) * 4);
        fs.writeFileSync({json.dumps(str(out))}, {encoder}({{ data, width, height }}));
        """],
        cwd=ROOT, text=True, capture_output=True, check=True,
    )
    image = Image.open(out)
    image.load()
    assert image.size == (width, height)
    return image


def test_bmp_and_tiff_keep_every_pixel(tmp_path):
    pixel = "(x, y) => [x * 7 % 256, y * 5 % 256, x * y % 256, x % 2 ? 255 : 90]"
    expected = [(x * 7 % 256, y * 5 % 256, x * y % 256, 255 if x % 2 else 90) for y in range(31) for x in range(53)]
    assert encode(tmp_path, "a.tif", 53, 31, pixel).tobytes() == bytes(v for p in expected for v in p)
    assert encode(tmp_path, "a.bmp", 53, 31, pixel).convert("RGB").tobytes() == bytes(v for p in expected for v in p[:3])


def test_gif_stays_readable_with_many_colours_and_keeps_clear_pixels(tmp_path):
    image = encode(
        tmp_path, "a.gif", 400, 300,
        "(x, y) => x < 20 ? [0, 0, 0, 0] : [x * 31 % 256, y * 17 % 256, (x * y) % 256, 255]",
    ).convert("RGBA")
    alpha = image.getchannel("A")
    assert alpha.crop((0, 0, 20, 300)).getextrema() == (0, 0)
    assert alpha.crop((20, 0, 400, 300)).getextrema() == (255, 255)
    assert encode(tmp_path, "b.gif", 5, 4, "() => [200, 30, 40, 255]").convert("RGB").getpixel((3, 2)) == (200, 30, 40)


def test_pdf_offsets_point_at_their_objects():
    result = run_node(f"""
        const {{ encodePdf }} = await import({json.dumps(FORMATS)});
        const text = Buffer.from(encodePdf(new Uint8Array([255, 216, 255, 217]), 400, 200)).toString('latin1');
        const start = Number(text.match(/startxref\\n(\\d+)/)[1]);
        const offsets = [...text.slice(start).matchAll(/^(\\d{{10}}) 00000 n/gm)].map(m => Number(m[1]));
        console.log(JSON.stringify({{ xref: text.startsWith('xref', start), box: text.includes('[0 0 300 150]'),
          objects: offsets.map((offset, i) => text.startsWith(`${{i + 1}} 0 obj`, offset)) }}));
    """)
    assert result == {"xref": True, "box": True, "objects": [True] * 5}


def test_save_copy_offers_only_formats_the_gallery_stores():
    import re

    source = (ROOT / "static/js/editor/export-dialog.js").read_text()
    offered = set(re.search(r"GALLERY_FORMATS = \[(.*?)\]", source).group(1).replace("'", "").split(", "))
    routes = (ROOT / "routes/gallery/gallery_routes.py").read_text()
    stored = set(re.findall(r'"(\w+)"', re.search(r"\n        IMAGE_EXTS = \{(.*?)\}", routes).group(1)))
    assert offered <= stored
