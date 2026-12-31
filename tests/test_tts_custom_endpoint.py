"""Custom OpenAI-compatible TTS endpoint support and outbound SSRF protection.

The custom provider lets an admin point TTS at any server implementing
``POST /audio/speech`` without first creating a ModelEndpoint. These tests pin
URL resolution, auth forwarding, payload shape, actionable redacted errors,
local Kokoro preservation, and dev's DNS-pinned SSRF protections.
"""
import socket

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.tts_routes import setup_tts_routes
from services.tts import tts_service as tts_module
from services.tts.tts_service import TTSError, TTSService, _speech_url


def _settings(**overrides):
    base = {
        "tts_enabled": True,
        "tts_provider": "custom",
        "tts_model": "tts-1",
        "tts_voice": "alloy",
        "tts_speed": "1",
        "tts_endpoint_url": "https://api.example.com/v1",
        "tts_api_key": "",
    }
    base.update(overrides)
    return base


def test_speech_url_accepts_base_or_full_endpoint():
    assert _speech_url("https://api.example.com/v1") == "https://api.example.com/v1/audio/speech"
    assert _speech_url("https://api.example.com/v1/") == "https://api.example.com/v1/audio/speech"
    assert _speech_url("https://api.example.com/v1/audio/speech") == "https://api.example.com/v1/audio/speech"
    assert _speech_url("https://api.example.com/v1/audio/speech/") == "https://api.example.com/v1/audio/speech"


def test_custom_provider_posts_openai_speech(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: _settings(
        tts_api_key="sk-secret", tts_model="gpt-4o-mini-tts",
        tts_voice="nova", tts_speed="1.25",
    ))
    calls = {}

    def fake_post(url, *, json, headers, timeout):
        calls.update(url=url, json=json, headers=headers, timeout=timeout)
        return httpx.Response(200, content=b"ID3fake-mp3", request=httpx.Request("POST", url))

    monkeypatch.setattr(tts_module, "_safe_post", fake_post)

    audio = service.synthesize("hello", use_cache=False)

    assert audio == b"ID3fake-mp3"
    assert calls["url"] == "https://api.example.com/v1/audio/speech"
    assert calls["headers"]["Authorization"] == "Bearer sk-secret"
    assert calls["json"] == {
        "model": "gpt-4o-mini-tts",
        "input": "hello",
        "voice": "nova",
        "response_format": "mp3",
        "speed": 1.25,
    }
    assert calls["timeout"] == 60


def test_custom_provider_without_key_omits_authorization(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: _settings())

    def fake_post(url, *, json, headers, timeout):
        assert "Authorization" not in headers
        return httpx.Response(200, content=b"ID3ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(tts_module, "_safe_post", fake_post)
    assert service.synthesize("hello", use_cache=False) == b"ID3ok"


def test_custom_provider_missing_url_is_actionable(tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    service._load_settings = lambda: _settings(tts_endpoint_url="")

    with pytest.raises(TTSError, match="No TTS endpoint URL"):
        service.synthesize("hello", use_cache=False)


def test_custom_provider_http_error_is_actionable_and_redacts_key(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: _settings(tts_api_key="sk-secret"))

    def fake_post(url, *, json, headers, timeout):
        return httpx.Response(
            404,
            text='{"error":"no /audio/speech for sk-secret"}',
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(tts_module, "_safe_post", fake_post)

    with pytest.raises(TTSError) as excinfo:
        service.synthesize("hello", use_cache=False)
    message = str(excinfo.value)
    assert "HTTP 404" in message
    assert "/audio/speech" in message
    assert "sk-secret" not in message


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "gopher://127.0.0.1:70/",
        "http://169.254.169.254/latest/meta-data",
        "http://100.100.100.200/latest/meta-data",
        "http://[fd00:ec2::254]/latest/meta-data",
        "http://[fe80::1]/v1",
        "http://0.0.0.0/v1",
    ],
)
def test_custom_provider_blocks_disallowed_schemes_and_metadata_ips(tmp_path, bad_url):
    service = TTSService(cache_dir=str(tmp_path))
    service._load_settings = lambda: _settings(tts_endpoint_url=bad_url)

    with pytest.raises(TTSError):
        service.synthesize("hello", use_cache=False)


def test_custom_provider_blocks_dns_resolving_to_metadata_at_connect(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    service._load_settings = lambda: _settings(tts_endpoint_url="https://rebind.example.test/v1")

    def fake_getaddrinfo(host, port, family=0, socktype=0, proto=0, flags=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    with pytest.raises(TTSError, match="URL rejected"):
        service.synthesize("hello", use_cache=False)


@pytest.mark.parametrize("env_var", ["TTS_BLOCK_PRIVATE_IPS", "MODELENDPOINT_BLOCK_PRIVATE_IPS"])
@pytest.mark.parametrize("private_url", ["http://127.0.0.1:8880/v1", "http://192.168.1.50:8880/v1"])
def test_custom_provider_respects_block_private_ips_lockdown(monkeypatch, tmp_path, env_var, private_url):
    monkeypatch.setenv(env_var, "true")
    service = TTSService(cache_dir=str(tmp_path))
    service._load_settings = lambda: _settings(tts_endpoint_url=private_url)

    with pytest.raises(TTSError, match="URL rejected"):
        service.synthesize("hello", use_cache=False)


def test_custom_provider_does_not_follow_redirects(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: _settings())

    seen_follow_redirects = []

    def fake_safe_httpx_request(method, url, **kwargs):
        seen_follow_redirects.append(kwargs.get("follow_redirects"))
        return httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(tts_module, "safe_httpx_request", fake_safe_httpx_request)

    with pytest.raises(TTSError, match="HTTP 302"):
        service.synthesize("hello", use_cache=False)
    assert seen_follow_redirects == [False]


def test_tts_route_maps_tts_error_to_502(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    service._load_settings = lambda: _settings(tts_endpoint_url="http://169.254.169.254/v1")

    app = FastAPI()
    app.include_router(setup_tts_routes(service))
    response = TestClient(app).post("/api/tts/synthesize", json={"text": "hello"})

    assert response.status_code == 502
    assert "message" in response.json()["detail"]


def test_local_kokoro_provider_is_preserved(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr("src.settings.load_settings", lambda: {
        "tts_enabled": True,
        "tts_provider": "local",
        "tts_model": "tts-1",
        "tts_voice": "af_heart",
        "tts_speed": "1",
    })
    assert service._load_settings()["tts_provider"] == "local"

    class FakeKokoro:
        available = True

        def synthesize_raw(self, text, voice):
            return b"RIFFfake-wav"

    monkeypatch.setattr(service, "_get_kokoro", lambda: FakeKokoro())
    assert service.available is True
    assert service.synthesize("hello", use_cache=False) == b"RIFFfake-wav"
    assert service.get_stats()["model"] == "Kokoro-82M (GPU)"
