import os
from pathlib import Path

import pytest
from fastapi import HTTPException


def _generated_images_module():
    from src import generated_images
    return generated_images


def test_generated_image_path_allows_safe_existing_file(tmp_path, monkeypatch):
    generated_images = _generated_images_module()
    image_dir = tmp_path / "generated_images"
    image_dir.mkdir()
    filename = "a" * 12 + ".png"
    image_path = image_dir / filename
    image_path.write_bytes(b"png")
    monkeypatch.setattr(generated_images, "GENERATED_IMAGE_DIR", image_dir)

    assert generated_images.resolve_generated_image_path(filename) == image_path


@pytest.mark.parametrize("filename", ["../../secret.png", "zzzzzzzz.png", "aaaaaaa.png", None, 12345])
def test_generated_image_path_rejects_invalid_filenames(tmp_path, monkeypatch, filename):
    generated_images = _generated_images_module()
    image_dir = tmp_path / "generated_images"
    image_dir.mkdir()
    monkeypatch.setattr(generated_images, "GENERATED_IMAGE_DIR", image_dir)

    with pytest.raises(HTTPException) as exc:
        generated_images.resolve_generated_image_path(filename)

    assert exc.value.status_code == 400


def test_generated_image_path_rejects_symlink_escape(tmp_path, monkeypatch):
    generated_images = _generated_images_module()
    image_dir = tmp_path / "generated_images"
    image_dir.mkdir()
    filename = "b" * 12 + ".png"
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside image root")
    try:
        os.symlink(outside, image_dir / filename)
    except (AttributeError, NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    monkeypatch.setattr(generated_images, "GENERATED_IMAGE_DIR", image_dir)

    with pytest.raises(HTTPException) as exc:
        generated_images.resolve_generated_image_path(filename)

    assert exc.value.status_code == 400


def test_generated_image_headers_include_nosniff():
    generated_images = _generated_images_module()

    assert generated_images.GENERATED_IMAGE_HEADERS["X-Content-Type-Options"] == "nosniff"
    assert (
        generated_images.GENERATED_IMAGE_HEADERS["Cache-Control"]
        == "private, no-cache, must-revalidate"
    )


def test_generated_image_route_uses_confining_resolver():
    source = Path("app.py").read_text(encoding="utf-8")

    assert 'Path("data/generated_images") / filename' not in source
    assert "resolve_generated_image_path(filename)" in source
    assert "headers=GENERATED_IMAGE_HEADERS" in source


def test_build_generated_image_thumbnail_downscales_and_caches(tmp_path):
    from PIL import Image

    generated_images = _generated_images_module()
    source = tmp_path / ("c" * 12 + ".png")
    Image.new("RGB", (1600, 800), (10, 20, 30)).save(source)

    thumb = generated_images.build_generated_image_thumbnail(source, width=600)

    assert thumb.name.endswith("_600.webp")
    assert thumb.is_file()
    with Image.open(thumb) as image:
        assert image.size == (600, 300)
    first_mtime = thumb.stat().st_mtime_ns
    assert generated_images.build_generated_image_thumbnail(source, width=600) == thumb
    assert thumb.stat().st_mtime_ns == first_mtime


@pytest.mark.asyncio
async def test_generated_image_route_builds_previews_off_the_event_loop(tmp_path, monkeypatch):
    import threading
    from unittest.mock import MagicMock, patch

    from PIL import Image

    from app import serve_generated_image

    generated_images = _generated_images_module()
    filename = "e" * 12 + ".png"
    Image.new("RGB", (1600, 800), (10, 20, 30)).save(tmp_path / filename)
    monkeypatch.setattr(generated_images, "GENERATED_IMAGE_DIR", tmp_path)
    build = generated_images.build_generated_image_thumbnail
    builders = []

    def recording_build(*args, **kwargs):
        builders.append(threading.current_thread())
        return build(*args, **kwargs)

    monkeypatch.setattr(generated_images, "build_generated_image_thumbnail", recording_build)
    with patch("src.auth_helpers.auth_disabled", return_value=True):
        response = await serve_generated_image(filename, MagicMock(), thumb=True, w=600)

    assert response.media_type == "image/webp"
    assert Path(response.path) == tmp_path / ".thumbs" / f"{'e' * 12}_600.webp"
    assert builders and threading.current_thread() not in builders


def test_preview_of_a_16_bit_png_is_not_white(tmp_path):
    from PIL import Image

    generated_images = _generated_images_module()
    source = tmp_path / ("9" * 12 + ".png")
    Image.new("I;16", (400, 400), 0x4000).save(source)

    with Image.open(generated_images.build_generated_image_thumbnail(source, width=200)) as image:
        assert abs(image.convert("L").getpixel((100, 100)) - 0x40) <= 2


@pytest.mark.parametrize("change", ["replaced", "deleted"])
def test_source_changed_during_a_build_leaves_no_stale_preview(tmp_path, monkeypatch, change):
    from PIL import Image

    generated_images = _generated_images_module()
    source = tmp_path / ("f" * 12 + ".png")
    Image.new("RGB", (800, 400)).save(source)
    os.utime(source, ns=(1_000_000_000, 1_000_000_000))
    resize = Image.Image.thumbnail

    def change_source_after_decoding(image, *args, **kwargs):
        resize(image, *args, **kwargs)
        monkeypatch.setattr(Image.Image, "thumbnail", resize)
        if change == "deleted":
            source.unlink()
        else:
            Image.new("RGB", (400, 800)).save(source)
            generated_images.invalidate_generated_image_thumbnails(source)

    monkeypatch.setattr(Image.Image, "thumbnail", change_source_after_decoding)
    if change == "deleted":
        with pytest.raises(FileNotFoundError):
            generated_images.build_generated_image_thumbnail(source, width=600)
        assert not list((tmp_path / ".thumbs").iterdir())
        return
    with Image.open(generated_images.build_generated_image_thumbnail(source, width=600)) as image:
        assert image.size == (300, 600)


def test_bulk_and_incognito_deletion_remove_previews(tmp_path):
    from src.session_image_cleanup import unlink_confined_image_files

    previews = tmp_path / ".thumbs"
    previews.mkdir()
    gone, kept = tmp_path / ("a" * 12 + ".png"), tmp_path / ("b" * 12 + ".png")
    for image in (gone, kept):
        image.write_bytes(b"image")
        for width in (300, 600):
            (previews / f"{image.stem}_{width}.webp").write_bytes(b"preview")

    assert unlink_confined_image_files([gone]) == 1
    assert sorted(p.name for p in previews.iterdir()) == [f"{kept.stem}_300.webp", f"{kept.stem}_600.webp"]


def test_gallery_rotate_replace_and_delete_invalidate_cached_thumbnails(monkeypatch, tmp_path):
    import io
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from PIL import Image
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from core.database import Base, GalleryImage
    import routes.gallery_routes as gallery_routes

    generated_images = _generated_images_module()
    engine = create_engine(f"sqlite:///{tmp_path / 'thumbs.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    img_dir = tmp_path / "generated_images"
    img_dir.mkdir()
    filename = "d" * 12 + ".png"
    img_path = img_dir / filename
    Image.new("RGB", (800, 400), (10, 20, 30)).save(img_path, format="PNG")

    db = Session()
    try:
        db.add(GalleryImage(id="img-1", filename=filename, owner="alice", is_active=True, width=800, height=400))
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(gallery_routes, "SessionLocal", Session)
    monkeypatch.setattr(gallery_routes, "GALLERY_IMAGE_DIR", img_dir)
    monkeypatch.setattr(gallery_routes, "get_current_user", lambda request: "alice")

    app = FastAPI()
    app.include_router(gallery_routes.setup_gallery_routes())
    client = TestClient(app)

    # Cache previews at two widths before rotating.
    t600 = generated_images.build_generated_image_thumbnail(img_path, width=600)
    t300 = generated_images.build_generated_image_thumbnail(img_path, width=300)
    with Image.open(t600) as im:
        assert im.size == (600, 300)
    assert t300.is_file()

    # Rotate 90 degrees -> original becomes 400x800, cached previews invalidated, rebuilt preview is 300x600.
    rot = client.post("/api/gallery/img-1/rotate", json={"angle": 90})
    assert rot.status_code == 200
    assert not t600.exists()
    assert not t300.exists()
    t600_rot = generated_images.build_generated_image_thumbnail(img_path, width=600)
    t300_rot = generated_images.build_generated_image_thumbnail(img_path, width=300)
    with Image.open(t600_rot) as im:
        assert im.size == (300, 600)

    # Replace with a 1000x200 image -> cached previews invalidated, rebuilt preview is 600x120.
    buf = io.BytesIO()
    Image.new("RGB", (1000, 200), (200, 50, 50)).save(buf, format="PNG")
    rep = client.post(
        "/api/gallery/img-1/replace",
        files={"image": ("replaced.png", buf.getvalue(), "image/png")},
    )
    assert rep.status_code == 200
    assert not t600_rot.exists()
    assert not t300_rot.exists()
    t600_rep = generated_images.build_generated_image_thumbnail(img_path, width=600)
    t300_rep = generated_images.build_generated_image_thumbnail(img_path, width=300)
    with Image.open(t600_rep) as im:
        assert im.size == (600, 120)

    # Delete removes both the original and every cached WebP thumbnail.
    deleted = client.delete("/api/gallery/img-1")
    assert deleted.status_code == 200
    assert not img_path.exists()
    assert not t600_rep.exists()
    assert not t300_rep.exists()


def test_generated_image_route_supports_thumbnail_query():
    source = Path("app.py").read_text(encoding="utf-8")

    assert "build_generated_image_thumbnail" in source
    assert 'media_type="image/webp"' in source
