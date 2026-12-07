"""Regression coverage for optional faster-whisper STT requirements and degraded behavior."""

import builtins
import json
import logging
from pathlib import Path

import pytest

from services.stt.stt_service import STTService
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


def test_faster_whisper_lives_in_optional_requirements_with_av_pin():
    core = _requirement_lines("requirements.txt")
    optional = _requirement_lines("requirements-optional.txt")

    assert all(not line.lower().startswith("faster-whisper") for line in core)
    assert any(line.lower().startswith("faster-whisper") for line in optional)
    assert "av==18.1.0" not in optional
    assert "av==18.1.1" in optional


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


def test_stt_service_degrades_cleanly_when_faster_whisper_missing(monkeypatch, caplog):
    _block_faster_whisper_import(monkeypatch)
    service = STTService()
    monkeypatch.setattr(
        service,
        "_load_settings",
        lambda: {
            "stt_enabled": True,
            "stt_provider": "local",
            "stt_model": "base",
            "stt_language": "",
        },
    )

    with caplog.at_level(logging.WARNING, logger="services.stt.stt_service"):
        assert service.available is False
        assert service._transcribe_local(b"dummy-audio") is None

    assert any("faster-whisper" in record.message for record in caplog.records)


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
