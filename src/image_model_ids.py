"""Small helpers for recognizing image-generation model IDs."""

from __future__ import annotations

import math


_IMAGE_MODEL_PREFIXES = (
    "gpt-image",
    "dall-e",
    "chatgpt-image",
    "hidream",
    "qwen-image",
    "z-image",
    "flux",
    "stable-diffusion",
    "sdxl",
    "boogu",
    "krea-2",
)


def model_id_leaf(model_id: str) -> str:
    """Return the provider-stripped model id leaf in lowercase."""
    return str(model_id or "").strip().split("/")[-1].lower()


def image_edit_size(model_id: str, width: int, height: int) -> str:
    """Match source geometry within the fixed GPT Image 1 output sizes."""
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive")
    leaf = model_id_leaf(model_id)
    if leaf in {"gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5",
                "gpt-5-image", "gpt-5-image-mini"}:
        sizes = ((1024, 1024), (1536, 1024), (1024, 1536))
        width, height = min(sizes, key=lambda candidate: (
            abs(math.log((candidate[0] / candidate[1]) / (width / height))),
            abs(candidate[0] * candidate[1] - width * height),
        ))
    return f"{width}x{height}"


def image_aspect_ratio(width: int, height: int) -> str:
    """Choose the nearest common Image API ratio, without distorting pixels."""
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive")
    ratios = ((1, 1), (16, 9), (9, 16), (3, 2), (2, 3), (4, 3), (3, 4), (21, 9))
    w, h = min(ratios, key=lambda ratio: abs(math.log((ratio[0] / ratio[1]) / (width / height))))
    return f"{w}:{h}"


def looks_like_video_generation_model(model_id: str) -> bool:
    """Return True for video models (they cannot serve image edit routes)."""
    leaf = model_id_leaf(model_id)
    return bool(leaf) and ("video" in leaf or "-vid-" in leaf)


def looks_like_image_generation_model(model_id: str) -> bool:
    """Return True when a model id should use image generation routes.

    API providers can namespace image models, e.g. ``openai/gpt-5-image``.
    Classify by the leaf so mixed endpoints can expose chat and image models
    without marking the whole endpoint as image-only.
    """
    mid = str(model_id or "").strip().lower()
    leaf = model_id_leaf(mid)
    if not leaf:
        return False
    # Video models share the imagine/grok naming family but reject every
    # /images endpoint, so they must never classify as image models.
    if looks_like_video_generation_model(leaf):
        return False
    # Image-generation family fallback. Keep vision/OCR/text encoders out.
    # A match sends the whole chat to image generation, so a family name that
    # text models also use (firefly-llama2-13b-chat, hunyuan-large, janus-7b,
    # Nemotron-Labs-Diffusion) is only listed in its image-specific form.
    gen_hints = (
        "image", "dall-e", "sdxl", "sd3", "stable-diffusion", "ideogram",
        "recraft", "pixart", "kandinsky", "kolors", "hunyuandit", "hunyuan-dit",
        "cogview", "seedream", "janus-pro", "janusflow", "adobe-firefly",
        "hidream", "boogu",
    )
    gen_prefixes = (
        "playground-v", "lumina-next-t2i", "lumina-next-sft", "sana_", "sana-",
        "sana1", "midjourney", "niji", "krea-", "janus-1.3b",
    )
    vision_hints = (
        "vision", "image-to-text", "image2text", "caption", "ocr", "embedding",
        "clip", "siglip", "llava", "pixtral", "internvl", "molmo", "vl",
    )
    if (
        leaf.startswith(gen_prefixes) or any(hint in leaf for hint in gen_hints)
    ) and not any(hint in leaf for hint in vision_hints):
        return True
    if any(leaf.startswith(prefix) for prefix in _IMAGE_MODEL_PREFIXES):
        return True
    # xAI Grok image models: grok-2-image, grok-3-image, grok-imagine.
    if leaf.startswith("grok-") and ("image" in leaf or "imagine" in leaf):
        return True
    # Newer OpenAI image models use names like gpt-5-image instead of
    # gpt-image-1. Keep this pattern provider-agnostic.
    return (leaf.startswith("gpt-") and "-image" in leaf) or (
        leaf.startswith("gemini-") and "image" in leaf
    )
