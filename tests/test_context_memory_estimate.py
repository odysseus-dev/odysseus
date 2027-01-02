"""Context memory comes from the model's attention layout, the same way everywhere (#7286, #7295)."""

import io
import json
import struct
import subprocess
import sys

import pytest

from routes.cookbook_helpers import _cached_model_scan_script
from services.hwfit.kv_cache import (
    CACHE_TYPE_BYTES, GB, bytes_per_token, layout_from_config, layout_from_folder, layout_from_gguf,
)
from services.hwfit.models import context_memory_gb, estimate_memory_gb

QWEN_7B = {"num_hidden_layers": 28, "num_attention_heads": 28, "num_key_value_heads": 4, "hidden_size": 3584,
           "max_position_embeddings": 32768}
LLAMA_8B = {"num_hidden_layers": 32, "num_attention_heads": 32, "num_key_value_heads": 8, "hidden_size": 4096}


def gguf(**fields):
    """Build a GGUF header. Values: int, str, list of int, or list of str."""
    def text(value):
        return struct.pack("<Q", len(value)) + value.encode()

    out = b"GGUF" + struct.pack("<IQQ", 3, 0, len(fields))
    for key, value in fields.items():
        out += text(key.replace("__", "."))
        if isinstance(value, str):
            out += struct.pack("<I", 8) + text(value)
        elif isinstance(value, int):
            out += struct.pack("<II", 4, value)
        elif value and isinstance(value[0], str):
            out += struct.pack("<IIQ", 9, 8, len(value)) + b"".join(map(text, value))
        else:
            out += struct.pack("<IIQ", 9, 4, len(value)) + b"".join(struct.pack("<I", v) for v in value)
    return out


QWEN_GGUF = gguf(
    general__architecture="qwen2", general__tags=["chat", "code"], qwen2__block_count=28,
    qwen2__context_length=32768, qwen2__embedding_length=3584, qwen2__attention__head_count=28,
    qwen2__attention__head_count_kv=4, tokenizer__ggml__tokens=["token"] * 2000)


def layout(data):
    return layout_from_gguf(io.BytesIO(data))


def test_a_7b_model_with_a_32k_context_takes_under_two_gigabytes():
    # The issue's example: Cookbook reserved about 18 GB for this.
    found = layout(QWEN_GGUF)

    assert found["context_length"] == 32768
    assert bytes_per_token(found) * 32768 == 1.75 * GB
    assert layout_from_config(QWEN_7B) == found


@pytest.mark.parametrize("cache_type, factor", [
    (None, 1), ("", 1), ("f16", 1), ("F16", 1), ("unknown", 1), ("q8_0", 34 / 64), ("q4_0", 18 / 64)])
def test_the_cache_type_scales_the_cost(cache_type, factor):
    found = layout_from_config(LLAMA_8B)

    assert bytes_per_token(found, cache_type=cache_type) == 131_072 * factor


def test_an_unknown_layout_uses_the_parameter_count():
    assert bytes_per_token({}, 8) == bytes_per_token(layout_from_config(LLAMA_8B))
    assert bytes_per_token(None, 0) == 0


def test_layers_without_attention_cost_nothing():
    hybrid = gguf(jamba__block_count=4, jamba__embedding_length=1024, jamba__attention__head_count=8,
                  jamba__attention__head_count_kv=[0, 2, 0, 2])

    assert layout(hybrid)["kv_values_per_token"] == 4 * 2 * 128


def test_explicit_head_sizes_win_over_the_derived_one():
    gemma = gguf(gemma3__block_count=2, gemma3__embedding_length=640, gemma3__attention__head_count=4,
                 gemma3__attention__head_count_kv=1, gemma3__attention__key_length=256,
                 gemma3__attention__value_length=256)

    assert layout(gemma)["kv_values_per_token"] == 2 * 512


def test_compressed_attention_and_vision_configs():
    deepseek = {"num_hidden_layers": 61, "num_attention_heads": 128, "num_key_value_heads": 128,
                "hidden_size": 7168, "kv_lora_rank": 512, "qk_rope_head_dim": 64}

    assert layout_from_config(deepseek)["kv_values_per_token"] == 61 * 576
    assert layout_from_config({"vision_config": {}, "text_config": LLAMA_8B}) == layout_from_config(LLAMA_8B)


@pytest.mark.parametrize("data", [
    b"", b"GGUF", b"GGML" + QWEN_GGUF[4:], b"GGUF" + struct.pack("<IQQ", 99, 0, 5), QWEN_GGUF[:60],
    gguf(x__block_count=0), gguf(x__block_count=5), gguf(x__attention__head_count=0, x__block_count=3)])
def test_a_damaged_header_gives_no_layout(data):
    assert "kv_values_per_token" not in layout(data)


@pytest.mark.parametrize("repo, tag, expected", [
    ("Qwen/Qwen3.8-27B", "image-text-to-text", 32768), ("org/omni", "audio-text-to-text", 32768),
    ("openai/whisper-large", "automatic-speech-recognition", 4096), ("org/model", "text-to-image", 4096)])
def test_chat_models_that_accept_media_are_not_capped_at_4096(repo, tag, expected):
    from services.hwfit.hf_discovery import _infer_context

    assert _infer_context(repo, tag) == expected


@pytest.mark.parametrize("config", [None, [], "x", {}, {"num_hidden_layers": "28"}, {"num_hidden_layers": -1},
                                    {"num_hidden_layers": 4}, {"num_hidden_layers": True}])
def test_a_malformed_config_gives_no_layout(config):
    assert layout_from_config(config) == {}


def test_ranking_and_serving_use_the_same_estimate():
    model = {"parameters_raw": 7_600_000_000, **layout_from_config(QWEN_7B)}

    assert context_memory_gb(model, 32768) == 1.75
    difference = estimate_memory_gb(model, "Q4_K_M", 32768) - estimate_memory_gb(model, "Q4_K_M", 0)
    assert difference == pytest.approx(1.75)


def test_the_browser_uses_the_same_formula():
    cases = [[model, params, cache] for model in ({}, layout_from_config(QWEN_7B)) for params in (0, 7, 32)
             for cache in (*CACHE_TYPE_BYTES, "", "Q8_0", "unknown")]
    script = """
      import { contextBytesPerToken } from './static/js/cookbook/domain/serve/contextMemory.js';
      console.log(JSON.stringify(CASES.map(c => contextBytesPerToken(...c))));
    """.replace("CASES", json.dumps(cases))
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)

    assert json.loads(result.stdout) == pytest.approx([bytes_per_token(*case) for case in cases])


def test_the_scan_reads_downloaded_models(tmp_path):
    repo = tmp_path / "hub" / "models--org--Qwen-GGUF" / "snapshots" / "abc"
    repo.mkdir(parents=True)
    (repo / "mmproj-F16.gguf").write_bytes(gguf(clip__block_count=99))
    (repo / "Qwen-Q4_K_M.gguf").write_bytes(QWEN_GGUF)
    folder = tmp_path / "models" / "Llama"
    folder.mkdir(parents=True)
    (folder / "config.json").write_text(json.dumps(LLAMA_8B))
    broken = tmp_path / "models" / "Broken"
    broken.mkdir()
    (broken / "config.json").write_text("{not json")

    script = _cached_model_scan_script([str(tmp_path / "models")], add_hf_cache=str(tmp_path / "hub"))
    result = subprocess.run([sys.executable, "-"], input=script, capture_output=True, text=True, check=True,
                            env={"HOME": str(tmp_path), "PATH": ""}, cwd=tmp_path)

    layouts = {m["repo_id"]: m["layout"] for m in json.loads(result.stdout)}
    assert layouts["org/Qwen-GGUF"] == layout(QWEN_GGUF)
    assert layouts["Llama"] == layout_from_config(LLAMA_8B)
    assert layouts["Broken"] == {}


def test_a_missing_folder_gives_no_layout(tmp_path):
    assert layout_from_folder(str(tmp_path / "absent")) == {}


def test_hybrid_layer_types_and_jamba_period_exclude_recurrent_layers_from_kv():
    qwen_hybrid = {
        "num_hidden_layers": 16,
        "num_attention_heads": 16,
        "num_key_value_heads": 4,
        "hidden_size": 2048,
        "layer_types": ["linear_attention"] * 12 + ["full_attention"] * 4,
    }
    jamba_hybrid = {
        "num_hidden_layers": 8,
        "num_attention_heads": 8,
        "num_key_value_heads": 2,
        "hidden_size": 1024,
        "attn_layer_period": 4,
        "attn_layer_offset": 1,
    }

    assert layout_from_config(qwen_hybrid)["kv_values_per_token"] == 4 * 2 * 4 * 128
    assert layout_from_config(jamba_hybrid)["kv_values_per_token"] == 2 * 2 * 2 * 128


def test_gguf_mla_metadata_matches_deepseek_compressed_kv_layout():
    deepseek_gguf = gguf(
        deepseek2__block_count=61,
        deepseek2__context_length=163840,
        deepseek2__embedding_length=7168,
        deepseek2__attention__head_count=128,
        deepseek2__attention__head_count_kv=128,
        deepseek2__attention__kv_lora_rank=512,
        deepseek2__rope__dimension_count=64,
    )
    deepseek_key_diff_gguf = gguf(
        deepseek2__block_count=61,
        deepseek2__embedding_length=7168,
        deepseek2__attention__head_count=128,
        deepseek2__attention__head_count_kv=128,
        deepseek2__attention__kv_lora_rank=512,
        deepseek2__attention__key_length=192,
        deepseek2__attention__value_length=128,
    )

    assert layout(deepseek_gguf) == {"context_length": 163840, "kv_values_per_token": 61 * 576}
    assert layout(deepseek_key_diff_gguf) == {"kv_values_per_token": 61 * 576}
