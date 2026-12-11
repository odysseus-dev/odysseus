"""Checkpoint trust regressions. Fixture bytes are not real model weights."""
import base64
import hashlib
import io
import json
import sys
import types
from pathlib import Path

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

import src.model_trust as mt
import routes.gallery.gallery_routes as gr


@pytest.fixture
def gallery(monkeypatch, tmp_path):
    async def no_proxy(*args, **kwargs):
        return None

    monkeypatch.setattr(gr, "require_privilege", lambda *a: "alice")
    monkeypatch.setattr(gr, "_route_heavy_image_op", no_proxy)
    monkeypatch.setattr(gr, "_local_image_models_enabled", lambda: True)
    monkeypatch.setattr(gr, "_unload_image_models", lambda: None)
    monkeypatch.setattr(gr, "patch_realesrgan_torchvision_compat", lambda: None)
    policy = tmp_path / "policy.json"
    monkeypatch.setenv("ODYSSEUS_MODEL_TRUST_POLICY", str(policy))
    monkeypatch.setenv("ODYSSEUS_OFFLINE_MODELS", "1")
    for entry in mt.CHECKPOINT_REGISTRY.values():
        monkeypatch.delenv(entry["env_sha256"], raising=False)
    cache = tmp_path / "cache"

    def private_dir(subdir, cache_dir=None):
        d = cache / subdir
        d.mkdir(parents=True, exist_ok=True)
        return d

    monkeypatch.setattr(mt, "_private_cache_dir", private_dir)

    def pin(*ids):
        pins = {}
        for checkpoint_id in ids:
            meta = mt.CHECKPOINT_REGISTRY[checkpoint_id]
            data = ("fixture:" + checkpoint_id).encode()
            path = private_dir(meta["subdir"]) / meta["filename"]
            path.write_bytes(data)
            pins[checkpoint_id] = {"sha256": hashlib.sha256(data).hexdigest()}
        policy.write_text(json.dumps({"version": 1, "checkpoints": pins}))

    pin()
    app = FastAPI()
    app.include_router(gr.setup_gallery_routes())
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (20, 40, 60)).save(buf, format="PNG")
    return TestClient(app), {"image": base64.b64encode(buf.getvalue()).decode()}, pin, cache


def test_denoise_requires_both_verified_interpolation_checkpoints(gallery, monkeypatch):
    client, payload, pin, cache = gallery
    calls = []
    torch = types.ModuleType("torch")
    torch.load = lambda *a, **k: {}
    monkeypatch.setitem(sys.modules, "torch", torch)
    realsr = types.ModuleType("realesrgan")
    class Upsampler:
        def __init__(self, **kwargs):
            calls.append(kwargs)
        def enhance(self, arr, outscale):
            return arr, None
    realsr.RealESRGANer = Upsampler
    srvgg = types.ModuleType("realesrgan.archs.srvgg_arch")
    srvgg.SRVGGNetCompact = lambda **kw: object()
    monkeypatch.setitem(sys.modules, "realesrgan", realsr)
    monkeypatch.setitem(sys.modules, "realesrgan.archs", types.ModuleType("realesrgan.archs"))
    monkeypatch.setitem(sys.modules, "realesrgan.archs.srvgg_arch", srvgg)
    pin("realesr-general-x4v3")
    result = client.post("/api/image/denoise", json={**payload, "strength": .25}).json()
    assert result.get("error_code") == "checkpoint_unavailable"
    assert not calls
    pin("realesr-general-x4v3", "realesr-general-wdn-x4v3")
    result = client.post("/api/image/denoise", json={**payload, "strength": .25}).json()
    assert result.get("image")
    assert [Path(p).name for p in calls[0]["model_path"]] == [
        "realesr-general-x4v3.pth", "realesr-general-wdn-x4v3.pth"]
    assert calls[0]["dni_weight"] == [.25, .75]
    (cache / "realesrgan" / "realesr-general-wdn-x4v3.pth").write_bytes(b"tampered")
    result = client.post("/api/image/denoise", json=payload).json()
    assert result.get("error_code") == "model_trust_rejected"
    assert len(calls) == 1


def test_remove_bg_never_uses_implicit_rembg_session(gallery, monkeypatch):
    client, payload, pin, cache = gallery
    calls = []
    rembg = types.ModuleType("rembg")
    def remove(image, session=None):
        calls.append(session)
        return image.convert("RGBA")
    rembg.remove = remove
    monkeypatch.setitem(sys.modules, "rembg", rembg)
    result = client.post("/api/image/remove-bg", json=payload).json()
    assert result.get("error_code") == "checkpoint_unavailable"
    assert not calls


def test_face_disabled_falls_back_without_unbound_exception(gallery, monkeypatch):
    client, payload, _, _ = gallery
    monkeypatch.setattr(gr, "_local_image_models_enabled", lambda: False)
    response = client.post("/api/image/enhance-face", json=payload)
    assert response.status_code == 200
    assert response.json()["method"] == "pil"
    assert response.json().get("warning")


def test_rembg_uses_verified_custom_session_and_refuses_tampering(gallery, monkeypatch):
    client, payload, pin, cache = gallery
    calls = []
    rembg = types.ModuleType("rembg")
    custom = types.ModuleType("rembg.sessions.u2net_custom")
    ort = types.ModuleType("onnxruntime")
    ort.SessionOptions = object

    class Session:
        def __init__(self, name, options, *, model_path):
            calls.append((name, Path(model_path)))
    custom.U2netCustomSession = Session
    def remove(image, *, session):
        assert isinstance(session, Session)
        return image.convert("RGBA")
    rembg.remove = remove
    monkeypatch.setitem(sys.modules, "rembg", rembg)
    monkeypatch.setitem(sys.modules, "rembg.sessions", types.ModuleType("rembg.sessions"))
    monkeypatch.setitem(sys.modules, "rembg.sessions.u2net_custom", custom)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    pin("rembg-u2net")
    assert client.post("/api/image/remove-bg", json=payload).json().get("image")
    assert calls == [("u2net_custom", cache / "rembg" / "u2net.onnx")]
    (cache / "rembg" / "u2net.onnx").write_bytes(b"tampered")
    result = client.post("/api/image/remove-bg", json=payload).json()
    assert result.get("error_code") == "model_trust_rejected"
    assert len(calls) == 1


def test_face_restorer_binds_all_verified_files_without_downloading_constructors(gallery, monkeypatch):
    from src import gallery_model_loading as loader
    client, payload, pin, cache = gallery
    ids = ("gfpgan-v1.4", "facexlib-retinaface-resnet50", "facexlib-parsenet")
    calls = []
    torch = types.ModuleType("torch")
    torch.device = lambda d: d
    torch.cuda = types.SimpleNamespace(is_available=lambda: False)
    def load(path, **kw):
        assert kw["weights_only"] is True
        calls.append(Path(path))
        return {"params": {"weight": 1}} if Path(path).name == "GFPGANv1.4.pth" else {"module.weight": 1}
    torch.load = load

    class Net:
        def __init__(self, **kw):
            self.kw = kw
        def load_state_dict(self, state, *, strict):
            assert strict
            self.state = state
        def eval(self):
            return self
        def to(self, device):
            return self

    class GFPGANer:
        def __init__(self, *a, **kw):
            pytest.fail("auto-downloading constructor called")
        def enhance(self, image, **kw):
            return [], [], image
    class FaceHelper:
        def __init__(self, *a, **kw):
            pytest.fail("auto-downloading helper constructor called")
        def clean_all(self):
            self.cropped_faces = []
    def module(name, **attrs):
        mod = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(mod, k, v)
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setitem(sys.modules, "torch", torch)
    module("gfpgan", GFPGANer=GFPGANer)
    module("gfpgan.archs")
    module("gfpgan.archs.gfpganv1_clean_arch", GFPGANv1Clean=Net)
    module("facexlib")
    module("facexlib.utils")
    module("facexlib.utils.face_restoration_helper", FaceRestoreHelper=FaceHelper)
    module("facexlib.detection")
    module("facexlib.detection.retinaface", RetinaFace=Net)
    module("facexlib.parsing")
    module("facexlib.parsing.parsenet", ParseNet=Net)
    module("cv2", COLOR_RGB2BGR=1, COLOR_BGR2RGB=2, cvtColor=lambda a, _: a)
    monkeypatch.setattr(loader, "version", lambda name: {"gfpgan": "1.3.8", "facexlib": "0.3.0"}[name])
    pin(ids[0])
    result = client.post("/api/image/enhance-face", json=payload).json()
    assert result["method"] == "pil"
    assert not calls
    pin(*ids)
    restorer = loader.load_verified_face_restorer()
    assert restorer.face_helper.face_det.state == {"weight": 1}
    assert restorer.face_helper.face_template.shape == (5, 2)
    assert restorer.gfpgan.state == {"weight": 1}
    assert calls == [cache / "gfpgan" / name for name in (
        "detection_Resnet50_Final.pth", "parsing_parsenet.pth", "GFPGANv1.4.pth")]
    assert client.post("/api/image/enhance-face", json=payload).json().get("image")
    assert len(calls) == 6
    (cache / "gfpgan" / "parsing_parsenet.pth").write_bytes(b"tampered")
    response = client.post("/api/image/enhance-face", json=payload)
    assert response.status_code == 403
    assert response.json()["detail"] == "Face enhancement checkpoint failed SHA-256 verification."
    assert len(calls) == 6
    pin(*ids)
    monkeypatch.setattr(loader, "version", lambda name: "unqualified")
    assert client.post("/api/image/enhance-face", json=payload).json()["method"] == "pil"
    assert len(calls) == 6


def test_availability_errors_never_classify_digest_rejection_as_missing(gallery):
    _, _, pin, cache = gallery
    with pytest.raises(mt.CheckpointUnavailableError, match="no operator-pinned"):
        mt.resolve_verified_checkpoint("rembg-u2net")
    pin("rembg-u2net")
    path = cache / "rembg" / "u2net.onnx"
    path.unlink()
    with pytest.raises(mt.CheckpointUnavailableError, match="offline mode"):
        mt.resolve_verified_checkpoint("rembg-u2net")
    path.write_bytes(b"tampered")
    with pytest.raises(mt.ModelTrustError) as rejected:
        mt.resolve_verified_checkpoint("rembg-u2net")
    assert not isinstance(rejected.value, mt.CheckpointUnavailableError)


def test_face_fallback_warning_does_not_echo_the_exception(gallery, monkeypatch):
    client, payload, _, _ = gallery
    from src import gallery_model_loading
    from src.model_trust import CheckpointUnavailableError

    def unavailable():
        raise CheckpointUnavailableError("GFPGANv1.4.pth is not cached at /srv/private/cache/gfpgan")

    monkeypatch.setattr(gr, "_local_image_models_enabled", lambda: True)
    monkeypatch.setattr(gallery_model_loading, "load_verified_face_restorer", unavailable)
    monkeypatch.setitem(sys.modules, "cv2", types.ModuleType("cv2"))
    result = client.post("/api/image/enhance-face", json=payload).json()
    assert result["method"] == "pil"
    assert "/srv/private" not in result["warning"]
