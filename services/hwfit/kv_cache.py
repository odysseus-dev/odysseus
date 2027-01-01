"""How much memory a model's context takes.

A server stores one key and one value vector per attention head, layer and token.
That depends on the model's attention layout, not on its file size: two 7B models
can differ by a factor of four. The layout is read from the GGUF header or from
``config.json``. Without it, a rule of thumb based on parameter count is used.

The Cookbook also sends this file to other machines to read their models, so it
uses the standard library only. ``contextMemory.js`` holds the same formula.
"""
from __future__ import annotations

import io
import json
import os
import struct
from collections.abc import Mapping
from typing import Any, BinaryIO

GB = 1024 ** 3

# Bytes per stored value, block headers included for the quantized types.
CACHE_TYPE_BYTES = {
    "f32": 4.0, "f16": 2.0, "bf16": 2.0,
    "q8_0": 34 / 32, "fp8": 1.0, "f8_e4m3": 1.0,
    "q5_0": 22 / 32, "q5_1": 24 / 32,
    "q4_0": 18 / 32, "q4_1": 20 / 32, "iq4_nl": 18 / 32,
}
# llama.cpp and vLLM both store 16-bit values unless told otherwise.
DEFAULT_CACHE_TYPE = "f16"

# Rule of thumb: 16-bit bytes per token for each billion active parameters.
# Llama 3.1 8B needs 131,072 bytes, which is 16,384 per billion.
_TYPICAL_BYTES_PER_BILLION = 16_384


def _positive(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


def bytes_per_token(layout: Mapping[str, Any] | None, active_params_b: float = 0.0,
                    cache_type: str | None = None) -> float:
    """Bytes one token of context takes, from the layout or else the rule of thumb."""
    width = CACHE_TYPE_BYTES.get(str(cache_type or DEFAULT_CACHE_TYPE).lower(),
                                 CACHE_TYPE_BYTES[DEFAULT_CACHE_TYPE])
    values = (layout or {}).get("kv_values_per_token") or 0
    if values:
        return values * width
    return max(0.0, active_params_b) * _TYPICAL_BYTES_PER_BILLION * width / 2


def layout_from_config(config: Any) -> dict[str, int]:
    """Attention layout and trained context from a Hugging Face ``config.json``."""
    if not isinstance(config, Mapping):
        return {}
    if isinstance(config.get("text_config"), Mapping):
        # Vision models describe their language half separately.
        config = {**config, **config["text_config"]}
    layout = {}
    context = _positive(config.get("max_position_embeddings"))
    if context:
        layout["context_length"] = context
    layers = _positive(config.get("num_hidden_layers"))
    heads = _positive(config.get("num_attention_heads"))
    if _positive(config.get("kv_lora_rank")):
        # Multi-head latent attention (DeepSeek) stores one compressed vector.
        per_layer = config["kv_lora_rank"] + _positive(config.get("qk_rope_head_dim"))
    else:
        kv_heads = _positive(config.get("num_key_value_heads")) or heads
        head_dim = _positive(config.get("head_dim")) or (
            _positive(config.get("hidden_size")) // heads if heads else 0)
        per_layer = 2 * kv_heads * head_dim
    if layers and per_layer:
        layout["kv_values_per_token"] = layers * per_layer
    return layout


def layout_from_folder(folder: str) -> dict[str, int]:
    """Attention layout of a downloaded model: any GGUF file, else ``config.json``."""
    ggufs = sorted(
        os.path.join(root, name) for root, _, names in os.walk(folder) for name in names
        if name.lower().endswith(".gguf") and "mmproj" not in name.lower() and not name.startswith("."))
    try:
        if ggufs:
            with open(ggufs[0], "rb") as file:
                return layout_from_gguf(io.BytesIO(file.read(_HEADER_BYTES)))
        with open(os.path.join(folder, "config.json"), encoding="utf-8") as file:
            return layout_from_config(json.load(file))
    except (OSError, ValueError):
        return {}


# --- GGUF header ------------------------------------------------------------------

_SCALARS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}
_STRING, _ARRAY = 8, 9
_HEADER_BYTES = 256 * 1024


class _Truncated(Exception):
    pass


def _take(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise _Truncated
    return data


def _unpack(stream: BinaryIO, code: str) -> Any:
    return struct.unpack("<" + code, _take(stream, struct.calcsize("<" + code)))[0]


def _value(stream: BinaryIO, kind: int) -> Any:
    if kind in _SCALARS:
        return _unpack(stream, _SCALARS[kind])
    if kind == _STRING:
        return _take(stream, _unpack(stream, "Q"))
    if kind == _ARRAY:
        item, count = _unpack(stream, "I"), _unpack(stream, "Q")
        if item in _SCALARS or item == _STRING:
            return [_value(stream, item) for _ in range(count)]
    raise _Truncated


def layout_from_gguf(stream: BinaryIO) -> dict[str, int]:
    """Attention layout and trained context from the start of a GGUF file.

    The model's settings come before its vocabulary, so pass the first part of the
    file only. A header cut short gives whatever was read before the end.
    """
    fields: dict[str, Any] = {}
    try:
        if _take(stream, 4) != b"GGUF" or _unpack(stream, "I") not in (2, 3):
            return {}
        _unpack(stream, "Q")
        for _ in range(_unpack(stream, "Q")):
            key = _take(stream, _unpack(stream, "Q")).decode("utf-8", "replace")
            value = _value(stream, _unpack(stream, "I"))
            # "qwen2.attention.head_count_kv" becomes "attention.head_count_kv".
            fields[key.partition(".")[2]] = value
    except _Truncated:
        pass

    layout: dict[str, int] = {}
    context = _positive(fields.get("context_length"))
    if context:
        layout["context_length"] = context
    layers = _positive(fields.get("block_count"))
    heads = fields.get("attention.head_count")
    kv_heads = fields.get("attention.head_count_kv", heads)
    # Hybrid models list the heads of each layer, with zero where there are none.
    stored = (sum(_positive(count) for count in kv_heads) if isinstance(kv_heads, list)
              else layers * _positive(kv_heads))
    most_heads = max(map(_positive, heads), default=0) if isinstance(heads, list) else _positive(heads)
    head_dim = _positive(fields.get("embedding_length")) // most_heads if most_heads else 0
    key = _positive(fields.get("attention.key_length")) or head_dim
    value = _positive(fields.get("attention.value_length")) or head_dim
    if stored and key + value:
        layout["kv_values_per_token"] = stored * (key + value)
    return layout
