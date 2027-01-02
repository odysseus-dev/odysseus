"""Regression coverage for the optional faster-whisper requirement and its absence."""

import builtins
import json
from pathlib import Path

import pytest
from packaging.requirements import Requirement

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


@pytest.mark.parametrize("system, machine, version", [
    ("darwin", "x86_64", "1.23.2"), ("darwin", "arm64", "1.32.0"), ("linux", "x86_64", "1.32.0"), ("win32", "AMD64", "1.32.0"),
])
def test_every_platform_gets_one_onnxruntime_it_has_wheels_for(system, machine, version):
    reqs = [Requirement(line) for line in _requirement_lines("requirements.txt")]
    wanted = [
        r for r in reqs
        if r.name.lower() == "onnxruntime"
        and (r.marker is None or r.marker.evaluate({"sys_platform": system, "platform_machine": machine}))
    ]
    assert len(wanted) == 1 and wanted[0].specifier.contains(version)


def test_start_macos_caps_intel_mac_python_below_3_14():
    start_macos = (ROOT / "start-macos.sh").read_text(encoding="utf-8")
    assert "(3, 11, 5) <= sys.version_info < (3, 14)" in start_macos
    assert 'cands="python3.13 python3.12 python3.11 python3"' in start_macos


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
