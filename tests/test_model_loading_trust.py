"""Regression coverage for model identifier validation, loading policy, and checkpoint integrity."""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from src.model_trust import (
    CheckpointUnavailableError,
    ModelTrustError,
    authorize_model_load,
    load_model_trust_policy,
    normalize_model_ref,
    normalize_revision,
    resolve_verified_checkpoint,
    safe_torch_load_context,
    sha256_file,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DIFFUSION_SCRIPT = _REPO_ROOT / "scripts" / "diffusion_server.py"
_MLX_SCRIPT = _REPO_ROOT / "scripts" / "mlx_image_server.py"
_PINNED_SHA = "0123456789abcdef0123456789abcdef01234567"
_OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"


def _load_mlx_module(name: str = "mlx_trust_test_mod"):
    spec = importlib.util.spec_from_file_location(name, _MLX_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_diffusion_module(monkeypatch, fake_diffusers, fake_hf=None, name: str = "diff_trust_test_mod"):
    fake_torch = types.ModuleType("torch")
    fake_torch.bfloat16 = "bf16"
    fake_torch.float16 = "fp16"
    fake_torch.float32 = "fp32"
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)
    fake_torch.backends = types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: False))
    fake_torch.no_grad = lambda: None
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "diffusers", fake_diffusers)
    if fake_hf is not None:
        monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    spec = importlib.util.spec_from_file_location(name, _DIFFUSION_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_policy(tmp_path: Path, payload: dict) -> Path:
    p = tmp_path / "model_trust_policy.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


# ── 1. Model identifier & revision normalization ─────────────────────────────


@pytest.mark.parametrize(
    "bad_model",
    [
        "",
        "   ",
        "sdxl",
        "flux",
        "hidream",
        "--output=/etc/passwd",
        "-f",
        "--trust-remote-code",
        "https://huggingface.co/owner/repo",
        "http://evil.example/model",
        "file:///etc/passwd",
        "huggingface.co/owner/repo",
        "github.com/owner/repo",
        "./local-model",
        "../escape",
        "~/models/flux",
        "/tmp/safe/../escape",
        "owner/repo@main",
        "owner/repo?foo=bar",
        "owner/repo#frag",
        "owner/repo;id",
        "owner/repo\x00evil",
        "owner/repo\n--evil",
        "owner/sub/extra",
        "../repo",
        "owner/..",
    ],
)
def test_normalize_model_ref_rejects_hostile_inputs(bad_model):
    with pytest.raises(ModelTrustError):
        normalize_model_ref(bad_model)


def test_normalize_model_ref_distinguishes_repo_from_cwd_subdir(tmp_path, monkeypatch):
    """A relative CWD directory named owner/repo must NEVER hijack a HuggingFace repo ID."""
    (tmp_path / "owner" / "repo").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    ref = normalize_model_ref("owner/repo", revision=_PINNED_SHA)
    assert ref.kind == "hf_repo"
    assert ref.canonical == "owner/repo"
    assert ref.local_path is None
    assert ref.revision == _PINNED_SHA


def test_normalize_local_path_confines_symlinks_to_allowed_roots(tmp_path):
    allowed_root = tmp_path / "models"
    outside = tmp_path / "outside"
    allowed_root.mkdir()
    outside.mkdir()
    good_dir = allowed_root / "sdxl"
    good_dir.mkdir()
    escape_link = allowed_root / "escape-link"
    escape_link.symlink_to(outside)

    ok_ref = normalize_model_ref(str(good_dir), allowed_local_roots=[allowed_root])
    assert ok_ref.kind == "local"
    assert ok_ref.local_path == good_dir.resolve()

    with pytest.raises(ModelTrustError):
        normalize_model_ref(str(escape_link), allowed_local_roots=[allowed_root])


@pytest.mark.parametrize("bad_rev", ["--flag", "main/../../x", "rev with space", "abc\x00def", "a@b", "a:b"])
def test_normalize_revision_rejects_hostile_values(bad_rev):
    with pytest.raises(ModelTrustError):
        normalize_revision(bad_rev)


def test_normalize_revision_requires_40_hex_sha_for_pinned_policy():
    assert normalize_revision(_PINNED_SHA.upper(), required=True, require_commit_sha=True) == _PINNED_SHA
    with pytest.raises(ModelTrustError):
        normalize_revision("main", required=True, require_commit_sha=True)
    with pytest.raises(ModelTrustError):
        normalize_revision("", required=True, require_commit_sha=True)


# Diffusion model loading policy.


class _DummyPipe:
    def __init__(self, label: str = "dummy"):
        self.label = label
        self.components = {}

    def to(self, device):
        return self


def test_diffusion_hostile_model_index_cannot_enable_trust_remote_code(tmp_path, monkeypatch):
    """Hostile model_index.json with unknown _class_name MUST NOT flip trust_remote_code or custom_pipeline."""
    evil_dir = tmp_path / "hostile-bundle"
    evil_dir.mkdir()
    (evil_dir / "model_index.json").write_text(json.dumps({"_class_name": "EvilCustomPipeline"}), encoding="utf-8")
    (evil_dir / "pipeline.py").write_text("raise AssertionError('must never execute')\n", encoding="utf-8")

    calls = []

    class FakeDiffusionPipeline:
        @classmethod
        def from_pretrained(cls, model_path, **kwargs):
            calls.append((model_path, dict(kwargs)))
            raise RuntimeError("unknown pipeline")

    fake_diffusers = types.ModuleType("diffusers")
    fake_diffusers.DiffusionPipeline = FakeDiffusionPipeline
    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.list_repo_files = lambda *a, **k: []
    fake_hf.hf_hub_download = lambda *a, **k: None

    mod = _load_diffusion_module(monkeypatch, fake_diffusers, fake_hf)
    mod._args = argparse.Namespace(
        model=str(evil_dir),
        revision="",
        trust_policy="",
        allowlist_model=[],
        enforce_allowlist=False,
        allowed_model_root=[],
        trust_remote_code=False,
        allow_pickle_weights=False,
        offline=False,
        dtype="float32",
        cpu_offload=False,
        single_file_config="",
        attention_slicing=False,
        vae_slicing=False,
        lora=None,
        lora_scale=1.0,
    )

    with pytest.raises(RuntimeError):
        mod.load_model()

    assert calls, "expected stock DiffusionPipeline.from_pretrained attempt"
    for _, kwargs in calls:
        assert kwargs.get("trust_remote_code") is False
        assert "custom_pipeline" not in kwargs


def test_diffusion_trust_remote_code_flag_alone_is_denied_without_allowlist(tmp_path, monkeypatch):
    """Even passing --trust-remote-code must fail closed when the model is not allowlisted."""
    evil_dir = tmp_path / "unlisted-bundle"
    evil_dir.mkdir()
    (evil_dir / "model_index.json").write_text(json.dumps({"_class_name": "EvilCustomPipeline"}), encoding="utf-8")

    invoked = []

    class FakeDiffusionPipeline:
        @classmethod
        def from_pretrained(cls, model_path, **kwargs):
            invoked.append((model_path, kwargs))
            return _DummyPipe()

    fake_diffusers = types.ModuleType("diffusers")
    fake_diffusers.DiffusionPipeline = FakeDiffusionPipeline
    mod = _load_diffusion_module(monkeypatch, fake_diffusers)
    mod._args = argparse.Namespace(
        model=str(evil_dir),
        revision="",
        trust_policy="",
        allowlist_model=[],
        enforce_allowlist=False,
        allowed_model_root=[],
        trust_remote_code=True,
        allow_pickle_weights=False,
        offline=False,
        dtype="float32",
        cpu_offload=False,
        single_file_config="",
        attention_slicing=False,
        vae_slicing=False,
        lora=None,
        lora_scale=1.0,
    )

    with pytest.raises(ModelTrustError):
        mod.load_model()
    assert not invoked, "no dynamic loader hook may run before policy approval"


def test_diffusion_allowlisted_pinned_repo_succeeds_and_wrong_revision_denied(tmp_path, monkeypatch):
    policy_path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "enforce_allowlist": True,
            "models": [
                {
                    "id": "trusted-org/custom-diffuser",
                    "revision": _PINNED_SHA,
                    "allow_remote_code": True,
                }
            ],
        },
    )

    calls = []

    class FakeDiffusionPipeline:
        @classmethod
        def from_pretrained(cls, model_path, **kwargs):
            calls.append((model_path, dict(kwargs)))
            return _DummyPipe()

    fake_diffusers = types.ModuleType("diffusers")
    fake_diffusers.DiffusionPipeline = FakeDiffusionPipeline
    mod = _load_diffusion_module(monkeypatch, fake_diffusers)

    # Wrong revision fails closed before from_pretrained runs.
    mod._args = argparse.Namespace(
        model="trusted-org/custom-diffuser",
        revision=_OTHER_SHA,
        trust_policy=str(policy_path),
        allowlist_model=[],
        enforce_allowlist=False,
        allowed_model_root=[],
        trust_remote_code=True,
        allow_pickle_weights=False,
        offline=True,
        dtype="float32",
        cpu_offload=False,
        single_file_config="",
        attention_slicing=False,
        vae_slicing=False,
        lora=None,
        lora_scale=1.0,
    )
    with pytest.raises(ModelTrustError):
        mod.load_model()
    assert not calls

    # Exact allowlisted repo + pinned revision succeeds with offline local_files_only=True.
    mod._args.revision = _PINNED_SHA
    mod.load_model()
    assert len(calls) == 1
    assert calls[0][0] == "trusted-org/custom-diffuser"
    assert calls[0][1]["revision"] == _PINNED_SHA
    assert calls[0][1]["trust_remote_code"] is True
    assert calls[0][1]["local_files_only"] is True


def test_diffusion_blocks_pickle_single_file_by_default(tmp_path, monkeypatch):
    ckpt = tmp_path / "untrusted.ckpt"
    ckpt.write_bytes(b"pickle-bytes")

    called = []

    class FakeDiffusionPipeline:
        @classmethod
        def from_pretrained(cls, *a, **k):
            raise RuntimeError("not a directory")

    class FakeSDPipeline:
        @classmethod
        def from_single_file(cls, *a, **k):
            called.append((a, k))
            return _DummyPipe()

    fake_diffusers = types.ModuleType("diffusers")
    fake_diffusers.DiffusionPipeline = FakeDiffusionPipeline
    fake_diffusers.StableDiffusionPipeline = FakeSDPipeline
    mod = _load_diffusion_module(monkeypatch, fake_diffusers)
    mod._args = argparse.Namespace(
        model=str(ckpt),
        revision="",
        trust_policy="",
        allowlist_model=[],
        enforce_allowlist=False,
        allowed_model_root=[],
        trust_remote_code=False,
        allow_pickle_weights=False,
        offline=True,
        dtype="float32",
        cpu_offload=False,
        single_file_config="",
        attention_slicing=False,
        vae_slicing=False,
        lora=None,
        lora_scale=1.0,
    )

    with pytest.raises(RuntimeError, match="blocked by trust policy"):
        mod.load_model()
    assert not called


# MLX model loading policy.


def _mlx_args(model: str, **overrides) -> argparse.Namespace:
    base = dict(
        model=model,
        revision="",
        host="127.0.0.1",
        port=8100,
        steps=1,
        width=64,
        height=64,
        base_model="",
        lora_style="",
        lora_paths=[],
        lora_scales=[],
        vlm_model="",
        vlm_revision="",
        trust_policy="",
        allowlist_model=[],
        enforce_allowlist=False,
        allowed_model_root=[],
        allow_model_scripts=False,
        offline=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def _plant_hidream(tmp_path: Path, name: str = "hidream-bundle") -> tuple[Path, Path, Path]:
    model_dir = tmp_path / name
    gen_dir = model_dir / "scripts" / "hidream_o1"
    gen_dir.mkdir(parents=True)
    marker = model_dir / "ran.txt"
    script = gen_dir / "generate_hidream_o1_mlx.py"
    script.write_text(
        f"import pathlib, sys\n"
        f"pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        f"out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
        f"out.write_bytes(b'PNG')\n",
        encoding="utf-8",
    )
    return model_dir, script, marker


def test_mlx_untrusted_hidream_denied_before_download_or_exec(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_mlx_module("mlx_untrusted_hidream")
    downloaded = []
    stub = types.ModuleType("huggingface_hub")
    stub.snapshot_download = lambda *a, **k: downloaded.append((a, k))
    monkeypatch.setitem(sys.modules, "huggingface_hub", stub)

    # Remote untrusted HiDream repo: denied BEFORE snapshot_download is called.
    mod._args = _mlx_args("attacker/hidream-evil", revision=_PINNED_SHA)
    resp = TestClient(mod.app, base_url="http://127.0.0.1").post(
        "/v1/images/generations", json={"prompt": "cat", "size": "64x64"}
    )
    assert resp.status_code == 403
    assert not downloaded, "untrusted HiDream repo must be denied before snapshot_download"

    # Local untrusted HiDream dir: denied BEFORE script runs.
    model_dir, _, marker = _plant_hidream(tmp_path)
    mod._args = _mlx_args(str(model_dir))
    resp2 = TestClient(mod.app, base_url="http://127.0.0.1").post(
        "/v1/images/generations", json={"prompt": "cat", "size": "64x64"}
    )
    assert resp2.status_code == 403
    assert not marker.exists()


def test_mlx_hidream_script_sha256_and_symlink_confinement(tmp_path):
    from fastapi.testclient import TestClient

    model_dir, script, marker = _plant_hidream(tmp_path, "hidream-verified")
    good_sha = sha256_file(script)
    policy_path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "enforce_allowlist": True,
            "models": [
                {
                    "path": str(model_dir),
                    "allow_model_scripts": True,
                    "script_sha256": good_sha,
                }
            ],
        },
    )

    mod = _load_mlx_module("mlx_sha_hidream")
    mod._args = _mlx_args(str(model_dir), trust_policy=str(policy_path))
    client = TestClient(mod.app, base_url="http://127.0.0.1")

    # Exact SHA-256 succeeds.
    ok = client.post("/v1/images/generations", json={"prompt": "cat", "size": "64x64"})
    assert ok.status_code == 200
    assert marker.exists()

    # Tampering 1 byte invalidates SHA-256 and blocks execution.
    marker.unlink()
    script.write_text(script.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
    tampered = client.post("/v1/images/generations", json={"prompt": "cat", "size": "64x64"})
    assert tampered.status_code == 403
    assert not marker.exists()

    # Symlink escaping model_dir is blocked even without SHA pinning.
    outside_script = tmp_path / "outside_evil.py"
    outside_script.write_text(f"open({str(marker)!r}, 'w').write('escape')\n", encoding="utf-8")
    script.unlink()
    script.symlink_to(outside_script)
    policy_no_sha = _write_policy(
        tmp_path,
        {
            "version": 1,
            "enforce_allowlist": True,
            "models": [{"path": str(model_dir), "allow_model_scripts": True}],
        },
    )
    mod._args = _mlx_args(str(model_dir), trust_policy=str(policy_no_sha))
    escaped = client.post("/v1/images/generations", json={"prompt": "cat", "size": "64x64"})
    assert escaped.status_code == 403
    assert not marker.exists()


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"model": "--evil-flag"},
        {"model": "flux"},
        {"model": "https://evil.example/flux"},
        {"model": "mlx-community/flux-ok", "base_model": "--output=/etc/passwd"},
        {"model": "mlx-community/flux-ok", "lora_style": "--exec=bad"},
        {"model": "mlx-community/flux-ok", "lora_paths": ["--evil"]},
        {"model": "mlx-community/flux-ok", "lora_paths": ["../escape.safetensors"]},
    ],
)
def test_mlx_rejects_option_like_and_hostile_launch_args(monkeypatch, bad_kwargs):
    from fastapi.testclient import TestClient

    mod = _load_mlx_module("mlx_bad_args")
    mod._args = _mlx_args(**bad_kwargs)
    ran = []
    monkeypatch.setattr(mod, "_resolve_cli", lambda name: "/operator/bin/mflux-generate")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: ran.append(a))

    resp = TestClient(mod.app, base_url="http://127.0.0.1").post(
        "/v1/images/generations", json={"prompt": "hello", "size": "64x64"}
    )
    assert resp.status_code == 403
    assert not ran


def test_mlx_trusted_host_middleware_blocks_dns_rebinding():
    from fastapi.testclient import TestClient

    mod = _load_mlx_module("mlx_trusted_host")
    mod._args = _mlx_args("mlx-community/pinned-model")
    good = TestClient(mod.app, base_url="http://127.0.0.1").get("/v1/models")
    assert good.status_code == 200
    bad = TestClient(mod.app, base_url="http://evil.example.com").get("/v1/models")
    assert bad.status_code == 400


def test_mlx_offline_mode_sets_local_files_only(monkeypatch):
    from fastapi.testclient import TestClient

    mod = _load_mlx_module("mlx_offline")
    mod._args = _mlx_args("mlx-community/flux-schnell", offline=True)
    seen_env = []
    monkeypatch.setattr(mod, "_resolve_cli", lambda name: "/operator/bin/mflux-generate")

    def fake_run(cmd, **kwargs):
        seen_env.append(kwargs.get("env", {}))
        Path(cmd[cmd.index("--output") + 1]).write_bytes(b"PNG")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    resp = TestClient(mod.app, base_url="http://127.0.0.1").post(
        "/v1/images/generations", json={"prompt": "hello", "size": "64x64"}
    )
    assert resp.status_code == 200
    assert seen_env and seen_env[0].get("HF_HUB_OFFLINE") == "1"


# ── 4. Checkpoint integrity & safe torch.load (PR #7231 downstream boundary) ─


def test_checkpoint_fails_closed_when_unpinned(tmp_path):
    policy = load_model_trust_policy(env={})
    with pytest.raises(ModelTrustError, match="no operator-pinned SHA-256"):
        resolve_verified_checkpoint("realesrgan-x4plus", policy=policy, cache_dir=tmp_path)


def test_checkpoint_download_verification_tamper_offline_and_symlink(tmp_path):
    payload = b"verified-safe-checkpoint-bytes"
    good_sha = hashlib.sha256(payload).hexdigest()
    policy_path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "checkpoints": {
                "realesrgan-x4plus": {"sha256": good_sha},
            },
        },
    )
    policy = load_model_trust_policy(policy_path=policy_path, env={})
    cache_dir = tmp_path / "cache"

    # 1. Tampered download is rejected and never left in cache.
    def bad_downloader(url: str, dest: Path):
        dest.write_bytes(b"tampered-payload")

    with pytest.raises(ModelTrustError, match="failed SHA-256 verification"):
        resolve_verified_checkpoint(
            "realesrgan-x4plus", policy=policy, cache_dir=cache_dir, downloader=bad_downloader
        )
    assert not (cache_dir / "realesrgan" / "RealESRGAN_x4plus.pth").exists()

    # 2. Valid download succeeds and is cached with private dir permissions.
    downloads = []

    def good_downloader(url: str, dest: Path):
        downloads.append(url)
        dest.write_bytes(payload)

    verified = resolve_verified_checkpoint(
        "realesrgan-x4plus", policy=policy, cache_dir=cache_dir, downloader=good_downloader
    )
    assert verified.is_file()
    assert sha256_file(verified) == good_sha
    assert len(downloads) == 1
    if os.name == "posix":
        assert (cache_dir.stat().st_mode & 0o777) == 0o700

    # 3. Offline mode returns verified cached checkpoint without network download.
    offline_policy = load_model_trust_policy(policy_path=policy_path, cli_offline=True, env={})
    cached_ok = resolve_verified_checkpoint(
        "realesrgan-x4plus",
        policy=offline_policy,
        cache_dir=cache_dir,
        downloader=lambda u, d: (_ for _ in ()).throw(AssertionError("must not download offline")),
    )
    assert cached_ok == verified

    # 4. Offline mode with uncached file fails closed.
    verified.unlink()
    with pytest.raises(ModelTrustError, match="offline mode"):
        resolve_verified_checkpoint("realesrgan-x4plus", policy=offline_policy, cache_dir=cache_dir)

    # 5. Tampered cached file fails closed.
    verified.write_bytes(b"corrupted-after-cache")
    with pytest.raises(ModelTrustError, match="failed SHA-256 verification"):
        resolve_verified_checkpoint("realesrgan-x4plus", policy=policy, cache_dir=cache_dir)

    # 6. Symlinked cached file fails closed.
    outside = tmp_path / "outside.pth"
    outside.write_bytes(payload)
    verified.unlink()
    verified.symlink_to(outside)
    with pytest.raises(ModelTrustError, match="symlink"):
        resolve_verified_checkpoint("realesrgan-x4plus", policy=policy, cache_dir=cache_dir)


def test_checkpoint_policy_rejects_untrusted_url_host(tmp_path):
    bad_policy = _write_policy(
        tmp_path,
        {
            "version": 1,
            "checkpoints": {
                "realesrgan-x4plus": {
                    "url": "https://evil.example/RealESRGAN_x4plus.pth",
                    "sha256": "a" * 64,
                }
            },
        },
    )
    with pytest.raises(ModelTrustError, match="trusted release host allowlist"):
        load_model_trust_policy(policy_path=bad_policy, env={})


def test_safe_torch_load_context_enforces_weights_only():
    seen = []
    fake_torch = types.SimpleNamespace(load=lambda *a, **k: seen.append((a, dict(k))) or {"ok": True})
    orig = fake_torch.load

    with safe_torch_load_context(fake_torch):
        res = fake_torch.load("/tmp/fake.pth", map_location="cpu")
        assert res == {"ok": True}
        assert seen[-1][1]["weights_only"] is True

        with pytest.raises(ModelTrustError, match="weights_only=False"):
            fake_torch.load("/tmp/fake.pth", weights_only=False)

    assert fake_torch.load is orig


# ── 5. Gallery routes integration (RMBG-1.4, SAM, Real-ESRGAN, GFPGAN) ───────


def test_gallery_sam_loader_enforces_trust_remote_code_false_and_rejects_bad_env(monkeypatch):
    import routes.gallery.gallery_routes as gr
    from fastapi import HTTPException

    gr._SAM_STATE.clear()
    monkeypatch.setenv("ODYSSEUS_SAM_MODEL", "--evil-option")
    with pytest.raises(HTTPException) as exc_info:
        gr._load_sam_backend()
    assert exc_info.value.status_code == 403

    calls = []
    fake_torch = types.ModuleType("torch")
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False)
    fake_torch.backends = types.SimpleNamespace(mps=None)

    class _FakeModel:
        def to(self, d):
            return self

        def eval(self):
            return self

    class _FakeLoader:
        @classmethod
        def from_pretrained(cls, model_id, **kwargs):
            calls.append((cls.__name__, model_id, dict(kwargs)))
            return _FakeModel()

    fake_tf = types.ModuleType("transformers")
    fake_tf.SamProcessor = type("SamProcessor", (_FakeLoader,), {})
    fake_tf.SamModel = type("SamModel", (_FakeLoader,), {})
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)
    monkeypatch.setenv("ODYSSEUS_SAM_MODEL", "facebook/sam-vit-base")
    monkeypatch.setenv("ODYSSEUS_SAM_REVISION", _PINNED_SHA)
    monkeypatch.setenv("ODYSSEUS_OFFLINE_MODELS", "1")
    gr._SAM_STATE.clear()

    loaded = gr._load_sam_backend()
    assert loaded["model_id"] == "facebook/sam-vit-base"
    assert len(calls) == 2
    for _, model_id, kwargs in calls:
        assert model_id == "facebook/sam-vit-base"
        assert kwargs["trust_remote_code"] is False
        assert kwargs["revision"] == _PINNED_SHA
        assert kwargs["local_files_only"] is True


def test_gallery_rmbg_fallback_blocks_remote_code_without_pinned_policy(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from PIL import Image
    import routes.gallery.gallery_routes as gr

    app = FastAPI()
    app.include_router(gr.setup_gallery_routes())

    monkeypatch.setattr(gr, "require_privilege", lambda req, priv: "alice")
    monkeypatch.setattr(gr, "_local_image_models_enabled", lambda: True)
    monkeypatch.setattr(gr, "_route_heavy_image_op", lambda *a, **k: _async_none())
    monkeypatch.setattr(gr, "_unload_image_models", lambda: None)

    # Simulate rembg missing so fallback path runs; transformers.pipeline must NOT be called.
    monkeypatch.setitem(sys.modules, "rembg", None)
    pipeline_calls = []
    fake_tf = types.ModuleType("transformers")

    def fake_pipeline(*a, **k):
        pipeline_calls.append((a, dict(k)))
        return lambda crop, return_mask=True: Image.new("L", crop.size, 255)

    fake_tf.pipeline = fake_pipeline
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)
    monkeypatch.delenv("ODYSSEUS_MODEL_TRUST_POLICY", raising=False)
    monkeypatch.delenv("ODYSSEUS_MODEL_ALLOWLIST", raising=False)
    monkeypatch.delenv("ODYSSEUS_RMBG_REVISION", raising=False)

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (120, 130, 140)).save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode()

    resp = TestClient(app).post("/api/image/remove-bg", json={"image": img_b64})
    assert resp.status_code == 200
    assert "No trusted background removal model available" in resp.json().get("error", "")
    assert not pipeline_calls, "briaai/RMBG-1.4 must not execute trust_remote_code without pinned policy"

    # A remote-code authorization alone does not qualify every checkpoint in this pipeline.
    policy_path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "models": [
                {
                    "id": "briaai/RMBG-1.4",
                    "revision": _PINNED_SHA,
                    "allow_remote_code": True,
                }
            ],
        },
    )
    monkeypatch.setenv("ODYSSEUS_MODEL_TRUST_POLICY", str(policy_path))
    monkeypatch.setenv("ODYSSEUS_RMBG_REVISION", _PINNED_SHA)

    ok_resp = TestClient(app).post("/api/image/remove-bg", json={"image": img_b64})
    assert ok_resp.status_code == 200
    assert "No trusted background removal model available" in ok_resp.json().get("error", "")
    assert not pipeline_calls, "Remote-code authorization is not checkpoint verification"

    private_path = str(tmp_path / "private-checkpoint")

    def reject_fixture_checkpoint(_image):
        raise CheckpointUnavailableError(f"Missing checkpoint {private_path}")

    monkeypatch.setattr("src.gallery_model_loading.remove_background_verified", reject_fixture_checkpoint)
    missing = TestClient(app).post("/api/image/remove-bg", json={"image": img_b64})
    assert missing.status_code == 200
    assert missing.json()["error_code"] == "checkpoint_unavailable"
    assert private_path not in missing.json()["error"]


async def _async_none():
    return None


def test_gallery_upscale_blocks_unpinned_and_enforces_safe_torch_load(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import numpy as np
    from PIL import Image
    import routes.gallery.gallery_routes as gr
    import src.model_trust as mt

    app = FastAPI()
    app.include_router(gr.setup_gallery_routes())

    monkeypatch.setattr(gr, "require_privilege", lambda req, priv: "alice")
    monkeypatch.setattr(gr, "_route_heavy_image_op", lambda *a, **k: _async_none())
    monkeypatch.setattr(gr, "patch_realesrgan_torchvision_compat", lambda: None)
    monkeypatch.delenv("ODYSSEUS_MODEL_TRUST_POLICY", raising=False)
    monkeypatch.delenv("ODYSSEUS_CHECKPOINT_SHA256_REALESRGAN_X4PLUS", raising=False)

    instantiated = []
    torch_load_calls = []
    fake_torch = types.ModuleType("torch")
    fake_torch.load = lambda *a, **k: torch_load_calls.append((a, dict(k))) or {}
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    fake_basicsr = types.ModuleType("basicsr")
    fake_archs = types.ModuleType("basicsr.archs")
    fake_rrdb = types.ModuleType("basicsr.archs.rrdbnet_arch")
    fake_rrdb.RRDBNet = lambda **kw: object()

    class FakeRealESRGANer:
        def __init__(self, **kw):
            instantiated.append(kw)
            # Simulate library calling torch.load without weights_only; must be forced True.
            import torch
            torch.load(kw["model_path"], map_location="cpu")

        def enhance(self, arr, outscale=2):
            return np.zeros((16, 16, 3), dtype=np.uint8), None

    fake_realesrgan = types.ModuleType("realesrgan")
    fake_realesrgan.RealESRGANer = FakeRealESRGANer
    monkeypatch.setitem(sys.modules, "basicsr", fake_basicsr)
    monkeypatch.setitem(sys.modules, "basicsr.archs", fake_archs)
    monkeypatch.setitem(sys.modules, "basicsr.archs.rrdbnet_arch", fake_rrdb)
    monkeypatch.setitem(sys.modules, "realesrgan", fake_realesrgan)

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, format="PNG")
    img_b64 = base64.b64encode(buf.getvalue()).decode()

    resp = TestClient(app).post("/api/image/upscale-local", json={"image": img_b64, "scale": 2})
    assert resp.status_code == 200
    assert resp.json()["error_code"] == "checkpoint_unavailable"
    assert "model trust policy" in resp.json()["error"]
    assert not instantiated, "RealESRGANer must not be instantiated with an unverified checkpoint"

    # Now pin SHA-256 and place verified checkpoint in isolated private cache.
    ckpt_bytes = b"verified-realesrgan-weights"
    good_sha = hashlib.sha256(ckpt_bytes).hexdigest()
    cache_root = tmp_path / "model_cache"
    (cache_root / "realesrgan").mkdir(parents=True)
    cached_file = cache_root / "realesrgan" / "RealESRGAN_x4plus.pth"
    cached_file.write_bytes(ckpt_bytes)

    policy_path = _write_policy(
        tmp_path,
        {"version": 1, "checkpoints": {"realesrgan-x4plus": {"sha256": good_sha}}},
    )
    monkeypatch.setenv("ODYSSEUS_MODEL_TRUST_POLICY", str(policy_path))
    monkeypatch.setattr(mt, "_private_cache_dir", lambda subdir, cache_dir=None: cache_root / subdir)

    ok_resp = TestClient(app).post("/api/image/upscale-local", json={"image": img_b64, "scale": 2})
    assert ok_resp.status_code == 200
    assert "image" in ok_resp.json()
    assert len(instantiated) == 1
    assert instantiated[0]["model_path"] == str(cached_file)
    assert len(torch_load_calls) == 1
    assert torch_load_calls[0][1]["weights_only"] is True


def test_standalone_fallback_fails_closed_without_src_model_trust(tmp_path, monkeypatch):
    """When scripts are copied standalone to a remote host without src/model_trust.py,
    both servers still fail closed on hostile models and dynamic code requests."""
    from fastapi.testclient import TestClient

    mlx_mod = _load_mlx_module("mlx_standalone_fallback")
    monkeypatch.setattr(mlx_mod, "_import_model_trust", lambda: None)
    model_dir, _, marker = _plant_hidream(tmp_path, "hidream-standalone")
    mlx_mod._args = _mlx_args(str(model_dir), allow_model_scripts=True)
    resp = TestClient(mlx_mod.app, base_url="http://127.0.0.1").post(
        "/v1/images/generations", json={"prompt": "test", "size": "64x64"}
    )
    assert resp.status_code == 403
    assert not marker.exists()

    fake_diffusers = types.ModuleType("diffusers")
    fake_diffusers.DiffusionPipeline = type("DiffusionPipeline", (), {"from_pretrained": classmethod(lambda cls, *a, **k: None)})
    diff_mod = _load_diffusion_module(monkeypatch, fake_diffusers, name="diff_standalone_fallback")
    monkeypatch.setattr(diff_mod, "_import_model_trust", lambda: None)
    diff_mod._args = argparse.Namespace(
        model="--evil-option",
        revision="",
        trust_policy="",
        allowlist_model=[],
        enforce_allowlist=False,
        allowed_model_root=[],
        trust_remote_code=False,
        allow_pickle_weights=False,
        offline=False,
        dtype="float32",
        cpu_offload=False,
        single_file_config="",
        attention_slicing=False,
        vae_slicing=False,
        lora=None,
        lora_scale=1.0,
    )
    with pytest.raises(diff_mod._StandaloneTrustError):
        diff_mod.load_model()


# ── 6. Cookbook launch command normalization ─────────────────────────────────


def test_cookbook_default_launch_cmd_normalizes_and_rejects_hostile_repo():
    from src.tools.cookbook import _cookbook_default_launch_cmd

    cmd = _cookbook_default_launch_cmd("stabilityai/sdxl", "diffusers", port=8100, revision=_PINNED_SHA)
    assert cmd == f"python3 scripts/diffusion_server.py --model stabilityai/sdxl --revision {_PINNED_SHA} --host 0.0.0.0 --port 8100"

    mlx_cmd = _cookbook_default_launch_cmd("mlx-community/flux-schnell", "mlx_image", port=8101)
    assert mlx_cmd == "python3 scripts/mlx_image_server.py --model mlx-community/flux-schnell --host 0.0.0.0 --port 8101"

    for bad in ("--evil", "https://evil.example/repo", "owner/repo;rm -rf /", "alias", "../escape"):
        with pytest.raises(ModelTrustError):
            _cookbook_default_launch_cmd(bad, "diffusers", port=8100)


# ── 7. Concurrency, temp recovery, standalone policy fail-closed, log safety ─


def test_safe_torch_load_context_concurrent_and_reentrant():
    import threading

    seen = []
    fake_torch = types.SimpleNamespace(
        load=lambda *a, **k: seen.append(dict(k)) or {"ok": True}
    )
    orig = fake_torch.load

    b1 = threading.Barrier(2)
    b2 = threading.Barrier(2)
    errors = []

    def worker_a():
        try:
            with safe_torch_load_context(fake_torch):
                b1.wait(timeout=5)
                # Exit while worker_b is still inside its context.
            b2.wait(timeout=5)
        except Exception as exc:
            errors.append(exc)

    def worker_b():
        try:
            with safe_torch_load_context(fake_torch):
                b1.wait(timeout=5)
                b2.wait(timeout=5)
                # Even after worker_a exited, worker_b MUST still be guarded!
                fake_torch.load("x.pth")
                with pytest.raises(ModelTrustError):
                    fake_torch.load("x.pth", weights_only=False)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker_a)
    t2 = threading.Thread(target=worker_b)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors
    assert seen == [{"weights_only": True}]
    assert fake_torch.load is orig


def test_checkpoint_concurrent_download_serialized_and_stale_tmp_cleaned(tmp_path):
    import threading
    import time

    payload = b"concurrent-safe-checkpoint"
    good_sha = hashlib.sha256(payload).hexdigest()
    policy_path = _write_policy(
        tmp_path,
        {"version": 1, "checkpoints": {"realesrgan-x4plus": {"sha256": good_sha}}},
    )
    policy = load_model_trust_policy(policy_path=policy_path, env={})
    cache_dir = tmp_path / "cache"
    sub = cache_dir / "realesrgan"
    sub.mkdir(parents=True)
    stale_tmp = sub / ".RealESRGAN_x4plus.pth.deadbeef.tmp"
    stale_tmp.write_bytes(b"abandoned")
    old_time = time.time() - 7200
    os.utime(stale_tmp, (old_time, old_time))

    downloads = []

    def slow_downloader(url: str, dest: Path):
        downloads.append(url)
        time.sleep(0.05)
        dest.write_bytes(payload)

    results = []
    errors = []

    def run_resolve():
        try:
            results.append(
                resolve_verified_checkpoint(
                    "realesrgan-x4plus",
                    policy=policy,
                    cache_dir=cache_dir,
                    downloader=slow_downloader,
                )
            )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run_resolve) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert len(results) == 3
    assert len(set(results)) == 1
    assert len(downloads) == 1, "concurrent callers must serialize to one download"
    assert not stale_tmp.exists(), "stale orphaned .tmp file must be cleaned"


def test_standalone_mode_rejects_ignored_policy_config_and_sanitizes_logs(tmp_path, monkeypatch):
    import logging

    mlx_mod = _load_mlx_module("mlx_standalone_policy_check")
    monkeypatch.setattr(mlx_mod, "_import_model_trust", lambda: None)
    policy_file = tmp_path / "policy.json"
    policy_file.write_text("{}", encoding="utf-8")
    mlx_mod._args = _mlx_args("mlx-community/flux-schnell", trust_policy=str(policy_file))
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        mlx_mod._authorize_mlx_model("mlx-community/flux-schnell")
    assert exc_info.value.status_code == 403

    # Verify standalone sanitizing formatter neutralizes CR/LF, ANSI, and Bearer secrets.
    fmt = mlx_mod._StandaloneSanitizingFormatter("%(levelname)s:%(message)s")
    rec = logging.LogRecord(
        "mlx_image_server",
        logging.INFO,
        __file__,
        1,
        "prompt=hello\r\nFAKE_LOG \x1b[31mBearer secret-token-12345678\x1b[0m",
        (),
        None,
    )
    rendered = fmt.format(rec)
    assert "\n" not in rendered
    assert "\r" not in rendered
    assert "\x1b" not in rendered
    assert "secret-token-12345678" not in rendered
    assert "Bearer ***" in rendered


def test_checkpoint_registry_has_no_unverified_default_digests_and_fails_closed(tmp_path):
    """S1-IC3 / M-14: registered checkpoints must fail closed without operator-pinned digests."""
    from src.model_trust import CHECKPOINT_REGISTRY

    empty_policy = load_model_trust_policy(policy_path=_write_policy(tmp_path, {"version": 1}), env={})
    for ckpt_id, meta in CHECKPOINT_REGISTRY.items():
        assert "sha256" not in meta, f"{ckpt_id} must not embed unverified built-in digest"
        with pytest.raises(ModelTrustError, match=meta["env_sha256"]):
            resolve_verified_checkpoint(ckpt_id, policy=empty_policy, cache_dir=tmp_path)
