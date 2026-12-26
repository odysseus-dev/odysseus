"""Regression coverage for bounded media path resolution and indexing."""

import concurrent.futures
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

_tmp_data = Path(tempfile.mkdtemp(prefix="odysseus-media-dos-test-"))
os.environ.setdefault("DATA_DIR", str(_tmp_data))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp_data / 'app.db'}")


def test_upload_id_rejects_oversized_extension_and_bounds_generated_ids():
    from src.upload_handler import _build_upload_id, is_valid_upload_id

    valid_32 = "a" * 32 + "." + ("b" * 32)
    legacy_222 = "a" * 32 + "." + ("b" * 222)
    invalid_223 = legacy_222 + "b"
    invalid_5000 = "a" * 32 + "." + ("b" * 5000)

    assert is_valid_upload_id(valid_32) is True
    assert is_valid_upload_id(legacy_222) is True
    assert is_valid_upload_id(invalid_223) is False
    assert is_valid_upload_id(invalid_5000) is False

    built = _build_upload_id("photo." + ("x" * 200))
    assert is_valid_upload_id(built) is True
    assert len(built.split(".", 1)[1]) == 32


@pytest.mark.parametrize("extension_length", [33, 222])
def test_legacy_upload_remains_readable_and_referenced_after_upgrade(tmp_path, extension_length):
    from routes.upload_routes import resolve_upload_file_path
    from src.upload_handler import UploadHandler, extract_internal_upload_ids, extract_upload_ids

    upload_id = "a" * 32 + "." + "b" * extension_length
    upload_dir = tmp_path / "uploads"
    dated_dir = upload_dir / "2020" / "01" / "02"
    dated_dir.mkdir(parents=True)
    file_path = dated_dir / upload_id
    payload = b"persisted upload"
    file_path.write_bytes(payload)
    checksum = hashlib.sha256(payload).hexdigest()
    (upload_dir / "uploads.json").write_text(json.dumps({
        checksum: {
            "id": upload_id, "path": str(file_path), "owner": "alice",
            "hash": checksum,
            "created_at": "2020-01-02T00:00:00",
            "uploaded_at": "2020-01-02T00:00:00",
            "last_accessed": "2020-01-02T00:00:00",
        },
    }), encoding="utf-8")
    handler = UploadHandler(str(tmp_path), str(upload_dir))
    assert handler.get_upload_info(upload_id)["owner"] == "alice"
    assert Path(resolve_upload_file_path(handler, upload_id)) == file_path

    for reference in (
        f"odysseus://attachment/{upload_id}",
        f"/api/upload/{upload_id}",
        f'<!-- pdf_source upload_id="{upload_id}" -->',
        f"[Attachment: document | id={upload_id}]",
    ):
        assert extract_internal_upload_ids(reference) == {upload_id}
        assert extract_upload_ids(reference) == {upload_id}

    overlong_id = "a" * 32 + "." + "b" * 223
    assert extract_internal_upload_ids(f"/api/upload/{overlong_id}") == set()
    assert extract_upload_ids(f"/api/upload/{overlong_id}") == set()
    assert handler.cleanup_old_uploads(extract_upload_ids(f"/api/upload/{upload_id}"), set()) == 0
    assert file_path.read_bytes() == b"persisted upload"
    assert handler.cleanup_old_uploads(set(), set()) == 1
    assert not file_path.exists()


def test_resolve_upload_file_path_skips_hidden_dirs_caches_misses_and_invalidates(tmp_path):
    from routes.upload_routes import _UPLOAD_WALK_CACHE, resolve_upload_file_path
    from src.upload_handler import UploadHandler

    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    thumbs = upload_dir / ".thumbs"
    thumbs.mkdir()
    vision = upload_dir / ".vision"
    vision.mkdir()

    # File placed inside .thumbs must NOT be resolved as a primary upload
    hidden_id = "f" * 32 + ".jpg"
    (thumbs / hidden_id).write_bytes(b"thumb")

    index = {}
    for i in range(500):
        day = upload_dir / "2026" / f"{(i % 10) + 1:02d}"
        day.mkdir(parents=True, exist_ok=True)
        fid = f"{i:032x}.png"
        p = day / fid
        p.write_bytes(b"x")
        (thumbs / (fid + ".jpg")).write_bytes(b"t")
        (vision / (fid + ".txt")).write_bytes(b"v")
        index[f"h{i}"] = {"id": fid, "path": str(p), "owner": "alice", "name": f"p{i}.png", "mime": "image/png"}
    (upload_dir / "uploads.json").write_text(json.dumps(index), encoding="utf-8")

    handler = UploadHandler(str(tmp_path), str(upload_dir))
    _UPLOAD_WALK_CACHE.clear()

    with pytest.raises(HTTPException) as exc_info:
        resolve_upload_file_path(handler, hidden_id)
    assert exc_info.value.status_code == 404

    # 100 concurrent 404 probes must finish well within a tight budget
    missing_ids = [f"{(900000 + i):032x}.png" for i in range(100)]

    def _probe(fid: str):
        with pytest.raises(HTTPException) as ei:
            resolve_upload_file_path(handler, fid)
        assert ei.value.status_code == 404

    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_probe, missing_ids))
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0, f"concurrent 404 upload probes too slow: {elapsed:.3f}s"

    # Adding a brand-new unindexed file in an existing subdir invalidates cache immediately
    new_fid = "e" * 32 + ".png"
    new_file = upload_dir / "2026" / "01" / new_fid
    new_file.write_bytes(b"fresh")
    resolved = resolve_upload_file_path(handler, new_fid)
    assert os.path.realpath(resolved) == os.path.realpath(str(new_file))


# dev's legacy agent loop scanned the request for local media paths with this
# helper. Harness V2 retired that loop and its canonical runtime does not scan
# request prose for media paths, so the helper and its input surface are absent.
@pytest.mark.xfail(strict=True, raises=ImportError,
                   reason="dev's legacy agent loop media path scan is retired by Harness V2")
def test_explicit_local_media_files_linear_under_repeated_prefixes():
    from src.agent_loop import _explicit_local_media_files

    assert _explicit_local_media_files(
        "Inspect /workspace/fixtures/video.mp4 and ../clip.png, then ./img.webp"
    ) == ["/workspace/fixtures/video.mp4", "../clip.png", "./img.webp"]
    assert _explicit_local_media_files("(/workspace/report.pdf)") == ["/workspace/report.pdf"]
    assert _explicit_local_media_files("/workspace/a.png/workspace/b.jpg") == [
        "/workspace/a.png",
        "/workspace/b.jpg",
    ]
    assert _explicit_local_media_files("Read /workspace/report.csv") == []

    # Adversarial repeated prefixes with no matching extension must stay linear
    payload = "/workspace/" * 4000
    t0 = time.perf_counter()
    assert _explicit_local_media_files(payload) == []
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.05, f"_explicit_local_media_files regressed to superlinear: {elapsed:.3f}s"


def test_recent_generated_images_registry_enforces_hard_cap():
    from src import generated_images as gi

    gi._RECENT_GENERATED_IMAGES.clear()
    try:
        for i in range(gi._RECENT_IMAGES_MAX + 500):
            gi.register_generated_image(f"{i:032x}.png", "alice")
        assert len(gi._RECENT_GENERATED_IMAGES) <= gi._RECENT_IMAGES_MAX
    finally:
        gi._RECENT_GENERATED_IMAGES.clear()
