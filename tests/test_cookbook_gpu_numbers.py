"""The GPU number chosen on the page means the same card when a model starts."""
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

import routes.cookbook_routes as cookbook_routes
from routes.cookbook import gpu_probe
from routes.cookbook_helpers import ServeRequest
from services.hwfit import hardware

# As the directory may return them: Intel graphics, then two AMD cards and a
# third whose name sorts before the second one's.
CARDS = {"card10": ("0x1002", 8), "card0": ("0x8086", 0), "card2": ("0x1002", 16), "card1": ("0x1002", 12)}
EXPECTED = [(0, 12), (1, 16), (2, 8)]


def read(path):
    card, _, field = path.removeprefix("/sys/class/drm/").partition("/device/")
    vendor, gb = CARDS[card]
    return {"vendor": vendor, "mem_info_vram_total": str(gb * 1024 ** 3), "product_name": f"{gb} GB card"}.get(field)


def test_cards_are_counted_like_the_driver_counts_them():
    names = ["card10", "card0-DP-1", "renderD128", "card2", "version", "card1", "card"]
    assert hardware.drm_card_names(names) == ["card1", "card2", "card10"]


def test_the_hardware_scan_numbers_amd_cards_only(monkeypatch):
    def run(cmd):
        if cmd[0] == "ls":
            return "\n".join([*CARDS, "card1-DP-1", "renderD128"])
        return read(cmd[1]) if cmd[0] == "cat" else None

    monkeypatch.setattr(hardware, "_scan", ContextVar("scan", default=hardware.Scan(host="box")))
    monkeypatch.setattr(hardware, "_run", run)
    assert [(card["index"], card["vram_gb"]) for card in hardware._detect_amd()["gpus"]] == EXPECTED


@pytest.mark.asyncio
async def test_the_live_view_uses_the_same_numbers():
    async def shell(command, timeout=None):
        if command.startswith("ls"):
            return "\n".join(CARDS), None
        path = next((word.strip("'\"") for word in command.split() if "/sys/class/drm/" in word), "")
        return (read(path), None) if path else ("rocm", None)

    cards = await gpu_probe._probe_amd_sysfs(shell)
    assert [(card["index"], card["total_mb"] // 1024) for card in cards] == EXPECTED


@pytest.mark.asyncio
@pytest.mark.skipif(cookbook_routes.IS_WINDOWS, reason="reads the bash runner")
async def test_cuda_counts_by_slot_when_a_model_starts(monkeypatch, tmp_path):
    async def launched(*args, **kwargs):
        return 0, b"", b""

    async def available(*args, **kwargs):
        return True

    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path)
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "_binary_available", available)
    monkeypatch.setattr(cookbook_routes, "run_local_tmux_launch_async", launched)
    endpoint = next(route.endpoint for route in cookbook_routes.setup_cookbook_routes().routes
                    if route.path == "/api/model/serve")
    request = SimpleNamespace(state=SimpleNamespace(local_model_authority=True, current_user="admin"), app=None, headers={})
    answer = await endpoint(request, ServeRequest(
        repo_id="org/model", cmd="CUDA_VISIBLE_DEVICES=1 vllm serve org/model --port 8123", gpus="1"))
    assert answer["ok"] is True
    lines = "".join(path.read_text() for path in tmp_path.glob("*.sh")).splitlines()
    order = lines.index("export CUDA_DEVICE_ORDER=PCI_BUS_ID")
    assert order < next(i for i, line in enumerate(lines) if "vllm serve org/model" in line)
