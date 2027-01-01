"""TIFF support: browsers can't decode TIFF, so it is normalized to PNG."""
import io
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

import routes.gallery_routes as gallery

ROOT = Path(__file__).resolve().parents[1]
ROUTES = (ROOT / "routes" / "gallery" / "gallery_routes.py").read_text(encoding="utf-8")
GALLERY_JS = (ROOT / "static" / "js" / "gallery.js").read_text(encoding="utf-8")


def tiff_bytes(mode="RGB", size=(7, 5), color=(10, 20, 30)):
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format="TIFF")
    return out.getvalue()


def test_tiff_helper_is_declared():
    assert '_TIFF_IMAGE_EXTS = {"tif", "tiff"}' in ROUTES
    assert "def _convert_tiff_bytes_to_png(content: bytes) -> bytes:" in ROUTES


def test_tiff_bytes_convert_to_png():
    png = gallery._convert_tiff_bytes_to_png(tiff_bytes())
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(png)) as im:
        assert im.size == (7, 5)
        assert im.mode == "RGB"


def test_tiff_alpha_is_preserved():
    rgba = Image.new("RGBA", (4, 3), (1, 2, 3, 0))
    out = io.BytesIO()
    rgba.save(out, format="TIFF")
    png = gallery._convert_tiff_bytes_to_png(out.getvalue())
    with Image.open(io.BytesIO(png)) as im:
        assert im.mode == "RGBA"
        assert im.getpixel((0, 0))[3] == 0


def gradient_tiff(mode, scale=257, tags=None):
    """Black to white over 256 pixels, stored with *mode* pixels."""
    image = Image.new("I", (256, 1))
    image.putdata([x * scale for x in range(256)])
    out = io.BytesIO()
    image.convert(mode).save(out, format="TIFF", tiffinfo=tags or {})
    return out.getvalue()


@pytest.mark.parametrize("mode", ["I;16", "I;16B"])
def test_16_bit_gradient_stays_a_gradient(mode):
    png = gallery._convert_tiff_bytes_to_png(gradient_tiff(mode))
    with Image.open(io.BytesIO(png)) as im:
        assert [im.getpixel((x, 0))[0] for x in range(256)] == list(range(256))


def test_16_bit_white_is_zero_scan_is_not_a_negative():
    png = gallery._convert_tiff_bytes_to_png(gradient_tiff("I;16", tags={262: 0}))
    with Image.open(io.BytesIO(png)) as im:
        assert [im.getpixel((x, 0))[0] for x in range(256)] == list(range(255, -1, -1))


@pytest.mark.parametrize("mode", ["I", "F"])
def test_32_bit_tiff_is_refused_instead_of_losing_the_picture(mode):
    with pytest.raises(HTTPException) as exc:
        gallery._convert_tiff_bytes_to_png(gradient_tiff(mode))
    assert exc.value.status_code == 400
    assert "32-bit" in exc.value.detail


@pytest.mark.parametrize("path", ["/api/gallery/upload", "/api/image/convert-to-png"])
def test_tiff_conversion_runs_off_the_event_loop(monkeypatch, path):
    import asyncio

    on_loop = []

    def convert(content):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        raise HTTPException(400, "stop here")

    monkeypatch.setattr(gallery, "_convert_tiff_bytes_to_png", convert)
    app = FastAPI()
    app.include_router(gallery.setup_gallery_routes())
    response = TestClient(app).post(path, files={"file": ("scan.tif", b"x", "image/tiff")})

    assert response.json() == {"detail": "stop here"}
    assert on_loop == [False]


def test_unreadable_tiff_is_a_400():
    with pytest.raises(HTTPException) as exc:
        gallery._convert_tiff_bytes_to_png(b"not a real tiff")
    assert exc.value.status_code == 400


def test_gallery_upload_accepts_and_converts_tiff():
    assert 'IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "tif", "tiff"}' in ROUTES
    assert "if ext in _TIFF_IMAGE_EXTS:" in ROUTES
    assert 'ext = "png"' in ROUTES
    # Conversion must run before the hash so dedup matches the stored PNG.
    assert ROUTES.index("if ext in _TIFF_IMAGE_EXTS:") < ROUTES.index("file_hash = hashlib.sha256(content).hexdigest()")


def test_convert_endpoint_and_frontend_accept_tif():
    assert '@router.post("/api/image/convert-to-png")' in ROUTES
    assert 'media_type="image/png"' in ROUTES
    assert "async function readImageFileAsDataUrl(file)" in GALLERY_JS
    assert "fetch('/api/image/convert-to-png'" in GALLERY_JS
    assert "input.accept = 'image/*,.tif,.tiff';" in GALLERY_JS
    assert GALLERY_JS.count("'image/*,video/*,.tif,.tiff'") == 2


def test_convert_to_png_route_converts_tiff_and_rejects_non_tiff():
    app = FastAPI()
    app.include_router(gallery.setup_gallery_routes())
    client = TestClient(app)

    ok = client.post(
        "/api/image/convert-to-png",
        files={"file": ("scan.tif", tiff_bytes(), "image/tiff")},
    )
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "image/png"
    assert ok.content[:8] == b"\x89PNG\r\n\x1a\n"

    bad_ext = client.post(
        "/api/image/convert-to-png",
        files={"file": ("photo.png", b"abc", "image/png")},
    )
    assert bad_ext.status_code == 400

    bad_data = client.post(
        "/api/image/convert-to-png",
        files={"file": ("broken.tiff", b"not-a-tiff", "image/tiff")},
    )
    assert bad_data.status_code == 400
