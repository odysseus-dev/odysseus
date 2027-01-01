"""Describe gallery photos with a vision model."""

import asyncio
import logging
import random
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Thinking models spend part of the budget before they answer.
DESCRIBE_MAX_TOKENS = 2000
DESCRIBE_TIMEOUT = 300
# The gallery shows the overview and folds away what follows the blank line.
DESCRIBE_PROMPT = (
    "Describe this image in plain text: a one or two sentence overview, "
    "a blank line, then the other details you can see. "
    "Don't guess at anything unclear."
)
_IMAGE_FORMATS = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".gif": "gif", ".webp": "webp"}


class DescribeError(Exception):
    """A failure whose fixed message is safe to show to the user."""

    message = "Vision model request failed"


class VisionDisabled(DescribeError):
    message = "Vision is disabled. Turn it on in Settings → AI Defaults → Vision"


class NoVisionModel(DescribeError):
    message = "No vision model found. Choose one in Settings → AI Defaults → Vision"


class ModelNotFound(DescribeError):
    message = "That model is not available"


class NotAVisionModel(DescribeError):
    message = "That model can't read images. Choose a vision model"


class UnsupportedImage(DescribeError):
    message = "Descriptions work on PNG, JPEG, WebP and GIF images only"


class EmptyAnswer(DescribeError):
    message = "The vision model gave no description. Try again or choose another model"


def can_describe(filename: str) -> bool:
    return Path(filename or "").suffix.lower() in _IMAGE_FORMATS


def resolve_models(model: str, owner: Optional[str]) -> list:
    """The chosen model alone, or the Vision setting followed by its fallbacks.

    Blocking: finding a model can ask the saved endpoints for their lists.
    """
    from src.chat_helpers import model_supports_vision
    from src.document_processor import _load_vl_settings, _resolve_vl_model
    from src.endpoint_resolver import resolve_vision_fallback_candidates
    from src.model_policy import allowed_models_for_owner, is_model_allowed

    settings = _load_vl_settings()
    if not settings.get("vision_enabled", True):
        raise VisionDisabled()
    model = (model or "").strip()
    if model:
        try:
            route = _resolve_vl_model(model, owner=owner)
        except ValueError:
            raise ModelNotFound() from None
        if not is_model_allowed(route[1], allowed_models_for_owner(owner)):
            raise ModelNotFound()
        if not model_supports_vision(route[1], route[0]):
            raise NotAVisionModel()
        return [route]
    fallbacks = resolve_vision_fallback_candidates(owner=owner)
    try:
        return [_resolve_vl_model(settings.get("vision_model", ""), owner=owner), *fallbacks]
    except ValueError:
        if fallbacks:
            return fallbacks
        raise NoVisionModel() from None


def estimate_cost(photos: int, model: str, owner: Optional[str]) -> Optional[float]:
    """Rough price of describing this many photos. None when it is not known.

    Raises a DescribeError when no model could do it. Blocking, like resolve_models.
    """
    from src.model_pricing import estimate_cost_usd, is_local_endpoint, is_subscription_endpoint

    url, name, _ = resolve_models(model, owner)[0]
    if is_local_endpoint(url) or is_subscription_endpoint(url):
        return 0.0
    return estimate_cost_usd(name, photos * 1500, photos * 400, url)


async def describe_image(
    path: Path, owner: Optional[str], model: str = "", again: bool = False,
) -> tuple[str, str]:
    """Return (description, model that wrote it), or raise a DescribeError."""
    from src.document_processor import encode_image_data_url
    from src.llm_core import llm_call_async
    from src.model_context import is_local_endpoint
    from src.text_helpers import strip_think

    if not can_describe(path.name):
        raise UnsupportedImage()
    routes = await asyncio.to_thread(resolve_models, model, owner)
    data_url, _ = await asyncio.to_thread(
        encode_image_data_url, str(path), _IMAGE_FORMATS[path.suffix.lower()])
    messages = [{"role": "user", "content": [
        {"type": "text", "text": DESCRIBE_PROMPT},
        {"type": "image_url", "image_url": {"url": data_url}},
    ]}]
    # Identical requests are answered from a cache, so a redo needs its own temperature.
    temperature = round(random.uniform(0.4, 0.9), 4) if again else 0.2
    error: DescribeError = DescribeError()
    for url, name, headers in routes:
        try:
            answer = await llm_call_async(
                url, name, messages, headers=headers, timeout=DESCRIBE_TIMEOUT,
                max_tokens=DESCRIBE_MAX_TOKENS, temperature=temperature,
                # A local thinking model takes minutes per photo and can run out of budget.
                thinking_mode="off" if is_local_endpoint(url) else None,
            )
        except Exception as exc:
            logger.warning("Gallery description with %s failed (%s)", name, type(exc).__name__)
            continue
        text = strip_think(answer or "").strip()
        if text:
            return text, name
        logger.warning("Gallery description with %s came back empty", name)
        error = EmptyAnswer()
    raise error
