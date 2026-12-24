"""Finding GGUF versions of the models in the catalog."""
import io
import json
from urllib.parse import parse_qs, urlparse

import pytest

from services.hwfit import hf_discovery, models
from services.hwfit.fit import analyze_model

COLLECTIONS = {
    "openai": ["openai/gpt-oss-20b"],
    "Qwen": ["Qwen/Qwen3.8-27B", "Qwen/Qwen2-7B", "Qwen/Qwen3-8B", "Qwen/Qwen3-8B-GGUF", "Qwen/Qwen3-32B"],
    "meta-llama": ["meta-llama/Llama-3.1-70B-Instruct"],
    "zai-org": ["zai-org/GLM-4-32B-0414"],
}
# Each publisher's repositories with the base model each declares.
GGUF = {
    "unsloth": {"gpt-oss-20b-GGUF": "openai/gpt-oss-20b", "Qwen3.8-27B-GGUF": "Qwen/Qwen3.8-27B", "Qwen3-32B-GGUF": "other/Qwen3-32B-tuned"},
    "ggml-org": {"gpt-oss-20b-GGUF": "openai/gpt-oss-20b"},
    "bartowski": {"Qwen_Qwen3.8-27B-GGUF": "Qwen/Qwen3.8-27B", "Samantha-Qwen-2-7B-GGUF": "Qwen/Qwen2-7B",
                  "Meta-Llama-3.1-70B-Instruct-GGUF": "meta-llama/Llama-3.1-70B-Instruct",
                  "THUDM_GLM-4-32B-0414-GGUF": "THUDM/GLM-4-32B-0414"},
}


class Page(io.BytesIO):
    headers = {}


@pytest.fixture
def hub(monkeypatch, tmp_path):
    """A stand-in for the Hugging Face listings. Owners in ``down`` do not answer."""
    down = set()

    def urlopen(request, timeout):
        url = urlparse(request.full_url)
        query = parse_qs(url.query)
        owner = query["owner" if url.path.endswith("collections") else "author"][0]
        if owner in down:
            raise OSError("unreachable")
        if url.path.endswith("collections"):
            items = [{"type": "model", "id": name, "numParameters": 8_000_000_000, "pipeline_tag": "text-generation"}
                     for name in COLLECTIONS.get(owner, [])]
            return Page(json.dumps([{"title": "all", "items": items}]).encode())
        return Page(json.dumps([{"id": f"{owner}/{name}", "tags": ["gguf", f"base_model:{base}", f"base_model:quantized:{base}"]}
                                for name, base in GGUF[owner].items()]).encode())

    monkeypatch.setattr(hf_discovery.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hf_discovery, "HF_COLLECTION_MODELS_CACHE", tmp_path / "models.json")
    monkeypatch.setattr(hf_discovery, "MLX_COMMUNITY_CACHE", tmp_path / "mlx.json")
    return down


def refreshed():
    rows = hf_discovery.refresh_hf_collection_models_cache(force=True)
    assert rows == hf_discovery.load_cached_hf_collection_models()
    return {row["name"]: [source["repo"] for source in row.get("gguf_sources", [])] for row in rows}


def test_each_model_gets_the_repositories_made_from_it(hub):
    assert refreshed() == {
        "openai/gpt-oss-20b": ["unsloth/gpt-oss-20b-GGUF", "ggml-org/gpt-oss-20b-GGUF"],
        "Qwen/Qwen3.8-27B": ["unsloth/Qwen3.8-27B-GGUF", "bartowski/Qwen_Qwen3.8-27B-GGUF"],
        # A fine-tune that names the original as its base is another model,
        "Qwen/Qwen2-7B": [],
        # and so is one that has the same name but declares another base.
        "Qwen/Qwen3-32B": [],
        "Qwen/Qwen3-8B": ["Qwen/Qwen3-8B-GGUF"],
        "Qwen/Qwen3-8B-GGUF": [],
        "meta-llama/Llama-3.1-70B-Instruct": ["bartowski/Meta-Llama-3.1-70B-Instruct-GGUF"],
        # The maker renamed its account after this was published.
        "zai-org/GLM-4-32B-0414": ["bartowski/THUDM_GLM-4-32B-0414-GGUF"],
    }


def test_what_is_known_stays_when_a_listing_fails(hub):
    before = refreshed()
    hub.update({"unsloth", "openai"})
    assert refreshed() == before

    hub.update({*COLLECTIONS, *GGUF, *(source["owner"] for source in hf_discovery.HF_COLLECTION_SOURCES)})
    assert refreshed() == before


def test_a_failing_mlx_listing_does_not_stop_the_others(hub):
    hub.add("mlx-community")
    with pytest.raises(OSError):
        models.refresh_dynamic_catalogs(force=True)
    assert hf_discovery.load_cached_hf_collection_models()


@pytest.mark.parametrize("target", ["", "Q4_K_M"])
def test_a_gguf_version_does_not_lower_the_rating_on_several_gpus(target):
    model = {"name": "org/Model-30B", "parameters_raw": 30_000_000_000, "quantization": "BF16", "context_length": 8192}
    system = {"has_gpu": True, "backend": "cuda", "gpu_vram_gb": 96, "gpu_count": 4, "available_ram_gb": 8, "total_ram_gb": 16}
    plain, with_gguf = (analyze_model({**model, **extra}, system, target_quant=target or None)
                        for extra in ({}, {"gguf_sources": [{"repo": "org/Model-30B-GGUF"}]}))
    assert plain["fit_level"] != "too_tight"
    assert with_gguf["fit_level"] == plain["fit_level"]
