"""Models are only recommended in a format that the generation of the card can serve."""
import shlex

import pytest

from routes.hwfit_routes import _apply_manual_hardware
from services.hwfit import fit, hardware
from tests.hwfit_publication_fixtures import publication_catalog  # noqa: F401

pytestmark = pytest.mark.usefixtures("publication_catalog")

P100 = "16276, Tesla P100-PCIE-16GB"
RTX_4090 = "24564, NVIDIA GeForce RTX 4090"


def machine(monkeypatch, cards="", compute_cap=None, rocminfo=""):
    """detect_system() for a server that gives these answers over SSH."""
    monkeypatch.setattr(hardware, "_cache_by_host", {})
    asked = []

    def run(command):
        words = shlex.split(command) if isinstance(command, str) else command
        line = " ".join(words)
        asked.append(line)
        if "nvidia-smi" in line:
            return compute_cap if "compute_cap" in line else cards or None
        if "rocminfo" in line:
            return rocminfo or None
        if words[0] == "ls":
            return "card1\nrenderD128" if rocminfo else None
        return {"/proc/meminfo": "MemTotal: 65536000 kB\nMemAvailable: 60000000 kB",
                "/sys/class/drm/card1/device/vendor": "0x1002" if rocminfo else None,
                "/sys/class/drm/card1/device/mem_info_vram_total": str(16 * 1024 ** 3) if rocminfo else None,
                }.get(words[-1], "Linux" if words[0] == "uname" else None)

    monkeypatch.setattr(hardware, "_run", run)
    system = hardware.detect_system(host="gpu-box", platform="linux")
    system["asked"] = asked
    return system


def for_vllm_only(system):
    """The recommended models that have no GGUF file."""
    names = {row["name"] for row in fit.rank_models(system, limit=200)}
    assert "Qwen/Qwen3.5-9B" in names, "models with a GGUF file are always there"
    return names & {"Qwen/Qwen2.5-3B-Instruct-AWQ", "test/native-FP8", "microsoft/Phi-mini-MoE-instruct"}


@pytest.mark.parametrize("cards, compute_cap", [
    (f"{P100}\n{P100}", "6.0\n6.0"),
    ("16384, Tesla V100-SXM2-16GB", "7.0"),
])
def test_pascal_and_volta_get_gguf_models(monkeypatch, cards, compute_cap):
    system = machine(monkeypatch, cards, compute_cap)
    assert not for_vllm_only(system)


@pytest.mark.parametrize("cards, compute_cap", [
    (RTX_4090, "8.9"),
    ("11264, NVIDIA GeForce RTX 2080 Ti", "7.5"),
    (f"{P100}\n{RTX_4090}", "6.0\n8.9"),  # vLLM can run on the newer card
    ("16384, Tesla V100-SXM2-16GB", None),  # an nvidia-smi that does not know the field
])
def test_other_cards_keep_all_formats(monkeypatch, cards, compute_cap):
    system = machine(monkeypatch, cards, compute_cap)
    assert system["gpu_count"] == len(cards.splitlines())
    assert for_vllm_only(system)


def test_a_consumer_radeon_gets_gguf_models(monkeypatch):
    """The family was detected, but it did not reach the ranking."""
    system = machine(monkeypatch, rocminfo="  Name:  gfx1200\n")
    assert (system["backend"], system["gpu_family"]) == ("rocm", "rdna")
    assert not for_vllm_only(system)


def test_a_simulated_card_is_not_limited_by_the_real_one(monkeypatch):
    system = _apply_manual_hardware(machine(monkeypatch, P100, "6.0"), "gpu", "1", "24", "", "cuda")
    assert for_vllm_only(system)
