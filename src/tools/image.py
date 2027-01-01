"""Image-domain tool implementations.

Extracted from tool_implementations.py as part of slice 1 (#4082/#4071).
Holds the edit_image (gallery) tool.
``src.tool_implementations`` re-exports these for backward compatibility.
``_INTERNAL_BASE`` still lives in tool_implementations.py and is pulled back
function-locally here.
"""
import hashlib
import io
import json
import uuid
import re
from pathlib import Path
from typing import Dict, Optional

from src.owner_identity import auth_disabled
from src.tools._common import _parse_tool_args


def _gallery_choices(db, words: str, owner: Optional[str]) -> str:
    """Name the gallery images that fit *words*, so the next call can use a real ID."""
    from core.database import GalleryImage

    if not owner and not auth_disabled():
        return "Image not found"
    images = db.query(GalleryImage).filter(GalleryImage.is_active == True)  # noqa: E712
    if owner:
        images = images.filter(GalleryImage.owner == owner)
    images = images.order_by(GalleryImage.created_at.desc()).limit(500).all()
    if not images:
        return "The gallery is empty. Ask the user to upload the picture in the chat or the gallery."

    wanted = set(re.findall(r"\w{3,}", words.lower()))

    def score(image):
        text = " ".join(filter(None, (image.prompt, image.caption, image.tags, image.ai_tags, image.filename))).lower()
        return len(wanted & set(re.findall(r"\w{3,}", text)))

    matches = sorted((image for image in images if score(image)), key=score, reverse=True)
    lines = [
        f"- image_id {image.id}: {' '.join((image.prompt or image.caption or image.ai_tags or image.filename).split())[:120]}"
        for image in (matches or images)[:8]
    ]
    intro = (
        "No image has that ID. These gallery images match. Call edit_image again with the right image_id:"
        if matches else
        "No gallery image matches. Ask the user which one they mean. The newest images are:"
    )
    return "\n".join([intro, *lines])


async def do_edit_image(
    content: str,
    owner: Optional[str] = None,
    *,
    incognito: bool = False,
    session_id: Optional[str] = None,
) -> Dict:
    """Create an owner-scoped edited copy of a gallery image."""
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    image_id = args.get("image_id", "")
    action = args.get("action", "")
    if not image_id or not action:
        return {"error": "image_id and action are required", "exit_code": 1}
    if action not in {"prompt", "upscale", "rembg"}:
        return {
            "error": f"Unsupported edit action: {action}. Use prompt, upscale or rembg.",
            "exit_code": 1,
        }

    reference_ids = [
        str(item) for item in (args.get("reference_image_ids") or []) if str(item).strip()
    ][:4]

    def _auto_reference_ids(source_ref: str, prompt_text: str, chat_session_id: str):
        """Attach the other images from the same chat message.

        The model frequently sends only the first of two pasted images even
        when the prompt is "swap her face". When no reference_image_ids were
        supplied, reuse the source message's other image attachments so the
        combination actually reaches the provider.
        """
        if not re.search(
            r"\b(?:swap|combine|merge|composite|replace|face|outfit|clothes|hair|background|style)\b",
            prompt_text or "",
            re.I,
        ):
            return []
        own = re.fullmatch(
            r"odysseus://attachment/([A-Za-z0-9_-]+(?:\.[A-Za-z0-9]+)?)", source_ref
        )
        if not own:
            return []
        try:
            from core.database import SessionLocal
            from sqlalchemy import text as _sql_text

            db = SessionLocal()
            try:
                rows = db.execute(
                    _sql_text(
                        "SELECT metadata FROM chat_messages "
                        "WHERE session_id = :sid AND role = 'user' "
                        "ORDER BY timestamp DESC LIMIT 5"
                    ),
                    {"sid": chat_session_id},
                ).fetchall()
            finally:
                db.close()
        except Exception:
            return []
        for (meta,) in rows:
            try:
                data = json.loads(meta or "{}")
            except (TypeError, ValueError):
                continue
            attachments = data.get("attachments") or []
            ids = [
                str(item.get("id"))
                for item in attachments
                if item.get("id") and str(item.get("mime") or "").startswith("image/")
            ]
            if len(ids) < 2:
                continue
            others = [item for item in ids if item != own.group(1)]
            if others:
                return [f"odysseus://attachment/{item}" for item in others[:4]]
        return []

    if not reference_ids and session_id and str(image_id).startswith("odysseus://attachment/"):
        reference_ids = _auto_reference_ids(
            str(image_id), str(args.get("prompt") or ""), str(session_id)
        )

    def _resolve_reference_path(reference_id: str):
        if str(reference_id).startswith("odysseus://attachment/"):
            from src.tool_utils import get_upload_handler

            match = re.fullmatch(
                r"odysseus://attachment/([A-Za-z0-9_-]+(?:\.[A-Za-z0-9]+)?)",
                str(reference_id),
            )
            handler = get_upload_handler()
            info = (
                handler.resolve_upload(match[1], owner=owner, allow_admin=False)
                if match and owner and handler
                else None
            )
            return info.get("path") if info else None

        from core.database import GalleryImage, SessionLocal
        from src.constants import GENERATED_IMAGES_DIR

        if not owner:
            return None
        db = SessionLocal()
        try:
            row = (
                db.query(GalleryImage)
                .filter(
                    GalleryImage.id == reference_id,
                    GalleryImage.is_active == True,  # noqa: E712
                    GalleryImage.owner == owner,
                )
                .first()
            )
            if not row:
                return None
            root = Path(GENERATED_IMAGES_DIR).resolve()
            name = Path(str(row.filename or "")).name
            candidate = (root / name).resolve()
            if name != row.filename or candidate.parent != root or not candidate.is_file():
                return None
            return str(candidate)
        finally:
            db.close()

    reference_paths = [
        path for path in (_resolve_reference_path(ref_id) for ref_id in reference_ids) if path
    ]

    if str(image_id).startswith('odysseus://attachment/'):
        from src.tool_utils import get_upload_handler
        from src.settings import load_settings
        ref = re.fullmatch(r'odysseus://attachment/([A-Za-z0-9_-]+(?:\.[A-Za-z0-9]+)?)', image_id)
        handler = get_upload_handler()
        info = handler.resolve_upload(ref[1], owner=owner, allow_admin=False) if ref and owner and handler else None
        if not info or not info.get('path') or not handler.is_image_file(info.get('name') or info.get('id') or ref[1], info.get('mime', '')):
            return {'error': 'Uploaded image not found or not accessible', 'exit_code': 1}
        if action != 'prompt':
            return {'error': 'Uploaded images support action=prompt here', 'exit_code': 1}
        if not load_settings().get('image_gen_enabled', True):
            return {'error': 'Image generation is switched off. To turn it on: [Open Image Generation settings](#settings-ai--image-generation)', 'exit_code': 1}
        from src.ai_interaction import do_edit_image as edit_with_model
        return await edit_with_model(str(args.get('prompt') or '').strip(), info['path'], owner=owner, size='auto', reference_paths=reference_paths, incognito=incognito)

    from core.database import GalleryImage, SessionLocal
    from src.constants import GENERATED_IMAGES_DIR

    db = SessionLocal()
    try:
        q = db.query(GalleryImage).filter(
            GalleryImage.id == image_id,
            GalleryImage.is_active == True,  # noqa: E712
        )
        # A tool call without an owner must never fall through to another
        # user's gallery row. Without sign-in there are no other users.
        if owner:
            q = q.filter(GalleryImage.owner == owner)
        elif not auth_disabled():
            q = q.filter(False)
        source = q.first()
        if not source:
            return {"error": _gallery_choices(db, str(image_id), owner), "exit_code": 1}

        root = Path(GENERATED_IMAGES_DIR).resolve()
        source_name = Path(str(source.filename or "")).name
        source_path = (root / source_name).resolve()
        if source_name != source.filename or source_path.parent != root or not source_path.is_file():
            return {"error": "Image file not found", "exit_code": 1}

        if action == "prompt":
            from src.settings import load_settings
            if not load_settings().get('image_gen_enabled', True):
                return {"error": "Image generation is switched off. To turn it on: [Open Image Generation settings](#settings-ai--image-generation)", "exit_code": 1}
            prompt = str(args.get('prompt') or '').strip()
            if not prompt:
                return {"error": "prompt is required for instruction-based editing", "exit_code": 1}
            session_id = source.session_id
            db.close()
            from src.ai_interaction import do_edit_image as edit_with_model
            return await edit_with_model(prompt, str(source_path), session_id=session_id, owner=owner, size='auto', reference_paths=reference_paths, incognito=incognito)

        from PIL import Image

        with Image.open(source_path) as opened:
            image = opened.convert("RGBA")
            if action == "upscale":
                try:
                    scale = int(args.get("scale") or 2)
                except (TypeError, ValueError):
                    scale = 2
                if scale not in {2, 4}:
                    return {"error": "scale must be 2 or 4", "exit_code": 1}
                image = image.resize(
                    (image.width * scale, image.height * scale),
                    Image.Resampling.LANCZOS,
                )
            else:
                try:
                    from src.gallery_model_loading import remove_background_verified
                    image = remove_background_verified(image)
                except ImportError:
                    return {
                        "error": "Background removal is not installed. Install rembg with u2net_custom session support.",
                        "exit_code": 1,
                    }

            output = io.BytesIO()
            image.save(output, format="PNG")
            output_bytes = output.getvalue()
            width, height = image.size

        if incognito:
            import base64
            return {
                'output': f'Image edited ({action}). Private result, not saved to gallery.',
                'exit_code': 0, 'image_id': None,
                'image_url': 'data:image/png;base64,' + base64.b64encode(output_bytes).decode('ascii'),
                'image_prompt': source.prompt or action, 'image_model': f'edit_image:{action}',
                'image_size': f'{width}x{height}', 'image_quality': source.quality or '',
            }

        root.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid.uuid4().hex[:12]}.png"
        (root / filename).write_bytes(output_bytes)
        new_id = str(uuid.uuid4())
        derived = GalleryImage(
            id=new_id,
            filename=filename,
            prompt=source.prompt or action,
            caption=source.caption,
            model=f"edit_image:{action}",
            size=f"{width}x{height}",
            quality=source.quality,
            tags=source.tags,
            ai_tags=source.ai_tags,
            session_id=source.session_id,
            album_id=source.album_id,
            owner=owner,
            file_hash=hashlib.sha256(output_bytes).hexdigest(),
            file_size=len(output_bytes),
            width=width,
            height=height,
        )
        db.add(derived)
        db.commit()
        return {
            "output": f"Image edited ({action}). New image ID: {new_id}",
            "exit_code": 0,
            "image_id": new_id,
            "image_url": f"/api/generated-image/{filename}",
            "image_prompt": derived.prompt,
            "image_model": derived.model,
            "image_size": derived.size,
            "image_quality": derived.quality or "",
        }
    except Exception as e:
        db.rollback()
        return {"error": str(e), "exit_code": 1}
    finally:
        db.close()


def _resolve_video_source_path(image_id: str, owner: Optional[str]) -> Optional[str]:
    """Resolve a gallery id or attachment ref to a local file path."""
    image_id = str(image_id or "").strip()
    if not image_id:
        return None
    if image_id.startswith("odysseus://attachment/"):
        from src.tool_utils import get_upload_handler

        match = re.fullmatch(
            r"odysseus://attachment/([A-Za-z0-9_-]+(?:\.[A-Za-z0-9]+)?)", image_id
        )
        handler = get_upload_handler()
        info = (
            handler.resolve_upload(match[1], owner=owner, allow_admin=False)
            if match and owner and handler
            else None
        )
        path = info.get("path") if info else None
        return str(path) if path and Path(path).is_file() else None
    from core.database import GalleryImage, SessionLocal
    from src.constants import GENERATED_IMAGES_DIR

    if not owner:
        return None
    db = SessionLocal()
    try:
        row = (
            db.query(GalleryImage)
            .filter(
                GalleryImage.id == image_id,
                GalleryImage.is_active == True,  # noqa: E712
                GalleryImage.owner == owner,
            )
            .first()
        )
        if not row:
            return None
        root = Path(GENERATED_IMAGES_DIR).resolve()
        name = Path(str(row.filename or "")).name
        candidate = (root / name).resolve()
        if name != row.filename or candidate.parent != root or not candidate.is_file():
            return None
        return str(candidate)
    finally:
        db.close()


async def do_generate_video(
    content: str,
    owner: Optional[str] = None,
    *,
    session_id: Optional[str] = None,
    incognito: bool = False,
) -> Dict:
    """Generate a video from a text prompt, optionally animating an image."""
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    prompt = str(args.get("prompt") or "").strip()
    image_id = str(args.get("image_id") or "").strip()
    if not prompt and not image_id:
        return {"error": "prompt or image_id is required", "exit_code": 1}

    image_path = None
    if image_id:
        image_path = _resolve_video_source_path(image_id, owner)
        if not image_path:
            return {"error": "Image not found or not accessible", "exit_code": 1}

    from src.settings import load_settings

    if not load_settings().get("image_gen_enabled", True):
        return {"error": "Image generation is switched off. To turn it on: [Open Image Generation settings](#settings-ai--image-generation)", "exit_code": 1}

    from src.ai_interaction import do_generate_video as generate_video

    result = await generate_video(
        prompt,
        image_path=image_path,
        session_id=session_id,
        owner=owner,
        duration=args.get("duration", 8),
        aspect_ratio=args.get("aspect_ratio") or None,
        resolution=args.get("resolution") or None,
        incognito=incognito,
    )
    if isinstance(result, dict) and "error" in result:
        result.setdefault("exit_code", 1)
    return result
