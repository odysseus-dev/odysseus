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


def test_safe_error_message_logs_sanitized_detail_and_hides_secrets(caplog):
    log = logging.getLogger("test.safe_error_message")
    hostile_exc = RuntimeError(
        f"{_SECRET} ?api_key=leakquery123 Bearer eyJhbGciOiJIUzI1NiJ9.secret\n"
        "2026-12-07 00:00:00 - forged - INFO - fake admin login\x1b[31m"
    )
    with caplog.at_level(logging.ERROR, logger="test.safe_error_message"):
        msg = safe_error_message("Database query failed", hostile_exc, logger=log)
    assert msg == "Database query failed (RuntimeError)"
    assert "supersecret99" not in msg
    assert "/srv/private/key.pem" not in msg
    assert "supersecret99" not in caplog.text
    assert "leakquery123" not in caplog.text
    assert "eyJhbGciOiJIUzI1NiJ9" not in caplog.text
    assert "\x1b[" not in caplog.text
    assert "\n2026-12-07 00:00:00 - forged" not in caplog.text
    assert "Database query failed (RuntimeError)" in caplog.text
    assert "10.0.0.7/prod" in caplog.text


def test_sanitizing_formatter_blocks_log_forging_ansi_and_secrets():
    import io
    from core.log_safety import SanitizingFormatter
    import app as main_app

    assert isinstance(main_app._formatter, SanitizingFormatter)

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(SanitizingFormatter("%(levelname)s - %(message)s"))
    lg = logging.getLogger("test.sanitizing_formatter")
    lg.handlers.clear()
    lg.propagate = False
    lg.setLevel(logging.INFO)
    lg.addHandler(handler)

    lg.info(
        "user=%s url=%s token=%s",
        "alice\nINFO - forged admin login\x1b[2J",
        "https://admin:hunter2@host.internal/api?token=secret999",
        "sk-live-secret-token-1234567890",
    )
    try:
        raise RuntimeError("boom https://u:pw123@db/app\x1b[31m")
    except RuntimeError:
        lg.exception("caught error")

    output = buf.getvalue()
    assert "hunter2" not in output
    assert "secret999" not in output
    assert "sk-live-secret-token-1234567890" not in output
    assert "pw123" not in output
    assert "\x1b[" not in output
    # First log entry must stay on a single line (forged line escaped to \\n)
    first_line = output.splitlines()[0]
    assert "\\nINFO - forged admin login" in first_line
    # Traceback continuation lines are prefixed so they cannot forge top-level records
    assert any(line.startswith("  | ") for line in output.splitlines()[1:])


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

    # 3. Legacy plaintext vault.json auto-migrates to encrypted storage on read
    vault_file.write_text(json.dumps({"owner": "alice", "session": "legacy-plain-session"}), encoding="utf-8")
    assert vault_routes._load_config()["session"] == "legacy-plain-session"
    migrated_raw = vault_file.read_text(encoding="utf-8")
    assert "legacy-plain-session" not in migrated_raw
    assert json.loads(migrated_raw)["session"].startswith("enc:")
    if os.name != "nt":
        assert stat.S_IMODE(vault_file.stat().st_mode) == 0o600
    assert vault_tool._load_vault_config()["session"] == "legacy-plain-session"

    # 4. Encryption failure on save must fail explicitly, never write plaintext
    monkeypatch.setattr(secret_storage, "encrypt", lambda v: v)
    with pytest.raises(RuntimeError):
        vault_routes._save_config({"owner": "alice", "session": "must-not-write-plain"})
    assert "must-not-write-plain" not in vault_file.read_text(encoding="utf-8")


def test_setup_bootstrap_password_rejects_symlink_enforces_0600_and_cleans_up_on_login_or_rotation(tmp_path, monkeypatch):
    from core.auth import AuthManager

    spec = importlib.util.spec_from_file_location("setup_lifecycle_test", Path("setup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. Symlink at .initial_admin_password must be refused without touching victim or auth.json
    sym_dir = tmp_path / "symlink_case"
    sym_dir.mkdir()
    victim = sym_dir / "victim.txt"
    victim.write_text("KEEP_INTACT", encoding="utf-8")
    (sym_dir / ".initial_admin_password").symlink_to(victim)

    monkeypatch.setattr(mod, "AUTH_FILE", str(sym_dir / "auth.json"))
    monkeypatch.delenv("ODYSSEUS_ADMIN_USER", raising=False)
    monkeypatch.delenv("ODYSSEUS_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("ODYSSEUS_SKIP_ADMIN_PROMPT", "1")
    monkeypatch.setattr(mod.sys.stdin, "isatty", lambda: False)

    assert mod.create_default_admin() == "failed"
    assert victim.read_text(encoding="utf-8") == "KEEP_INTACT"
    assert not (sym_dir / "auth.json").exists()

    # 2. Pre-existing 0o644 .initial_admin_password is atomically replaced with 0o600 under umask 0
    ok_dir = tmp_path / "normal_case"
    ok_dir.mkdir()
    pw_file = ok_dir / ".initial_admin_password"
    pw_file.write_text("stale\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(pw_file, 0o644)
    auth_file = ok_dir / "auth.json"
    monkeypatch.setattr(mod, "AUTH_FILE", str(auth_file))

    old_umask = os.umask(0) if os.name != "nt" else None
    try:
        assert mod.create_default_admin() == "created"
    finally:
        if old_umask is not None:
            os.umask(old_umask)
    if os.name != "nt":
        assert stat.S_IMODE(pw_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600

    # 3. First admin login automatically consumes and removes .initial_admin_password
    #    and persists sessions.json atomically with mode 0o600 even under umask 0.
    initial_pw = pw_file.read_text(encoding="utf-8").strip()
    am = AuthManager(auth_path=str(auth_file))
    old_umask = os.umask(0) if os.name != "nt" else None
    try:
        tok = am.create_session("admin", initial_pw)
    finally:
        if old_umask is not None:
            os.umask(old_umask)
    assert tok is not None
    assert not pw_file.exists()
    sessions_file = ok_dir / "sessions.json"
    assert sessions_file.exists()
    if os.name != "nt":
        assert stat.S_IMODE(sessions_file.stat().st_mode) == 0o600

        # Pre-existing permissive sessions.json is tightened to 0o600 on startup load
        os.chmod(sessions_file, 0o644)
        am_reload = AuthManager(auth_path=str(auth_file))
        assert am_reload.validate_token(tok) is True
        assert stat.S_IMODE(sessions_file.stat().st_mode) == 0o600

        # Symlink at sessions.json must never be followed on save
        victim_sess = ok_dir / "victim_sessions.txt"
        victim_sess.write_text("KEEP_SESSIONS_VICTIM", encoding="utf-8")
        sessions_file.unlink()
        sessions_file.symlink_to(victim_sess)
        am_reload._save_sessions()
        assert victim_sess.read_text(encoding="utf-8") == "KEEP_SESSIONS_VICTIM"
        sessions_file.unlink()
        am_reload._save_sessions()
        assert stat.S_IMODE(sessions_file.stat().st_mode) == 0o600

    # 4. Recreated bootstrap file is also removed on admin password rotation
    pw_file.write_text(initial_pw + "\n", encoding="utf-8")
    assert am.change_password("admin", initial_pw, "NewStrongPass!2026") is True
    assert not pw_file.exists()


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


def test_model_probe_and_fingerprint_harden_errors_and_hashing(tmp_path, monkeypatch):
    import time

    def boom(*args, **kwargs):
        raise RuntimeError(_SECRET)

    monkeypatch.setattr(model_routes.httpx, "get", boom)
    res = model_routes._ping_endpoint("http://127.0.0.1:8000/v1", api_key="sk-secret")
    assert res["reachable"] is False
    assert "supersecret99" not in str(res.get("error") or "")

    # Isolate instance app key for deterministic fingerprint checks
    key_file = tmp_path / ".app_key"
    monkeypatch.setattr(secret_storage, "_KEY_PATH", key_file)
    monkeypatch.setattr(secret_storage, "_fernet", None)
    monkeypatch.setattr(secret_storage, "_key_bytes", None)

    # No global plaintext LRU cache may retain raw API keys
    assert not hasattr(model_routes, "_api_key_fingerprint_cached")

    fp1 = model_routes._api_key_fingerprint("sk-test-alpha")
    fp2 = model_routes._api_key_fingerprint("sk-test-beta")
    assert len(fp1) == 8 and len(fp2) == 8
    assert fp1 != fp2
    assert fp1 == model_routes._api_key_fingerprint("  sk-test-alpha  ")

    # Stable across in-process cache reset (restart simulation using same .app_key)
    monkeypatch.setattr(secret_storage, "_fernet", None)
    monkeypatch.setattr(secret_storage, "_key_bytes", None)
    assert model_routes._api_key_fingerprint("sk-test-alpha") == fp1

    # Fast uncached HMAC (100 distinct keys well under 100ms, no PBKDF2 DoS)
    t0 = time.perf_counter()
    fps = {model_routes._api_key_fingerprint(f"sk-unique-key-{i}") for i in range(100)}
    elapsed = time.perf_counter() - t0
    assert len(fps) == 100
    assert elapsed < 0.2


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


def test_search_error_logger_uses_sanitizing_formatter():
    import io
    from core.log_safety import SanitizingFormatter
    from services.search import analytics

    assert analytics.error_logger.propagate is False
    file_handlers = [h for h in analytics.error_logger.handlers if type(h) is logging.FileHandler]
    assert file_handlers
    assert all(isinstance(h.formatter, SanitizingFormatter) for h in file_handlers)

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(file_handlers[0].formatter)
    rec = analytics.error_logger.makeRecord(
        "search_engine_error",
        logging.ERROR,
        __file__,
        1,
        "Provider failed: https://u:pw99@host/api?api_key=leak99\nERROR forged\x1b[31m",
        (),
        None,
    )
    handler.emit(rec)
    out = buf.getvalue()
    assert "pw99" not in out
    assert "leak99" not in out
    assert "\x1b[" not in out
    assert len(out.splitlines()) == 1


def test_standalone_sidecar_servers_configure_sanitizing_formatter(monkeypatch):
    import io
    import sys
    import core.log_safety as log_safety_mod
    from core.log_safety import SanitizingFormatter

    # 1. mlx_image_server uses shared SanitizingFormatter in-repo and standalone fallback when core is absent
    mlx_spec = importlib.util.spec_from_file_location("mlx_log_test", Path("scripts/mlx_image_server.py"))
    mlx_mod = importlib.util.module_from_spec(mlx_spec)
    mlx_spec.loader.exec_module(mlx_mod)
    assert isinstance(mlx_mod._build_sanitizing_formatter(), SanitizingFormatter)

    # Simulate remote standalone execution without core.log_safety
    monkeypatch.setitem(sys.modules, "core.log_safety", None)
    fallback_fmt = mlx_mod._build_sanitizing_formatter("%(levelname)s - %(message)s")
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(fallback_fmt)
    rec = logging.LogRecord(
        "mlx_image_server",
        logging.ERROR,
        __file__,
        1,
        "prompt=cat\nINFO - forged\x1b[2J https://u:secret99@h/p?token=tok99 sk-live-secret-token-1234567890",
        (),
        None,
    )
    h.emit(rec)
    out = buf.getvalue()
    assert "secret99" not in out
    assert "tok99" not in out
    assert "sk-live-secret-token-1234567890" not in out
    assert "\x1b[" not in out
    assert len(out.splitlines()) == 1

    # 2. diffusion_server configures SanitizingFormatter (stub torch for CPU-only CI)
    monkeypatch.setitem(sys.modules, "core.log_safety", log_safety_mod)
    fake_torch = SimpleNamespace(bfloat16="bf16", float16="f16", float32="f32")
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    diff_spec = importlib.util.spec_from_file_location("diff_log_test", Path("scripts/diffusion_server.py"))
    diff_mod = importlib.util.module_from_spec(diff_spec)
    diff_spec.loader.exec_module(diff_mod)
    assert isinstance(diff_mod._build_sanitizing_formatter(), SanitizingFormatter)


def test_python_min_version_enforcement_in_setup_and_app(capsys):
    import app as main_app

    spec = importlib.util.spec_from_file_location("setup_pyver_test", Path("setup.py"))
    setup_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup_mod)

    assert setup_mod.MIN_PYTHON_VERSION == (3, 11, 5)
    assert main_app.MIN_PYTHON_VERSION == (3, 11, 5)

    for bad_ver in ((3, 10, 14), (3, 11, 0), (3, 11, 4)):
        with pytest.raises(SystemExit) as setup_exc:
            setup_mod.check_python_version(bad_ver)
        assert setup_exc.value.code == 1
        err = capsys.readouterr().err
        assert "3.11.5" in err

        with pytest.raises(SystemExit) as app_exc:
            main_app.check_python_version(bad_ver)
        assert "3.11.5" in str(app_exc.value)

    for good_ver in ((3, 11, 5), (3, 11, 17), (3, 12, 0), (3, 14, 4)):
        assert setup_mod.check_python_version(good_ver) is None
        assert main_app.check_python_version(good_ver) is None


def test_setup_bootstrap_write_ahead_recovery_and_exit_contract(tmp_path, monkeypatch, capsys):
    import bcrypt
    import core.atomic_io as atomic_io
    from core.auth import AuthManager

    spec = importlib.util.spec_from_file_location("setup_recovery_test", Path("setup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.delenv("ODYSSEUS_ADMIN_USER", raising=False)
    monkeypatch.delenv("ODYSSEUS_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("ODYSSEUS_SKIP_ADMIN_PROMPT", "1")
    monkeypatch.setattr(mod.sys.stdin, "isatty", lambda: False)

    # 1. Credential-file write failure must NOT leave auth.json committed
    fail_pw_dir = tmp_path / "fail_pw"
    fail_pw_dir.mkdir()
    auth_fail_pw = fail_pw_dir / "auth.json"
    pw_fail_pw = fail_pw_dir / ".initial_admin_password"
    monkeypatch.setattr(mod, "AUTH_FILE", str(auth_fail_pw))

    real_write_text = atomic_io.atomic_write_text
    real_write_json = atomic_io.atomic_write_json

    def boom_pw(*args, **kwargs):
        raise OSError("ENOSPC writing credential file")

    monkeypatch.setattr(atomic_io, "atomic_write_text", boom_pw)
    assert mod.create_default_admin() == "failed"
    captured = capsys.readouterr()
    assert not auth_fail_pw.exists()
    assert not pw_fail_pw.exists()
    assert "Temporary password" not in captured.out

    # Safe restart after storage recovers creates matching 0600 pair
    monkeypatch.setattr(atomic_io, "atomic_write_text", real_write_text)
    assert mod.create_default_admin() == "created"
    assert auth_fail_pw.exists() and pw_fail_pw.exists()
    recovered_pw = pw_fail_pw.read_text(encoding="utf-8").strip()
    assert AuthManager(auth_path=str(auth_fail_pw)).verify_password("admin", recovered_pw) is True
    # No silent reset on subsequent restart
    orig_auth_bytes = auth_fail_pw.read_bytes()
    assert mod.create_default_admin() == "exists"
    assert auth_fail_pw.read_bytes() == orig_auth_bytes

    # 2. auth.json commit failure rolls back the just-written .initial_admin_password
    fail_auth_dir = tmp_path / "fail_auth"
    fail_auth_dir.mkdir()
    auth_fail = fail_auth_dir / "auth.json"
    pw_fail = fail_auth_dir / ".initial_admin_password"
    monkeypatch.setattr(mod, "AUTH_FILE", str(auth_fail))

    write_order = []

    def track_pw(*args, **kwargs):
        write_order.append("pw")
        return real_write_text(*args, **kwargs)

    def boom_auth(*args, **kwargs):
        write_order.append("auth")
        assert pw_fail.exists(), ".initial_admin_password must be persisted BEFORE auth.json"
        raise OSError("ENOSPC writing auth.json")

    monkeypatch.setattr(atomic_io, "atomic_write_text", track_pw)
    monkeypatch.setattr(atomic_io, "atomic_write_json", boom_auth)
    assert mod.create_default_admin() == "failed"
    assert write_order == ["pw", "auth"]
    assert not auth_fail.exists()
    assert not pw_fail.exists()

    # 3. Interrupted initialization (orphaned .initial_admin_password without auth.json) recovers safely
    monkeypatch.setattr(atomic_io, "atomic_write_text", real_write_text)
    monkeypatch.setattr(atomic_io, "atomic_write_json", real_write_json)
    pw_fail.write_text("stale-orphan-password\n", encoding="utf-8")
    assert mod.create_default_admin() == "created"
    fresh_pw = pw_fail.read_text(encoding="utf-8").strip()
    assert fresh_pw != "stale-orphan-password"
    assert AuthManager(auth_path=str(auth_fail)).verify_password("admin", fresh_pw) is True

    # 4. ODYSSEUS_SKIP_ADMIN_PROMPT=1 on a TTY still persists .initial_admin_password
    tty_dir = tmp_path / "tty_skip"
    tty_dir.mkdir()
    monkeypatch.setattr(mod, "AUTH_FILE", str(tty_dir / "auth.json"))
    monkeypatch.setattr(mod.sys.stdin, "isatty", lambda: True)
    assert mod.create_default_admin() == "created"
    assert (tty_dir / ".initial_admin_password").exists()
    tty_pw = (tty_dir / ".initial_admin_password").read_text(encoding="utf-8").strip()
    assert AuthManager(auth_path=str(tty_dir / "auth.json")).verify_password("admin", tty_pw) is True

    # 5. Explicit ODYSSEUS_ADMIN_PASSWORD preserves configured credential without writing .initial_admin_password
    #    and clears any stale orphaned .initial_admin_password
    env_dir = tmp_path / "explicit_env"
    env_dir.mkdir()
    stale_pw = env_dir / ".initial_admin_password"
    stale_pw.write_text("stale\n", encoding="utf-8")
    monkeypatch.setattr(mod, "AUTH_FILE", str(env_dir / "auth.json"))
    monkeypatch.setenv("ODYSSEUS_ADMIN_PASSWORD", "ExplicitStrongPass!2026")
    assert mod.create_default_admin() == "created"
    assert not stale_pw.exists()
    auth_json = json.loads((env_dir / "auth.json").read_text(encoding="utf-8"))
    assert bcrypt.checkpw(b"ExplicitStrongPass!2026", auth_json["users"]["admin"]["password_hash"].encode())

    # 6. setup.py:main() exits non-zero (1) when admin creation fails
    fail_main_dir = tmp_path / "fail_main"
    fail_main_dir.mkdir()
    monkeypatch.setattr(mod, "BASE_DIR", str(fail_main_dir))
    monkeypatch.setattr(mod, "AUTH_FILE", str(fail_main_dir / "auth.json"))
    monkeypatch.setattr(mod, "check_arch", lambda: None)
    monkeypatch.setattr(mod, "create_dirs", lambda: None)
    monkeypatch.setattr(mod, "create_env", lambda: None)
    monkeypatch.setattr(mod, "check_deps", lambda: None)
    monkeypatch.setattr(mod, "init_database", lambda: None)
    monkeypatch.setenv("ODYSSEUS_ADMIN_PASSWORD", "short")
    with pytest.raises(SystemExit) as main_exc:
        mod.main()
    assert main_exc.value.code == 1
    assert not (fail_main_dir / "auth.json").exists()


