from services.tts.tts_service import TTSService


def test_tts_disabled_toggle_blocks_synthesis(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    calls = {"endpoint": 0, "kokoro": 0}

    monkeypatch.setattr(service, "_load_settings", lambda: {
        "tts_enabled": False,
        "tts_provider": "endpoint:voice-endpoint",
        "tts_model": "tts-1",
        "tts_voice": "alloy",
        "tts_speed": "1",
    })

    def fake_endpoint(*args, **kwargs):
        calls["endpoint"] += 1
        return b"audio"

    def fake_kokoro():
        calls["kokoro"] += 1
        return None

    monkeypatch.setattr(service, "_synthesize_api", fake_endpoint)
    monkeypatch.setattr(service, "_get_kokoro", fake_kokoro)

    assert service.available is False
    assert service.synthesize("hello") is None
    assert calls == {"endpoint": 0, "kokoro": 0}


def test_speech_settings_wires_voice_input_controls():
    from pathlib import Path
    speech_js = (Path(__file__).resolve().parents[1] / "static/js/settings/speech.js").read_text(encoding="utf-8")
    assert "set-sttEnabledToggle" in speech_js
    assert "stt_enabled" in speech_js
    assert "voiceRecorder" in speech_js
