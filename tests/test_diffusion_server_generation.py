"""The image server with a stand-in for PyTorch: turns, memory and progress."""
import importlib.util
import io
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/diffusion_server.py"


class OutOfMemory(RuntimeError):
    pass


class Module:
    pass


class Pipeline:
    """Needs `needs` GB on a card of 12 GB, less with each offload mode."""

    def __init__(self, needs, components=None):
        self.needs, self.mode, self._all_hooks = needs, "gpu", []
        self.components = components or {"transformer": Module(), "vae": Module()}
        self.log, self.active, self.release = [], 0, None

    def __call__(self, *, prompt, num_inference_steps, image=None, callback_on_step_end=None, **_):
        self.active += 1
        self.log.append((prompt, self.mode, self.active))
        try:
            callback_on_step_end(self, 0, 0, {})
            if self.release:
                self.release.wait(5)
            time.sleep(0.02)
            if self.needs[self.mode] > 12:
                raise OutOfMemory("CUDA out of memory. Tried to allocate 1.50 GiB.")
            return types.SimpleNamespace(images=[Image.new("RGB", (8, 8))])
        finally:
            self.active -= 1

    def to(self, device):
        self.mode = {"cuda": "gpu", "cpu": "cpu"}[device]
        return self

    def remove_all_hooks(self):
        self._all_hooks = []

    def enable_model_cpu_offload(self):
        self.mode, self._all_hooks = "components", ["hook"]

    def enable_sequential_cpu_offload(self):
        self.mode = "layers"


@pytest.fixture
def server(monkeypatch):
    torch = types.ModuleType("torch")
    torch.bfloat16 = torch.float16 = torch.float32 = None
    torch.nn = types.SimpleNamespace(Module=Module)
    torch.cuda = types.SimpleNamespace(OutOfMemoryError=OutOfMemory, is_available=lambda: True, empty_cache=lambda: None)
    for name in ("xformers", "xformers.ops", "xformers.ops.fmha"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "torch", torch)
    spec = importlib.util.spec_from_file_location("diffusion_server_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._args = types.SimpleNamespace(steps=4, guidance_scale=3.5, negative_prompt="", width=64, height=64)
    module.load_model = lambda: None
    module.client = TestClient(module.app, base_url="http://localhost", raise_server_exceptions=False)
    return module


def generate(server, prompt="a boat", **more):
    return server.client.post("/v1/images/generations", json={"prompt": prompt, "size": "64x64", **more})


@pytest.mark.parametrize("needs, modes", [
    ({"gpu": 8}, ["gpu"]),
    ({"gpu": 16, "components": 11}, ["gpu", "components"]),
    ({"gpu": 16, "components": 13, "layers": 3}, ["gpu", "components", "layers"]),
])
def test_an_image_is_tried_again_with_less_memory(server, needs, modes):
    server._pipe = pipe = Pipeline(needs)
    assert len(generate(server).json()["data"]) == 1
    assert [mode for _, mode, _ in pipe.log] == modes
    assert generate(server, "the next one").status_code == 200
    assert [mode for prompt, mode, _ in pipe.log if prompt == "the next one"] == modes[-1:], "it stays in that mode"


def test_the_error_says_what_to_do(server):
    server._pipe = Pipeline({"gpu": 90, "components": 60, "layers": 30})
    reply = generate(server, request_id="r1")
    assert reply.status_code == 507
    assert "ran out of memory" in reply.json()["detail"]
    assert server.client.get("/v1/images/progress/r1").json()["status"] == "error"


def test_a_pipeline_on_another_gpu_keeps_its_setup(server):
    server._pipe = Pipeline({"gpu": 16, "components": 11})
    server._img2img_pipe = other = Pipeline({"components": 5})
    other.enable_model_cpu_offload()
    assert generate(server).status_code == 200
    assert (other.mode, other._all_hooks) == ("components", ["hook"])


def test_requests_take_turns(server):
    """Two images at once shared one pipeline, which holds the state of its image."""
    server._pipe = pipe = Pipeline({"gpu": 8})
    with ThreadPoolExecutor(3) as pool:
        replies = list(pool.map(lambda n: generate(server, str(n)), range(3)))
    assert [r.status_code for r in replies] == [200] * 3
    assert max(active for _, _, active in pipe.log) == 1


def test_progress_is_reported_during_an_edit(server):
    """An edit ran on the main loop, so nothing else got an answer until it was done."""
    server._pipe = pipe = Pipeline({"gpu": 8})
    pipe.release = threading.Event()
    picture = io.BytesIO()
    Image.new("RGB", (8, 8)).save(picture, "PNG")
    with server.client as client, ThreadPoolExecutor(1) as pool:
        edit = pool.submit(client.post, "/v1/images/edits", data={"prompt": "blue", "size": "64x64", "request_id": "e1"},
                           files={"image": ("a.png", picture.getvalue())})
        while not pipe.log:
            time.sleep(0.01)
        progress = client.get("/v1/images/progress/e1").json()
        was_running = not edit.done()
        pipe.release.set()
        assert edit.result().status_code == 200
    assert (progress["status"], progress["step"], was_running) == ("running", 1, True)
