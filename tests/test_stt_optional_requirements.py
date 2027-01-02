"""Regression coverage for the optional faster-whisper requirement and its absence."""

import builtins
import json
from pathlib import Path
import sys
import types

import pytest

from src.agent_tools import media_tools

ROOT = Path(__file__).resolve().parents[1]


def _requirement_lines(filename: str) -> list[str]:
    lines = []
    for raw in (ROOT / filename).read_text(encoding="utf-8").splitlines():
        entry = raw.split("#", 1)[0].strip()
        if entry:
            lines.append(entry)
    return lines


def _block_faster_whisper_import(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "faster_whisper" or name.startswith("faster_whisper."):
            raise ImportError("No module named 'faster_whisper'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)


def test_file_readers_and_speech_to_text_are_in_every_install():
    core = _requirement_lines("requirements.txt")
    optional = _requirement_lines("requirements-optional.txt")

    for package in ("faster-whisper", "rapidocr", "onnxruntime", "markitdown", "psd-tools", "python-docx", "matplotlib"):
        assert any(line.lower().startswith(package) for line in core), package
        assert all(not line.lower().startswith(package) for line in optional), package
    assert "av==18.1.1" in core


def test_core_requirements_enforce_soupsieve_floor_and_launchers_enforce_python_3_11_5():
    core = _requirement_lines("requirements.txt")
    assert "soupsieve>=4.0.0" in core

    start_macos = (ROOT / "start-macos.sh").read_text(encoding="utf-8")
    assert "(3, 11, 5)" in start_macos
    assert "sys.version_info[:2] >= (3, 11)" not in start_macos

    launch_win = (ROOT / "launch-windows.ps1").read_text(encoding="utf-8")
    assert "3.11.5" in launch_win
    assert "Test-SupportedPythonVersion" in launch_win

    build_win = (ROOT / "build-windows-portable.ps1").read_text(encoding="utf-8")
    assert "3.11.5" in build_win

    build_macos = (ROOT / "build-macos-app.sh").read_text(encoding="utf-8")
    assert "(3, 11, 5)" in build_macos


@pytest.mark.asyncio
async def test_transcribe_media_tool_reports_missing_faster_whisper(monkeypatch, tmp_path):
    _block_faster_whisper_import(monkeypatch)
    media_file = tmp_path / "clip.wav"
    media_file.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    output_file = tmp_path / "clip.txt"

    monkeypatch.setattr(media_tools, "_WHISPER_MODELS", {})
    monkeypatch.setattr(media_tools, "_resolve_media_path", lambda raw, tool_name: media_file)
    monkeypatch.setattr(
        media_tools,
        "_resolve_workspace_path",
        lambda raw, must_exist, field_name, tool_name: output_file,
    )

    tool = media_tools.TranscribeMediaTool()
    result = await tool.execute(
        json.dumps({"path": str(media_file), "output_path": str(output_file)}),
        {},
    )

    assert result["exit_code"] == 1
    assert "faster-whisper" in result["error"]


def _install_whisper_doubles(monkeypatch, *, cuda_devices: int, fail_cuda: bool = False):
    created = []

    class FakeWhisperModel:
        def __init__(self, model_name, device, compute_type):
            if device == "cuda" and fail_cuda:
                raise RuntimeError("CUDA driver mismatch")
            created.append((model_name, device, compute_type))
            self.model_name = model_name
            self.device = device
            self.compute_type = compute_type

    ctranslate2 = types.ModuleType("ctranslate2")
    ctranslate2.get_cuda_device_count = lambda: cuda_devices
    faster_whisper = types.ModuleType("faster_whisper")
    faster_whisper.WhisperModel = FakeWhisperModel
    monkeypatch.setitem(sys.modules, "ctranslate2", ctranslate2)
    monkeypatch.setitem(sys.modules, "faster_whisper", faster_whisper)
    monkeypatch.setattr(media_tools, "_WHISPER_MODELS", {})
    return created


def test_whisper_uses_cuda_float16_when_cuda_is_available(monkeypatch):
    created = _install_whisper_doubles(monkeypatch, cuda_devices=1)

    media_tools._load_whisper_model("tiny")

    assert created == [("tiny", "cuda", "float16")]


def test_whisper_uses_cpu_int8_when_cuda_is_unavailable(monkeypatch):
    created = _install_whisper_doubles(monkeypatch, cuda_devices=0)

    media_tools._load_whisper_model("tiny")

    assert created == [("tiny", "cpu", "int8")]


def test_whisper_falls_back_to_cpu_when_cuda_load_fails(monkeypatch):
    created = _install_whisper_doubles(monkeypatch, cuda_devices=1, fail_cuda=True)

    model = media_tools._load_whisper_model("tiny")

    assert (model.model_name, model.device, model.compute_type) == ("tiny", "cpu", "int8")
    assert created == [("tiny", "cpu", "int8")]


def test_whisper_cache_key_includes_device_and_compute(monkeypatch):
    created = _install_whisper_doubles(monkeypatch, cuda_devices=1)
    first = media_tools._load_whisper_model("tiny")
    assert media_tools._load_whisper_model("tiny") is first
    assert created == [("tiny", "cuda", "float16")]

    sys.modules["ctranslate2"].get_cuda_device_count = lambda: 0
    second = media_tools._load_whisper_model("tiny")

    assert second is not first
    assert (second.device, second.compute_type) == ("cpu", "int8")
    assert created == [("tiny", "cuda", "float16"), ("tiny", "cpu", "int8")]


@pytest.mark.asyncio
async def test_transcribe_media_falls_back_to_cpu_without_error(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from src.tool_execution import _active_workspace

    _install_whisper_doubles(monkeypatch, cuda_devices=1, fail_cuda=True)

    class FakeModel:
        def __init__(self, model_name, device, compute_type):
            if device == "cuda":
                raise RuntimeError("CUDA out of memory")
            self.device = device

        def transcribe(self, path, **kwargs):
            return iter([SimpleNamespace(start=0.0, end=1.0, text=" hello ")]), \
                SimpleNamespace(language="en", language_probability=0.99)

    sys.modules["faster_whisper"].WhisperModel = FakeModel
    source = tmp_path / "clip.wav"
    source.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    token = _active_workspace.set(str(tmp_path))
    try:
        result = await media_tools.TranscribeMediaTool().execute(
            json.dumps({
                "path": "/workspace/clip.wav",
                "model": "tiny",
                "output_path": "/workspace/clip.txt",
            }),
            {},
        )
    finally:
        _active_workspace.reset(token)

    assert result["exit_code"] == 0, result
    assert result["transcript"] == "[00:00:00.000 --> 00:00:01.000] hello"
