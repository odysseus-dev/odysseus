import asyncio
import glob
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from fastapi import HTTPException

from src.constants import GENERATED_IMAGES_DIR
from src.path_confinement import confine


GENERATED_IMAGE_DIR = Path(GENERATED_IMAGES_DIR)
THUMBNAIL_MIN_WIDTH = 64
THUMBNAIL_MAX_WIDTH = 1600
_THUMBNAIL_WORKERS = 2
_THUMBNAIL_SLOTS = threading.BoundedSemaphore(_THUMBNAIL_WORKERS)
# A dedicated pool: a page of tiles queues here instead of filling the default
# executor with threads that only wait for a slot.
_THUMBNAIL_POOL = ThreadPoolExecutor(
    max_workers=_THUMBNAIL_WORKERS, thread_name_prefix="thumbnail"
)
GENERATED_IMAGE_RE = re.compile(
    r"^[a-f0-9]{8,64}\.(png|jpg|jpeg|webp|gif|mp4|mov|webm|mkv|m4v)$"
)
GENERATED_IMAGE_HEADERS = {
    "Cache-Control": "private, no-cache, must-revalidate",
    "X-Content-Type-Options": "nosniff",
}

_RECENT_GENERATED_IMAGES: dict[str, tuple[str, float]] = {}
_RECENT_IMAGES_LOCK = threading.Lock()
_RECENT_IMAGES_TTL = 3600  # 1 hour TTL
_RECENT_IMAGES_MAX = 2048


def register_generated_image(filename: str, owner: Optional[str]) -> None:
    """Record ownership of a freshly generated image.

    Ensures legitimate access to freshly generated images even before
    or in case Gallery database records are created/committed.
    """
    if not filename or not owner:
        return
    now = time.time()
    with _RECENT_IMAGES_LOCK:
        if len(_RECENT_GENERATED_IMAGES) > 200:
            expired = [k for k, (_, exp) in _RECENT_GENERATED_IMAGES.items() if exp < now]
            for k in expired:
                _RECENT_GENERATED_IMAGES.pop(k, None)
        while len(_RECENT_GENERATED_IMAGES) >= _RECENT_IMAGES_MAX and filename not in _RECENT_GENERATED_IMAGES:
            _RECENT_GENERATED_IMAGES.pop(next(iter(_RECENT_GENERATED_IMAGES)), None)
        _RECENT_GENERATED_IMAGES[filename] = (owner, now + _RECENT_IMAGES_TTL)


def get_registered_image_owner(filename: str) -> Optional[str]:
    """Return the owner of a freshly generated image if still valid in the registry."""
    if not filename:
        return None
    now = time.time()
    with _RECENT_IMAGES_LOCK:
        entry = _RECENT_GENERATED_IMAGES.get(filename)
        if not entry:
            return None
        owner, expiry = entry
        if now > expiry:
            _RECENT_GENERATED_IMAGES.pop(filename, None)
            return None
        return owner


def resolve_generated_image_path(filename: str) -> Path:
    if not isinstance(filename, str) or not GENERATED_IMAGE_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    try:
        path = Path(confine(GENERATED_IMAGE_DIR, filename, allow_root=False))
    except (ValueError, OSError):
        raise HTTPException(status_code=400, detail="Invalid filename")
    if not path.exists():
        raise HTTPException(status_code=404, detail="Image not found")
    return path


def invalidate_generated_image_thumbnails(source: Path) -> int:
    """Remove all cached WebP previews for a generated image file."""
    source = Path(source)
    thumb_dir = source.parent / ".thumbs"
    if not thumb_dir.is_dir():
        return 0
    removed = 0
    for candidate in thumb_dir.glob(f"{glob.escape(source.stem)}_*.webp"):
        try:
            candidate.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def grayscale_to_8bit(image):
    """Scale 12/16-bit grayscale to 8-bit; Pillow's convert() clips it to white."""
    if image.mode in ("I", "F"):
        raise ValueError("32-bit pixel values have no fixed range to scale from")
    if not image.mode.startswith("I;16"):
        return image
    tags = getattr(image, "tag_v2", {})  # only TIFF has these
    bits = tags.get(258, (16,))[0]  # BitsPerSample
    inverted = tags.get(262) == 0  # WhiteIsZero, which Pillow leaves as is here
    table = [min(value >> (bits - 8), 255) for value in range(65536)]
    if inverted:
        table = [255 - value for value in table]
    return image.convert("I").point(table, "L")


def _thumbnail_is_fresh(target: Path, source: Path) -> bool:
    if not target.is_file():
        return False
    try:
        t_stat = target.stat()
        s_stat = source.stat()
    except OSError:
        return False
    return t_stat.st_size > 0 and t_stat.st_mtime_ns >= s_stat.st_mtime_ns


def build_generated_image_thumbnail(source: Path, width: int = 600) -> Path:
    """Return a cached, downscaled WebP preview for a generated image.

    Gallery grids render hundreds of photos in small tiles. Serving the
    original camera-sized file for every tile forces mobile browsers to decode
    tens of megapixels per card and can crash the tab. Cached previews are
    invalidated when the source image is replaced, rotated, or deleted, and
    rebuilt automatically if the source mtime advances.
    """
    source = Path(source)
    width = max(THUMBNAIL_MIN_WIDTH, min(int(width), THUMBNAIL_MAX_WIDTH))
    thumb_dir = source.parent / ".thumbs"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    target = thumb_dir / f"{source.stem}_{width}.webp"
    if _thumbnail_is_fresh(target, source):
        return target

    from PIL import Image, ImageOps

    # A gallery page can request a couple dozen previews at once. Decoding
    # full-resolution originals in parallel spikes memory on the server (and
    # was part of the mobile crash), so let at most two builds run at a time.
    with _THUMBNAIL_SLOTS:
        if _thumbnail_is_fresh(target, source):
            return target
        # Stamp the preview with the mtime of the bytes it was built from, so a
        # source replaced during the build makes this preview stale.
        source_mtime_ns = source.stat().st_mtime_ns
        with Image.open(source) as image:
            if image.format == "JPEG":
                image.draft("RGB", (width, width))
            image = ImageOps.exif_transpose(image)
            if getattr(image, "is_animated", False):
                image.seek(0)
            image = grayscale_to_8bit(image)
            image.thumbnail((width, width), Image.Resampling.LANCZOS)
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA")
            tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                image.save(tmp, "WEBP", quality=78, method=4)
                os.utime(tmp, ns=(source_mtime_ns, source_mtime_ns))
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
    try:
        changed = source.stat().st_mtime_ns != source_mtime_ns
    except FileNotFoundError:
        # Deleted during the build: leave no preview behind.
        target.unlink(missing_ok=True)
        raise
    # Replaced during the build: this preview is stale, so build the new photo.
    return build_generated_image_thumbnail(source, width) if changed else target


async def build_generated_image_thumbnail_async(source: Path, width: int = 600) -> Path:
    """Build or reuse a preview without blocking the event loop."""
    return await asyncio.get_running_loop().run_in_executor(
        _THUMBNAIL_POOL, build_generated_image_thumbnail, source, width
    )
