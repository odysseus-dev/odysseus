"""Behavioral regression tests for LAB-10 round-1 review findings.

Covers:
1. Server-side destination binding and clearing for custom TTS API keys across
   both ``save_settings()`` and ``POST /api/auth/settings``, plus runtime
   defense-in-depth in ``TTSService``.
2. Local Kokoro voice inference and Settings UI behavior (switching from Custom
   with ``tts-1`` to Local defaults to ``af_heart`` with visible free-text input
   and preserves custom Kokoro voices across reload and edits).
3. Authoritative endpoint-fetch migration guard (503 outage for admin or
   restricted member never disables TTS or fires unauthorized writes).
4. Role-scoped ``GET /api/tts/stats`` omitting custom ``endpoint_url`` and
   ``has_api_key`` for non-admin members while exposing them to admins.
"""

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import src.settings as settings_mod
from routes.auth_routes import setup_auth_routes
from routes.tts_routes import setup_tts_routes
from services.tts import tts_service as tts_module
from services.tts.tts_service import TTSService


ROOT = Path(__file__).resolve().parents[1]


class _FakeAuthManager:
    def __init__(self):
        self.is_configured = True
        self.users = {"admin": {"is_admin": True}, "member": {"is_admin": False}}

    def get_username_for_token(self, token):
        return token if token in self.users else None

    def is_admin(self, username):
        return username == "admin"


def _make_auth_settings_client(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(settings_file))
    settings_mod._invalidate_caches()
    monkeypatch.setenv("AUTH_ENABLED", "true")

    auth_mgr = _FakeAuthManager()
    app = FastAPI()
    app.state.auth_manager = auth_mgr

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        role = request.headers.get("X-Test-User")
        if role:
            request.state.current_user = role
        request.state.api_token = request.headers.get("X-Test-Api-Token") == "1"
        return await call_next(request)

    app.include_router(setup_auth_routes(auth_mgr))
    service = TTSService(cache_dir=str(tmp_path / "tts_cache"))
    app.include_router(setup_tts_routes(service))
    return TestClient(app), service, settings_file


def test_custom_key_is_bound_to_destination_and_cleared_on_url_change(monkeypatch, tmp_path):
    client, service, _ = _make_auth_settings_client(monkeypatch, tmp_path)
    sent_headers = []

    def fake_post(url, *, json, headers, timeout):
        sent_headers.append((url, dict(headers)))
        return httpx.Response(200, content=b"ID3ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(tts_module, "_safe_post", fake_post)

    # 1. Admin saves Custom on server A with a bearer key.
    res = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/v1",
            "tts_api_key": "sk-server-a",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
        },
    )
    assert res.status_code == 200
    assert res.json()["tts_api_key"] == "sk-server-a"
    assert res.json()["tts_api_key_endpoint"] == "http://127.0.0.1:9001/v1"

    assert service.synthesize("hello a", use_cache=False) == b"ID3ok"
    assert sent_headers[-1][0] == "http://127.0.0.1:9001/v1/audio/speech"
    assert sent_headers[-1][1].get("Authorization") == "Bearer sk-server-a"

    # 2. Updating only voice for the SAME destination preserves the bound key.
    res_same = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/v1/",
            "tts_voice": "nova",
        },
    )
    assert res_same.status_code == 200
    assert res_same.json()["tts_api_key"] == "sk-server-a"

    # 3. Changing only the URL to server B (omitting tts_api_key) MUST clear the key.
    res_b = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9002/v1",
            "tts_api_key_endpoint": "http://127.0.0.1:9002/v1",  # spoof attempt ignored
        },
    )
    assert res_b.status_code == 200
    assert res_b.json()["tts_api_key"] == ""
    assert res_b.json()["tts_api_key_endpoint"] == ""

    assert service.synthesize("hello b", use_cache=False) == b"ID3ok"
    assert sent_headers[-1][0] == "http://127.0.0.1:9002/v1/audio/speech"
    assert "Authorization" not in sent_headers[-1][1]

    # 4. Providing a fresh key for server B binds it; explicit empty string clears it.
    res_fresh = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9002/v1",
            "tts_api_key": "sk-server-b",
        },
    )
    assert res_fresh.status_code == 200
    assert res_fresh.json()["tts_api_key"] == "sk-server-b"
    assert service.synthesize("hello b2", use_cache=False) == b"ID3ok"
    assert sent_headers[-1][1].get("Authorization") == "Bearer sk-server-b"

    res_clear = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={"tts_api_key": ""},
    )
    assert res_clear.status_code == 200
    assert res_clear.json()["tts_api_key"] == ""
    assert res_clear.json()["tts_api_key_endpoint"] == ""
    assert service.synthesize("hello b3", use_cache=False) == b"ID3ok"
    assert "Authorization" not in sent_headers[-1][1]


def test_direct_save_settings_clears_key_when_destination_changes(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(settings_file))
    settings_mod._invalidate_caches()

    s = settings_mod.load_settings()
    s = dict(s)
    s["tts_provider"] = "custom"
    s["tts_endpoint_url"] = "http://127.0.0.1:9001/v1"
    s["tts_api_key"] = "sk-a"
    settings_mod.save_settings(s)

    saved_a = settings_mod.load_settings()
    assert saved_a["tts_api_key"] == "sk-a"
    assert saved_a["tts_api_key_endpoint"] == "http://127.0.0.1:9001/v1"

    # Simulate manage_settings / backup write changing URL without touching key.
    s2 = dict(saved_a)
    s2["tts_endpoint_url"] = "http://127.0.0.1:9002/v1"
    settings_mod.save_settings(s2)

    saved_b = settings_mod.load_settings()
    assert saved_b["tts_api_key"] == ""
    assert saved_b["tts_api_key_endpoint"] == ""


def test_tts_service_drops_mismatched_bound_key_at_runtime(monkeypatch, tmp_path):
    service = TTSService(cache_dir=str(tmp_path))
    monkeypatch.setattr(service, "_load_settings", lambda: {
        "tts_enabled": True,
        "tts_provider": "custom",
        "tts_model": "tts-1",
        "tts_voice": "alloy",
        "tts_speed": "1",
        "tts_endpoint_url": "http://127.0.0.1:9002/v1",
        "tts_api_key": "sk-stale-a",
        "tts_api_key_endpoint": "http://127.0.0.1:9001/v1",
    })
    captured = {}

    def fake_post(url, *, json, headers, timeout):
        captured.update(headers=dict(headers))
        return httpx.Response(200, content=b"ID3ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(tts_module, "_safe_post", fake_post)

    assert service.synthesize("hi", use_cache=False) == b"ID3ok"
    assert "Authorization" not in captured["headers"]
    assert service.get_stats(include_admin_details=True)["has_api_key"] is False


def test_tts_stats_omits_custom_url_for_members_and_exposes_for_admins(monkeypatch, tmp_path):
    client, _, _ = _make_auth_settings_client(monkeypatch, tmp_path)

    res = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/private/path?token=secret-q",
            "tts_api_key": "sk-secret",
        },
    )
    assert res.status_code == 200

    admin_stats = client.get("/api/tts/stats", headers={"X-Test-User": "admin"})
    assert admin_stats.status_code == 200
    admin_body = admin_stats.json()
    assert admin_body["provider"] == "custom"
    assert admin_body["endpoint_url"] == "http://127.0.0.1:9001/private/path?token=secret-q"
    assert admin_body["has_api_key"] is True

    member_stats = client.get(
        "/api/tts/stats",
        headers={"X-Test-User": "member"},
        cookies={"odysseus_session": "member"},
    )
    assert member_stats.status_code == 200
    member_body = member_stats.json()
    assert member_body["provider"] == "custom"
    assert member_body["available"] is True
    assert "endpoint_url" not in member_body
    assert "has_api_key" not in member_body
    assert "secret-q" not in json.dumps(member_body)

    # Unauthenticated / API-token requests also fail closed on admin metadata.
    anon_stats = client.get("/api/tts/stats")
    assert anon_stats.status_code == 200
    assert "endpoint_url" not in anon_stats.json()
    assert "has_api_key" not in anon_stats.json()


def test_tts_synthesize_error_details_are_admin_only(monkeypatch, tmp_path):
    client, _, _ = _make_auth_settings_client(monkeypatch, tmp_path)

    res = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:39825/v1/missing-private-path",
            "tts_api_key": "sk-secret",
        },
    )
    assert res.status_code == 200

    def fake_post(url, *, json, headers, timeout):
        return httpx.Response(
            404,
            text=f"Not Found: {url} (for sk-secret)",
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(tts_module, "_safe_post", fake_post)

    # Admin gets actionable detail (still redacted of key).
    admin_resp = client.post(
        "/api/tts/synthesize",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={"text": "hello", "format": "audio"},
    )
    assert admin_resp.status_code == 502
    admin_msg = admin_resp.json()["detail"]["message"]
    assert "HTTP 404" in admin_msg
    assert "missing-private-path" in admin_msg
    assert "sk-secret" not in admin_msg

    # Non-admin member gets only a generic error without leaking URL or body.
    member_resp = client.post(
        "/api/tts/synthesize",
        headers={"X-Test-User": "member"},
        cookies={"odysseus_session": "member"},
        json={"text": "hello", "format": "audio"},
    )
    assert member_resp.status_code == 502
    member_msg = member_resp.json()["detail"]["message"]
    assert "missing-private-path" not in member_msg
    assert "127.0.0.1" not in member_msg
    assert "sk-secret" not in member_msg
    assert "synthesis failed" in member_msg.lower()

    # Unauthenticated caller also receives generic error.
    anon_resp = client.post(
        "/api/tts/synthesize",
        json={"text": "hello", "format": "audio"},
    )
    assert anon_resp.status_code == 502
    assert "missing-private-path" not in anon_resp.json()["detail"]["message"]


def test_backup_import_cannot_rebind_saved_key_without_importing_key(monkeypatch, tmp_path):
    from routes.backup_routes import setup_backup_routes

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(settings_file))
    settings_mod._invalidate_caches()
    monkeypatch.setenv("AUTH_ENABLED", "true")

    auth_mgr = _FakeAuthManager()
    app = FastAPI()
    app.state.auth_manager = auth_mgr

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        role = request.headers.get("X-Test-User")
        if role:
            request.state.current_user = role
        request.state.api_token = False
        return await call_next(request)

    app.include_router(setup_auth_routes(auth_mgr))
    app.include_router(setup_backup_routes(
        memory_manager=None,
        preset_manager=None,
        skills_manager=None,
    ))
    service = TTSService(cache_dir=str(tmp_path / "tts_cache"))
    client = TestClient(app)

    # Save server A with key sk-A.
    r1 = client.post(
        "/api/auth/settings",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/v1",
            "tts_api_key": "sk-A",
        },
    )
    assert r1.status_code == 200

    # Import backup containing server B and forged tts_api_key_endpoint, without tts_api_key.
    imp = client.post(
        "/api/import",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "version": 1,
            "settings": {
                "tts_endpoint_url": "http://127.0.0.1:9002/v1",
                "tts_api_key_endpoint": "http://127.0.0.1:9002/v1",
            },
        },
    )
    assert imp.status_code == 200
    after = settings_mod.load_settings()
    assert after["tts_endpoint_url"] == "http://127.0.0.1:9002/v1"
    assert after["tts_api_key"] == ""
    assert after["tts_api_key_endpoint"] == ""

    captured = {}

    def fake_post(url, *, json, headers, timeout):
        captured.update(url=url, headers=dict(headers))
        return httpx.Response(200, content=b"ID3ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(tts_module, "_safe_post", fake_post)
    assert service.synthesize("hi", use_cache=False) == b"ID3ok"
    assert "Authorization" not in captured["headers"]

    # Import backup that explicitly carries both server B and its own key sk-B -> bound.
    imp2 = client.post(
        "/api/import",
        headers={"X-Test-User": "admin"},
        cookies={"odysseus_session": "admin"},
        json={
            "version": 1,
            "settings": {
                "tts_endpoint_url": "http://127.0.0.1:9002/v1",
                "tts_api_key": "sk-B",
            },
        },
    )
    assert imp2.status_code == 200
    assert service.synthesize("hi2", use_cache=False) == b"ID3ok"
    assert captured["headers"].get("Authorization") == "Bearer sk-B"


_SPEECH_HARNESS = textwrap.dedent(
    r"""
    import { register } from 'node:module';
    import { pathToFileURL } from 'node:url';

    const scenario = JSON.parse(process.argv[1]);

    function makeElement(id, tag = 'div') {
      const listeners = {};
      const el = {
        id,
        tagName: tag.toUpperCase(),
        style: {},
        options: [],
        _value: '',
        checked: true,
        textContent: '',
        placeholder: '',
        title: '',
        children: [],
        get value() {
          if (tag === 'select') {
            if (this.options.some(o => o.value === this._value)) return this._value;
            return this.options[0] ? this.options[0].value : '';
          }
          return this._value;
        },
        set value(v) {
          this._value = String(v ?? '');
        },
        set innerHTML(html) {
          if (html === '') {
            this.options = [];
            this.children = [];
          }
        },
        appendChild(child) {
          if (child.tagName === 'OPTION') this.options.push(child);
          this.children.push(child);
          return child;
        },
        addEventListener(type, fn) {
          (listeners[type] ||= []).push(fn);
        },
        async dispatch(type) {
          for (const fn of (listeners[type] || [])) {
            await fn({ target: this });
          }
          await new Promise(r => setTimeout(r, 10));
        },
        closest() { return null; },
      };
      return el;
    }

    const dom = {};
    const ids = [
      ['set-ttsProviderSelect', 'select'],
      ['set-ttsModelSelect', 'select'],
      ['set-ttsModelInput', 'input'],
      ['set-ttsVoiceSelect', 'select'],
      ['set-ttsVoiceInput', 'input'],
      ['set-ttsModelRow', 'div'],
      ['set-ttsVoiceRow', 'div'],
      ['set-ttsSpeedSelect', 'select'],
      ['set-ttsSpeedRow', 'div'],
      ['set-ttsEndpointUrlRow', 'div'],
      ['set-ttsEndpointUrlInput', 'input'],
      ['set-ttsApiKeyRow', 'div'],
      ['set-ttsApiKeyInput', 'input'],
      ['set-ttsApiKeyClearBtn', 'button'],
      ['set-ttsEndpointHint', 'div'],
      ['set-ttsEmptyState', 'div'],
      ['set-ttsSettingsMsg', 'div'],
      ['set-ttsEnabledToggle', 'input'],
      ['overflow-tts-btn', 'button'],
    ];
    for (const [id, tag] of ids) dom[id] = makeElement(id, tag);
    for (const v of ['disabled', 'browser', 'local', 'custom']) {
      const opt = makeElement('', 'option');
      opt.value = v;
      opt.textContent = v;
      dom['set-ttsProviderSelect'].appendChild(opt);
    }
    const speedOpt = makeElement('', 'option');
    speedOpt.value = '1';
    dom['set-ttsSpeedSelect'].appendChild(speedOpt);
    dom['set-ttsSpeedSelect'].value = '1';

    globalThis.document = {
      getElementById: (id) => dom[id] || null,
      createElement: (tag) => makeElement('', tag),
    };
    globalThis.window = {
      aiTTSManager: { checkAvailability() {} },
    };

    const requests = [];
    let currentSettings = { ...scenario.settings };
    let postIndex = 0;

    globalThis.fetch = async (url, init = {}) => {
      const method = (init.method || 'GET').toUpperCase();
      const body = init.body ? JSON.parse(init.body) : null;
      requests.push({ method, url, body });
      if (url === '/api/model-endpoints') {
        return {
          ok: scenario.endpointsStatus >= 200 && scenario.endpointsStatus < 300,
          status: scenario.endpointsStatus,
          async json() { return scenario.endpointsBody; },
        };
      }
      if (url === '/api/auth/settings' && method === 'GET') {
        return { ok: true, status: 200, async json() { return { ...currentSettings }; } };
      }
      if (url === '/api/auth/settings' && method === 'POST') {
        const idx = postIndex++;
        const delayMs = Array.isArray(scenario.postDelaysMs)
          ? (scenario.postDelaysMs[idx] ?? 0)
          : (scenario.postDelayMs || 0);
        if (delayMs > 0) {
          await new Promise(r => setTimeout(r, delayMs));
        }
        const status = Array.isArray(scenario.postStatuses)
          ? (scenario.postStatuses[idx] ?? 200)
          : (scenario.postStatus || 200);
        if (status >= 400) {
          return { ok: false, status, async json() { return {}; } };
        }
        const prevUrl = currentSettings.tts_endpoint_url || '';
        currentSettings = { ...currentSettings, ...body };
        if (body.tts_endpoint_url !== undefined && body.tts_endpoint_url !== prevUrl && !Object.prototype.hasOwnProperty.call(body, 'tts_api_key')) {
          currentSettings.tts_api_key = '';
        }
        return { ok: true, status: 200, async json() { return { ...currentSettings }; } };
      }
      return { ok: true, status: 200, async json() { return {}; } };
    };

    const hooks = `
      const STUBS = {
        'ui.js': 'export default { showError() {} };',
        'appConfig.js': 'export const invalidateSettings = () => {};',
      };
      export async function resolve(specifier, context, next) {
        const name = specifier.split(/[?#]/)[0].split('/').pop();
        if (Object.hasOwn(STUBS, name)) return { url: 'stub:' + name, shortCircuit: true };
        return next(specifier, context);
      }
      export async function load(url, context, next) {
        if (url.startsWith('stub:')) {
          return { format: 'module', source: STUBS[url.slice(5)], shortCircuit: true };
        }
        const result = await next(url, context);
        return url.includes('/static/js/') ? { ...result, format: 'module' } : result;
      }
    `;
    register('data:text/javascript,' + encodeURIComponent(hooks));

    const { initTtsSettings } = await import(pathToFileURL('./static/js/settings/speech.js').href);
    await initTtsSettings({ restricted: async () => !!scenario.restricted });

    const snapshots = {
      initial: {
        provider: dom['set-ttsProviderSelect'].value,
        voiceInputDisplay: dom['set-ttsVoiceInput'].style.display,
        voiceSelectDisplay: dom['set-ttsVoiceSelect'].style.display,
        voiceInputValue: dom['set-ttsVoiceInput'].value,
        emptyStateDisplay: dom['set-ttsEmptyState'].style.display,
        clearBtnDisplay: dom['set-ttsApiKeyClearBtn'].style.display,
        apiKeyPlaceholder: dom['set-ttsApiKeyInput'].placeholder,
      },
    };

    for (const step of (scenario.steps || [])) {
      if (step.action === 'setProvider') {
        dom['set-ttsProviderSelect'].value = step.value;
        await dom['set-ttsProviderSelect'].dispatch('change');
      } else if (step.action === 'setVoiceInput') {
        dom['set-ttsVoiceInput'].value = step.value;
        await dom['set-ttsVoiceInput'].dispatch('change');
      } else if (step.action === 'setEndpointUrl') {
        dom['set-ttsEndpointUrlInput'].value = step.value;
        await dom['set-ttsEndpointUrlInput'].dispatch('change');
      } else if (step.action === 'setEndpointUrlWhileTypingKey') {
        dom['set-ttsEndpointUrlInput'].value = step.url;
        const inFlight = dom['set-ttsEndpointUrlInput'].dispatch('change');
        // Simulate typing into the API key input before the URL POST finishes.
        await new Promise(r => setTimeout(r, 10));
        dom['set-ttsApiKeyInput'].value = step.typedKey;
        await inFlight;
        await new Promise(r => setTimeout(r, (scenario.postDelayMs || 0) + 20));
      } else if (step.action === 'commitApiKey') {
        await dom['set-ttsApiKeyInput'].dispatch('change');
        await new Promise(r => setTimeout(r, (scenario.postDelayMs || 0) + 20));
      } else if (step.action === 'setApiKey') {
        dom['set-ttsApiKeyInput'].value = step.value;
        await dom['set-ttsApiKeyInput'].dispatch('input');
        await dom['set-ttsApiKeyInput'].dispatch('change');
      } else if (step.action === 'fireApiKeyChangeThenWaitThenSetUrl') {
        dom['set-ttsApiKeyInput'].value = step.key;
        dom['set-ttsApiKeyInput'].dispatch('input');
        const keySave = dom['set-ttsApiKeyInput'].dispatch('change');
        await new Promise(r => setTimeout(r, step.waitMs));
        dom['set-ttsEndpointUrlInput'].value = step.url;
        const urlSave = dom['set-ttsEndpointUrlInput'].dispatch('change');
        await Promise.all([keySave, urlSave]);
        await new Promise(r => setTimeout(r, (step.settleMs || 0) + 50));
      } else if (step.action === 'fireTwoQuickEdits') {
        dom['set-ttsEndpointUrlInput'].value = step.firstUrl;
        const p1 = dom['set-ttsEndpointUrlInput'].dispatch('change');
        await new Promise(r => setTimeout(r, step.gapMs || 15));
        dom['set-ttsEndpointUrlInput'].value = step.secondUrl;
        const p2 = dom['set-ttsEndpointUrlInput'].dispatch('change');
        await Promise.all([p1, p2]);
        await new Promise(r => setTimeout(r, (step.settleMs || 0) + 50));
      } else if (step.action === 'setVoiceSelect') {
        dom['set-ttsVoiceSelect'].value = step.value;
        await dom['set-ttsVoiceSelect'].dispatch('change');
      } else if (step.action === 'wait') {
        await new Promise(r => setTimeout(r, step.ms || 50));
      } else if (step.action === 'clickClearKey') {
        await dom['set-ttsApiKeyClearBtn'].dispatch('click');
      }
      if (step.snapshot) {
        snapshots[step.snapshot] = {
          provider: dom['set-ttsProviderSelect'].value,
          voiceInputDisplay: dom['set-ttsVoiceInput'].style.display,
          voiceSelectDisplay: dom['set-ttsVoiceSelect'].style.display,
          voiceInputValue: dom['set-ttsVoiceInput'].value,
          emptyStateDisplay: dom['set-ttsEmptyState'].style.display,
          clearBtnDisplay: dom['set-ttsApiKeyClearBtn'].style.display,
          apiKeyValue: dom['set-ttsApiKeyInput'].value,
          apiKeyPlaceholder: dom['set-ttsApiKeyInput'].placeholder,
        };
      }
    }

    console.log(JSON.stringify({ requests, snapshots, currentSettings }));
    """
)


def _run_speech_scenario(scenario: dict) -> dict:
    result = subprocess.run(
        ["node", "--input-type=module", "-e", _SPEECH_HARNESS, json.dumps(scenario)],
        cwd=ROOT,
        capture_output=True,
        timeout=20,
        text=True,
    )
    assert result.returncode == 0, f"node failed:\nSTDERR:\n{result.stderr}\nSTDOUT:\n{result.stdout}"
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_local_kokoro_switch_from_custom_defaults_to_af_heart_and_preserves_custom_voice():
    # Switch from Custom (tts-1, alloy) to Local -> must save af_heart and show free-text input.
    out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": "https://api.openai.com/v1",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {"action": "setProvider", "value": "local", "snapshot": "afterLocal"},
            {"action": "setVoiceInput", "value": "bf_emma", "snapshot": "afterEdit"},
        ],
    })
    assert out["snapshots"]["afterLocal"]["provider"] == "local"
    assert out["snapshots"]["afterLocal"]["voiceSelectDisplay"] == "none"
    assert out["snapshots"]["afterLocal"]["voiceInputDisplay"] == ""
    assert out["snapshots"]["afterLocal"]["voiceInputValue"] == "af_heart"

    posts = [r["body"] for r in out["requests"] if r["method"] == "POST" and r["url"] == "/api/auth/settings"]
    assert posts[0]["tts_provider"] == "local"
    assert posts[0]["tts_voice"] == "af_heart"
    assert posts[1]["tts_provider"] == "local"
    assert posts[1]["tts_voice"] == "bf_emma"

    # Reload with saved Local Kokoro custom voice + model tts-1 -> must preserve bf_emma!
    reload_out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "local",
            "tts_model": "tts-1",
            "tts_voice": "bf_emma",
            "tts_speed": "1",
        },
    })
    assert reload_out["snapshots"]["initial"]["provider"] == "local"
    assert reload_out["snapshots"]["initial"]["voiceSelectDisplay"] == "none"
    assert reload_out["snapshots"]["initial"]["voiceInputDisplay"] == ""
    assert reload_out["snapshots"]["initial"]["voiceInputValue"] == "bf_emma"
    assert not any(r["method"] == "POST" for r in reload_out["requests"])


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_endpoint_outage_and_member_view_do_not_disable_tts_or_post():
    # Admin with HTTP 503 on /api/model-endpoints -> must preserve endpoint and NOT post disabled.
    outage = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 503,
        "endpointsBody": {"detail": "temporary outage"},
        "settings": {
            "tts_enabled": True,
            "tts_provider": "endpoint:ep-voice",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
    })
    assert outage["snapshots"]["initial"]["provider"] == "endpoint:ep-voice"
    assert outage["snapshots"]["initial"]["emptyStateDisplay"] == "none"
    assert not any(r["method"] == "POST" for r in outage["requests"])

    # Member (restricted: true) -> must not fetch /api/model-endpoints or post settings.
    member = _run_speech_scenario({
        "restricted": True,
        "endpointsStatus": 403,
        "endpointsBody": {},
        "settings": {
            "tts_enabled": True,
            "tts_provider": "endpoint:ep-voice",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
    })
    assert member["snapshots"]["initial"]["provider"] == "endpoint:ep-voice"
    assert member["snapshots"]["initial"]["emptyStateDisplay"] == "none"
    assert not any(r["url"] == "/api/model-endpoints" for r in member["requests"])
    assert not any(r["method"] == "POST" for r in member["requests"])

    # Authoritative 200 list where saved endpoint is missing -> NEVER auto-disables on load.
    missing_ep = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "endpoint:deleted-ep",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
    })
    assert missing_ep["snapshots"]["initial"]["provider"] == "endpoint:deleted-ep"
    assert missing_ep["snapshots"]["initial"]["emptyStateDisplay"] == "block"
    assert not any(r["method"] == "POST" for r in missing_ep["requests"])

    # Three QA-reported cases that must NEVER save disabled on Settings open:
    # 1) Saved endpoint switched off (is_enabled: false)
    disabled_ep = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [
            {
                "id": "ep-off",
                "name": "Switched Off TTS",
                "is_enabled": False,
                "base_url": "https://api.openai.com/v1",
                "models": ["tts-1"],
            }
        ],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "endpoint:ep-off",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
    })
    assert disabled_ep["snapshots"]["initial"]["provider"] == "endpoint:ep-off"
    assert not any(r["method"] == "POST" for r in disabled_ep["requests"])

    # 2) Saved endpoint with empty model list
    empty_models_ep = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [
            {
                "id": "ep-empty",
                "name": "Custom Speech",
                "is_enabled": True,
                "base_url": "http://127.0.0.1:8880/v1",
                "models": [],
            }
        ],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "endpoint:ep-empty",
            "tts_model": "kokoro",
            "tts_voice": "af_heart",
            "tts_speed": "1",
        },
    })
    assert empty_models_ep["snapshots"]["initial"]["provider"] == "endpoint:ep-empty"
    assert not any(r["method"] == "POST" for r in empty_models_ep["requests"])

    # 3) Saved endpoint whose only model is xtts_v2
    xtts_ep = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [
            {
                "id": "ep-xtts",
                "name": "Coqui",
                "is_enabled": True,
                "base_url": "http://127.0.0.1:8020/v1",
                "models": ["xtts_v2"],
            }
        ],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "endpoint:ep-xtts",
            "tts_model": "xtts_v2",
            "tts_voice": "en_speaker_1",
            "tts_speed": "1",
        },
    })
    assert xtts_ep["snapshots"]["initial"]["provider"] == "endpoint:ep-xtts"
    assert xtts_ep["snapshots"]["initial"]["emptyStateDisplay"] == "none"
    assert not any(r["method"] == "POST" for r in xtts_ep["requests"])


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_typing_api_key_while_url_save_is_in_flight_is_not_truncated():
    out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "postDelayMs": 60,
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": "",
            "tts_api_key": "",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {
                "action": "setEndpointUrlWhileTypingKey",
                "url": "http://127.0.0.1:9001/v1",
                "typedKey": "sk-typed-while-saving",
                "snapshot": "afterUrlSave",
            },
            {
                "action": "commitApiKey",
                "snapshot": "afterKeySave",
            },
        ],
    })
    assert out["snapshots"]["afterUrlSave"]["apiKeyValue"] == "sk-typed-while-saving"
    assert out["currentSettings"]["tts_api_key"] == "sk-typed-while-saving"
    assert out["snapshots"]["afterKeySave"]["apiKeyValue"] == ""
    assert out["snapshots"]["afterKeySave"]["clearBtnDisplay"] == ""


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
@pytest.mark.parametrize("wait_ms", [100, 800])
def test_key_for_a_then_url_b_never_sends_key_to_b(wait_ms):
    """Covers both 100 ms (in-flight) and 800 ms (post-save) URL switches with a 700 ms save delay."""
    out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "postDelayMs": 700,
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/v1",
            "tts_api_key": "",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {
                "action": "fireApiKeyChangeThenWaitThenSetUrl",
                "key": "sk-only-for-a",
                "waitMs": wait_ms,
                "url": "http://127.0.0.1:9002/v1",
                "settleMs": 1500,
                "snapshot": "final",
            },
        ],
    })
    posts = [r["body"] for r in out["requests"] if r["method"] == "POST" and r["url"] == "/api/auth/settings"]
    assert len(posts) == 2, posts
    assert posts[0]["tts_endpoint_url"] == "http://127.0.0.1:9001/v1"
    assert posts[0].get("tts_api_key") == "sk-only-for-a"
    assert posts[1]["tts_endpoint_url"] == "http://127.0.0.1:9002/v1"
    assert "tts_api_key" not in posts[1]
    assert out["currentSettings"]["tts_endpoint_url"] == "http://127.0.0.1:9002/v1"
    assert out["currentSettings"]["tts_api_key"] == ""
    assert out["snapshots"]["final"]["apiKeyValue"] == ""
    assert out["snapshots"]["final"]["clearBtnDisplay"] == "none"


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
@pytest.mark.parametrize(
    ("url_a", "url_b"),
    [
        ("http://127.0.0.1:9001/v1", "http://127.0.0.1:9002/v1"),
        ("https://user1:pass1@tts.example.com/v1", "https://user2:pass2@tts.example.com/v1"),
        ("htp://host-a.local/v1", "htp://host-b.local/v1"),
    ],
)
def test_failed_key_save_for_a_then_url_b_drops_stale_key(url_a, url_b):
    out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "postStatuses": [500, 200],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": url_a,
            "tts_api_key": "",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {"action": "setApiKey", "value": "sk-failed-a", "snapshot": "afterFailedA"},
            {"action": "setEndpointUrl", "value": url_b, "snapshot": "afterUrlB"},
        ],
    })
    assert out["snapshots"]["afterFailedA"]["apiKeyValue"] == "sk-failed-a"
    posts = [r["body"] for r in out["requests"] if r["method"] == "POST" and r["url"] == "/api/auth/settings"]
    assert len(posts) == 2, posts
    assert posts[0]["tts_endpoint_url"] == url_a
    assert posts[0].get("tts_api_key") == "sk-failed-a"
    assert posts[1]["tts_endpoint_url"] == url_b
    assert "tts_api_key" not in posts[1]
    assert out["currentSettings"]["tts_api_key"] == ""
    assert out["snapshots"]["afterUrlB"]["apiKeyValue"] == ""


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_failed_key_save_for_a_retries_key_when_url_stays_a():
    out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "postStatuses": [500, 200],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/v1",
            "tts_api_key": "",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {"action": "setApiKey", "value": "sk-retry-a", "snapshot": "afterFailedA"},
            {"action": "setVoiceInput", "value": "nova", "snapshot": "afterRetryA"},
        ],
    })
    assert out["snapshots"]["afterFailedA"]["apiKeyValue"] == "sk-retry-a"
    posts = [r["body"] for r in out["requests"] if r["method"] == "POST" and r["url"] == "/api/auth/settings"]
    assert len(posts) == 2, posts
    assert posts[1]["tts_endpoint_url"] == "http://127.0.0.1:9001/v1"
    assert posts[1].get("tts_api_key") == "sk-retry-a"
    assert out["currentSettings"]["tts_api_key"] == "sk-retry-a"
    assert out["snapshots"]["afterRetryA"]["apiKeyValue"] == ""
    assert out["snapshots"]["afterRetryA"]["clearBtnDisplay"] == ""


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_two_quick_edits_serialize_so_server_ends_with_last_edit():
    # First POST is much slower (250 ms) than second POST (10 ms); serialization
    # must ensure the second edit is applied last on the server.
    out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "postDelaysMs": [250, 10],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": "",
            "tts_api_key": "",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {
                "action": "fireTwoQuickEdits",
                "firstUrl": "http://127.0.0.1:9001/v1",
                "secondUrl": "http://127.0.0.1:9002/v1",
                "gapMs": 15,
                "settleMs": 350,
                "snapshot": "final",
            },
        ],
    })
    posts = [r["body"] for r in out["requests"] if r["method"] == "POST" and r["url"] == "/api/auth/settings"]
    assert [p["tts_endpoint_url"] for p in posts] == [
        "http://127.0.0.1:9001/v1",
        "http://127.0.0.1:9002/v1",
    ]
    assert out["currentSettings"]["tts_endpoint_url"] == "http://127.0.0.1:9002/v1"


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_custom_key_clear_button_and_url_change_sync_ui():
    out = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/v1",
            "tts_api_key": "sk-server-a",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {"action": "clickClearKey", "snapshot": "afterClear"},
        ],
    })
    assert out["snapshots"]["initial"]["clearBtnDisplay"] == ""
    assert "Saved key" in out["snapshots"]["initial"]["apiKeyPlaceholder"]
    assert out["snapshots"]["afterClear"]["clearBtnDisplay"] == "none"
    assert out["snapshots"]["afterClear"]["apiKeyPlaceholder"] == "Optional API key"
    posts = [r["body"] for r in out["requests"] if r["method"] == "POST" and r["url"] == "/api/auth/settings"]
    assert posts[0]["tts_api_key"] == ""

    # Changing URL when server clears key updates Clear button & placeholder immediately.
    url_change = _run_speech_scenario({
        "restricted": False,
        "endpointsStatus": 200,
        "endpointsBody": [],
        "settings": {
            "tts_enabled": True,
            "tts_provider": "custom",
            "tts_endpoint_url": "http://127.0.0.1:9001/v1",
            "tts_api_key": "sk-server-a",
            "tts_model": "tts-1",
            "tts_voice": "alloy",
            "tts_speed": "1",
        },
        "steps": [
            {"action": "setEndpointUrl", "value": "http://127.0.0.1:9002/v1", "snapshot": "afterUrlChange"},
        ],
    })
    assert url_change["snapshots"]["afterUrlChange"]["clearBtnDisplay"] == "none"
    assert url_change["snapshots"]["afterUrlChange"]["apiKeyPlaceholder"] == "Optional API key"
