"""Behavioral regression tests for safe error responses, secret encryption, and hashing."""

import asyncio
import importlib.util
import json
import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.log_safety import safe_error_message
from routes import model_routes
from routes.search import search_routes
from routes.vault import vault_routes
from src import secret_storage
from src.tools import vault as vault_tool

_SECRET = "postgresql://odysseus:supersecret99@10.0.0.7/prod /srv/private/key.pem"


def test_safe_error_message_logs_detail_and_hides_secret(caplog):
    log = logging.getLogger("test.safe_error_message")
    with caplog.at_level(logging.ERROR, logger="test.safe_error_message"):
        msg = safe_error_message("Database query failed", RuntimeError(_SECRET), logger=log)
    assert msg == "Database query failed (RuntimeError)"
    assert "supersecret99" not in msg
    assert "/srv/private/key.pem" not in msg
    assert "supersecret99" in caplog.text


def test_vault_session_is_encrypted_on_disk_and_legacy_plaintext_migrates(tmp_path, monkeypatch):
    vault_file = tmp_path / "vault.json"
    key_file = tmp_path / ".app_key"
    monkeypatch.setattr(secret_storage, "_KEY_PATH", key_file)
    monkeypatch.setattr(secret_storage, "_fernet", None)
    monkeypatch.setattr(vault_routes, "VAULT_FILE", vault_file)
    monkeypatch.setattr(vault_tool, "VAULT_FILE", str(vault_file))

    # 1. Saving via vault_routes encrypts BW_SESSION on disk
    vault_routes._save_config({"owner": "alice", "email": "a@example.com", "session": "bw-secret-session-token"})
    raw_on_disk = vault_file.read_text(encoding="utf-8")
    assert "bw-secret-session-token" not in raw_on_disk
    parsed = json.loads(raw_on_disk)
    assert parsed["session"].startswith("enc:")
    if os.name != "nt":
        assert stat.S_IMODE(vault_file.stat().st_mode) == 0o600

    # 2. Both vault_routes and src/tools/vault decrypt transparently
    assert vault_routes._load_config()["session"] == "bw-secret-session-token"
    assert vault_tool._load_vault_config()["session"] == "bw-secret-session-token"

    # 3. Legacy plaintext vault.json remains readable and upgrades on next save
    vault_file.write_text(json.dumps({"owner": "alice", "session": "legacy-plain-session"}), encoding="utf-8")
    assert vault_routes._load_config()["session"] == "legacy-plain-session"
    assert vault_tool._load_vault_config()["session"] == "legacy-plain-session"
    cfg = vault_routes._load_config()
    vault_routes._save_config(cfg)
    assert "legacy-plain-session" not in vault_file.read_text(encoding="utf-8")
    assert vault_routes._load_config()["session"] == "legacy-plain-session"


def test_setup_non_interactive_password_not_printed_to_stdout(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("setup_security_test", Path("setup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    auth_file = tmp_path / "auth.json"
    monkeypatch.setattr(mod, "AUTH_FILE", str(auth_file))
    monkeypatch.delenv("ODYSSEUS_ADMIN_USER", raising=False)
    monkeypatch.delenv("ODYSSEUS_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("ODYSSEUS_SKIP_ADMIN_PROMPT", "1")
    monkeypatch.setattr(mod.sys.stdin, "isatty", lambda: False)

    result = mod.create_default_admin()
    assert result == "created"
    out = capsys.readouterr().out
    pw_file = tmp_path / ".initial_admin_password"
    assert pw_file.exists()
    secret_pw = pw_file.read_text(encoding="utf-8").strip()
    assert len(secret_pw) >= 8
    assert secret_pw not in out
    if os.name != "nt":
        assert stat.S_IMODE(pw_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600


def test_search_routes_hide_raw_exception_details(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError(_SECRET)

    monkeypatch.setattr(search_routes, "comprehensive_web_search", boom)
    router = search_routes.setup_search_routes(SimpleNamespace())
    endpoint = next(r.endpoint for r in router.routes if r.path == "/api/search")

    class _Req:
        query_params = {"query": "test"}
        headers = {}

        async def form(self):
            return {}

    res = asyncio.run(endpoint(_Req()))
    assert res["sources"] == []
    assert "supersecret99" not in res["error"]
    assert "RuntimeError" in res["error"]


def test_model_probe_and_fingerprint_harden_errors_and_hashing(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError(_SECRET)

    monkeypatch.setattr(model_routes.httpx, "get", boom)
    res = model_routes._ping_endpoint("http://127.0.0.1:8000/v1", api_key="sk-secret")
    assert res["reachable"] is False
    assert "supersecret99" not in str(res.get("error") or "")

    fp1 = model_routes._api_key_fingerprint("sk-test-alpha")
    fp2 = model_routes._api_key_fingerprint("sk-test-beta")
    assert len(fp1) == 8 and len(fp2) == 8
    assert fp1 != fp2
    assert fp1 == model_routes._api_key_fingerprint("  sk-test-alpha  ")


def test_chatgpt_usage_error_payload_uses_curated_messages():
    from routes.chatgpt_subscription_routes import usage_error_payload
    from src.chatgpt_subscription import ChatGPTUsageUnavailable

    exc = ChatGPTUsageUnavailable(
        "upstream",
        "Traceback (most recent call last): internal token sk-secret-leak",
        status_code=502,
    )
    payload = usage_error_payload(exc)
    assert payload["available"] is False
    assert payload["reason"] == "upstream"
    assert payload["status_code"] == 502
    assert "sk-secret-leak" not in payload["message"]
    assert "Traceback" not in payload["message"]
    assert payload["message"] == "ChatGPT usage service returned HTTP 502."

    reauth = usage_error_payload(ChatGPTUsageUnavailable("reauth", "raw internal stack", status_code=401))
    assert reauth["reconnect_suggested"] is True
    assert "raw internal stack" not in reauth["message"]


def test_ping_endpoints_route_handles_probe_exception_safely(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    class _FakeEp:
        id = "ep-1"
        name = "Local Test"
        base_url = "http://127.0.0.1:9999/v1"
        api_key = ""
        endpoint_kind = "llm"
        cached_models = "[]"
        is_enabled = True

    class _FakeDB:
        def query(self, *args, **kwargs):
            return self

        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return [_FakeEp()]

        def close(self):
            pass

    monkeypatch.setattr(model_routes, "SessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(model_routes, "require_admin", lambda req: None)
    monkeypatch.setattr(
        model_routes,
        "_ping_endpoint",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError(_SECRET)),
    )

    test_app = FastAPI()
    test_app.include_router(model_routes.setup_model_routes(SimpleNamespace()))
    client = TestClient(test_app)
    resp = client.get("/api/ping")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["endpoints"]) == 1
    entry = body["endpoints"][0]
    assert entry["status"] == "offline"
    assert entry["error"] == "Endpoint health check failed"
    assert "supersecret99" not in entry["error"]
    assert "/srv/private/key.pem" not in entry["error"]


def test_revalidating_static_sets_no_cache_on_mjs_and_supports_304(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import app as main_app

    (tmp_path / "purify.es.mjs").write_text("export default {};\n", encoding="utf-8")
    (tmp_path / "mod.js").write_text("export const x = 1;\n", encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    test_app = FastAPI()
    test_app.mount("/static", main_app._RevalidatingStatic(directory=str(tmp_path)), name="static")
    client = TestClient(test_app)

    r_mjs = client.get("/static/purify.es.mjs")
    assert r_mjs.status_code == 200
    assert "javascript" in (r_mjs.headers.get("content-type") or "").lower()
    assert r_mjs.headers.get("cache-control") == "no-cache"

    etag = r_mjs.headers.get("etag")
    assert etag
    r_304 = client.get("/static/purify.es.mjs", headers={"If-None-Match": etag})
    assert r_304.status_code == 304

    r_js = client.get("/static/mod.js")
    assert r_js.status_code == 200
    assert r_js.headers.get("cache-control") == "no-cache"

    r_png = client.get("/static/logo.png")
    assert r_png.status_code == 200
    assert r_png.headers.get("cache-control") != "no-cache"


def test_embedding_endpoint_log_redacts_url_credentials(tmp_path, monkeypatch, caplog):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import embedding_routes
    from src import url_safety

    ep_file = tmp_path / "embedding_endpoint.json"
    monkeypatch.setattr(embedding_routes, "_ENDPOINT_FILE", str(ep_file))
    monkeypatch.setattr(url_safety, "check_outbound_url", lambda url, **kw: (True, "ok"))

    class _FakeResp:
        status_code = 200
        def raise_for_status(self):
            return None

    monkeypatch.setattr(url_safety, "safe_httpx_request", lambda *a, **kw: _FakeResp())
    monkeypatch.setattr(embedding_routes, "require_admin", lambda: None)

    test_app = FastAPI()
    router = embedding_routes.setup_embedding_routes()
    router.dependencies.clear()
    test_app.include_router(router)
    client = TestClient(test_app)

    with caplog.at_level(logging.INFO, logger="routes.embedding_routes"):
        resp = client.post(
            "/api/embeddings/endpoint",
            data={"url": "http://user:topsecretpw@127.0.0.1:8080/v1/embeddings?api_key=leakme", "model": "m"},
        )
    assert resp.status_code == 200
    assert "topsecretpw" not in caplog.text
    assert "leakme" not in caplog.text
    assert "http://127.0.0.1:8080/v1/embeddings" in caplog.text

