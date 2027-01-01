"""MLX LoRA references must retain their identity and trust boundary at CLI launch."""
import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(params=[False, True], ids=["shared-trust", "standalone"])
def sidecar(request, monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "mlx_lora_contract", Path(__file__).resolve().parents[1] / "scripts/mlx_image_server.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if request.param:
        monkeypatch.setattr(mod, "_import_model_trust", lambda: None)
    root = tmp_path / "adapters"
    root.mkdir()
    mod._args = SimpleNamespace(
        model="example/image-model", revision="", steps=1, width=64, height=64,
        lora_paths=[], lora_scales=[], allowed_model_root=[str(root)],
    )
    seen = []
    monkeypatch.setattr(mod, "_resolve_cli", lambda name: "/operator/bin/mflux-generate")

    def run(argv, **kwargs):
        seen.append(argv)
        Path(argv[argv.index("--output") + 1]).write_bytes(b"fixture")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", run)
    return mod, root, seen, TestClient(mod.app, base_url="http://127.0.0.1")


def generate(client):
    return client.post("/v1/images/generations", json={"prompt": "fixture", "size": "64x64"})


def test_lora_repo_file_and_confined_local_file_reach_cli(sidecar):
    mod, root, seen, client = sidecar
    local = root / "adapter with spaces.safetensors"
    local.touch()
    refs = ["example/collection:weights.safetensors", "example/adapter", str(local)]
    mod._args.lora_paths = refs
    assert generate(client).status_code == 200
    assert len(seen) == 1
    argv = seen[0]
    start = argv.index("--lora-paths") + 1
    assert argv[start:start + len(refs)] == refs


@pytest.mark.parametrize("ref", [
    "example/collection:../weights.safetensors",
    "example/collection:/weights.safetensors",
    "example/collection:weights.bin",
    "example/collection:weights.safetensors:extra",
    "https://example/collection:weights.safetensors",
    "example/collection:--weights.safetensors",
    "../weights.safetensors",
])
def test_malformed_lora_reference_never_launches(sidecar, ref):
    mod, _, seen, client = sidecar
    mod._args.lora_paths = [ref]
    assert generate(client).status_code == 403
    assert seen == []


@pytest.mark.parametrize("kind", ["outside", "symlink", "unconfigured", "pickle", "missing", "directory"])
def test_local_lora_must_be_existing_confined_safetensors_file(sidecar, tmp_path, kind):
    mod, root, seen, client = sidecar
    outside = tmp_path / "outside.safetensors"
    outside.touch()
    local = root / "adapter.safetensors"
    if kind == "outside":
        local = outside
    elif kind == "symlink":
        local.symlink_to(outside)
    elif kind == "unconfigured":
        local.touch()
        mod._args.allowed_model_root = []
    elif kind == "pickle":
        local = root / "adapter.bin"
        local.touch()
    elif kind == "directory":
        local.mkdir()
    mod._args.lora_paths = [str(local)]
    assert generate(client).status_code == 403
    assert seen == []


@pytest.mark.parametrize("reference", ["example/adapter", "example/collection:weights.safetensors"])
def test_repo_reference_cannot_shadow_local_file(sidecar, monkeypatch, tmp_path, reference):
    mod, _, seen, client = sidecar
    monkeypatch.chdir(tmp_path)
    local = tmp_path / reference
    local.parent.mkdir(exist_ok=True)
    local.touch()
    mod._args.lora_paths = [reference]
    assert generate(client).status_code == 403
    assert seen == []


def test_repo_file_does_not_bypass_enforced_allowlist(sidecar):
    mod, _, seen, _ = sidecar
    mod._args.enforce_allowlist = True
    mod._args.lora_paths = ["example/collection:weights.safetensors"]
    from fastapi import HTTPException
    _, policy = mod._load_trust_policy_from_args()
    with pytest.raises(HTTPException) as exc:
        mod._validate_mflux_options(policy)
    assert exc.value.status_code == 403
    assert seen == []
