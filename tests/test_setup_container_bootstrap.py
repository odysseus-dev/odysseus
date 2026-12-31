"""Integration tests for S1-IC1 strict container bootstrap (setup.setup_container + container_setup)."""

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _prepare_setup_env(tmp_path: Path, monkeypatch, setup_mod):
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    auth_path = data_dir / "auth.json"
    env_path = tmp_path / ".env"
    env_path.write_text("# test env\n", encoding="utf-8")

    monkeypatch.setattr(setup_mod, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(setup_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(setup_mod, "AUTH_FILE", str(auth_path))
    monkeypatch.setattr(setup_mod, "DIRS", [str(data_dir), str(tmp_path / "logs")])
    monkeypatch.setattr(setup_mod, "init_database", lambda: None)
    monkeypatch.delenv("APP_BIND", raising=False)
    monkeypatch.delenv("ODYSSEUS_ADMIN_USER", raising=False)
    monkeypatch.delenv("ODYSSEUS_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ODYSSEUS_SKIP_ADMIN_PROMPT", raising=False)
    return data_dir, auth_path


def test_setup_container_fresh_boot_generates_0600_credential_and_consumes_on_login(tmp_path, monkeypatch, capsys):
    from core.auth import AuthManager

    setup_mod = _load_module("setup_ic1_fresh", Path("setup.py"))
    data_dir, auth_path = _prepare_setup_env(tmp_path, monkeypatch, setup_mod)
    pw_path = data_dir / ".initial_admin_password"

    # Fresh boot without ODYSSEUS_ADMIN_PASSWORD generates a retrievable 0600 credential
    assert setup_mod.setup_container() == 0
    captured = capsys.readouterr()

    assert auth_path.is_file()
    assert pw_path.is_file()
    assert stat.S_IMODE(auth_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(pw_path.stat().st_mode) == 0o600

    generated = pw_path.read_text(encoding="utf-8").strip()
    assert len(generated) >= 16
    if generated in captured.out or generated in captured.err:
        pytest.fail("Generated credential appeared in bootstrap output", pytrace=False)

    # Restart preserves existing auth state without rotating or recreating password
    orig_auth = auth_path.read_bytes()
    assert setup_mod.setup_container() == 0
    assert auth_path.read_bytes() == orig_auth

    # First admin login (verify_password + create_session_trusted) consumes and removes .initial_admin_password
    mgr = AuthManager(auth_path=str(auth_path))
    if not mgr.verify_password("admin", generated):
        pytest.fail("Generated bootstrap credential was rejected", pytrace=False)
    assert mgr.create_session_trusted("admin") is not None
    assert not pw_path.exists()


def test_setup_container_honors_preseeded_password_and_clears_stale_orphan(tmp_path, monkeypatch):
    from core.auth import AuthManager

    setup_mod = _load_module("setup_ic1_preseeded", Path("setup.py"))
    data_dir, auth_path = _prepare_setup_env(tmp_path, monkeypatch, setup_mod)
    pw_path = data_dir / ".initial_admin_password"
    pw_path.write_text("stale-orphan-pass\n", encoding="utf-8")

    monkeypatch.setenv("ODYSSEUS_ADMIN_USER", "OpsAdmin")
    monkeypatch.setenv("ODYSSEUS_ADMIN_PASSWORD", "PreseededStrongPass!2026")

    assert setup_mod.setup_container() == 0
    assert auth_path.is_file()
    assert not pw_path.exists()

    mgr = AuthManager(auth_path=str(auth_path))
    assert mgr.verify_password("opsadmin", "PreseededStrongPass!2026") is True


def test_setup_container_failed_write_rollback_and_recovery(tmp_path, monkeypatch):
    import core.atomic_io as atomic_io
    from core.auth import AuthManager

    setup_mod = _load_module("setup_ic1_rollback", Path("setup.py"))
    data_dir, auth_path = _prepare_setup_env(tmp_path, monkeypatch, setup_mod)
    pw_path = data_dir / ".initial_admin_password"

    real_write_json = atomic_io.atomic_write_json

    def fail_auth_write(*args, **kwargs):
        assert pw_path.is_file(), "credential file must be durably written before auth.json"
        raise OSError("simulated ENOSPC")

    monkeypatch.setattr(atomic_io, "atomic_write_json", fail_auth_write)
    assert setup_mod.setup_container() == 1
    assert not auth_path.exists()
    assert not pw_path.exists()

    # Recovery after transient storage failure succeeds cleanly
    monkeypatch.setattr(atomic_io, "atomic_write_json", real_write_json)
    assert setup_mod.setup_container() == 0
    assert auth_path.is_file() and pw_path.is_file()
    recovered = pw_path.read_text(encoding="utf-8").strip()
    mgr = AuthManager(auth_path=str(auth_path))
    if not mgr.verify_password("admin", recovered):
        pytest.fail("Recovered bootstrap credential was rejected", pytrace=False)


def test_setup_container_refuses_root_symlinks_db_failure_and_unwritable_auth(tmp_path, monkeypatch):
    setup_mod = _load_module("setup_ic1_negatives", Path("setup.py"))
    data_dir, auth_path = _prepare_setup_env(tmp_path, monkeypatch, setup_mod)
    pw_path = data_dir / ".initial_admin_password"
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-touch", encoding="utf-8")

    # 1. Root UID/GID refused
    if hasattr(os, "getuid"):
        monkeypatch.setattr(os, "getuid", lambda: 0)
        assert setup_mod.setup_container() == 1
        monkeypatch.undo()
        data_dir, auth_path = _prepare_setup_env(tmp_path, monkeypatch, setup_mod)

    # 2. Symlink at .initial_admin_password refused
    pw_path.symlink_to(victim)
    assert setup_mod.setup_container() == 1
    assert victim.read_text(encoding="utf-8") == "do-not-touch"
    assert not auth_path.exists()
    pw_path.unlink()

    # 3. Symlink at auth.json refused
    auth_path.symlink_to(victim)
    assert setup_mod.setup_container() == 1
    assert victim.read_text(encoding="utf-8") == "do-not-touch"
    auth_path.unlink()

    # 4. Unwritable existing auth.json refused
    auth_path.write_text(json.dumps({"users": {}}), encoding="utf-8")
    auth_path.chmod(0o400)
    try:
        if os.geteuid() != 0:
            assert setup_mod.setup_container() == 1
    finally:
        auth_path.chmod(0o600)
        auth_path.unlink()

    # 5. Database initialization failure fails closed
    def boom_db():
        raise RuntimeError("db connection refused")

    monkeypatch.setattr(setup_mod, "init_database", boom_db)
    assert setup_mod.setup_container() == 1
    assert not auth_path.exists()
    assert not pw_path.exists()


def test_container_setup_entrypoint_invokes_setup_container_without_preseeded_password(tmp_path, monkeypatch):
    container_setup = _load_module("container_setup_ic1", Path("docker/container_setup.py"))
    for rel in ("data", "logs", ".ssh", ".local", ".cache", ".npm", "bin", ".config", "llama.cpp", "services/cache/search"):
        (tmp_path / rel).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(container_setup, "APP", tmp_path)
    monkeypatch.delenv("ODYSSEUS_ADMIN_PASSWORD", raising=False)

    called = []

    class FakeSetup:
        @staticmethod
        def setup_container():
            called.append(os.environ.get("ODYSSEUS_SKIP_ADMIN_PROMPT"))
            return 0

    monkeypatch.setitem(sys.modules, "setup", FakeSetup)
    container_setup.main()
    assert called == ["1"]

    class FailingSetup:
        @staticmethod
        def setup_container():
            return 1

    monkeypatch.setitem(sys.modules, "setup", FailingSetup)
    with pytest.raises(container_setup.StartupError):
        container_setup.main()


def test_dockerfile_normalizes_app_source_read_permissions_for_non_root():
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "chmod -R a+rX /app" in dockerfile


@pytest.mark.parametrize("bind", ["127.0.0.1", "localhost", "[::1]"])
def test_loopback_container_leaves_the_first_account_to_the_browser(tmp_path, monkeypatch, bind):
    from core.auth import AuthManager

    setup_mod = _load_module("setup_browser_first", Path("setup.py"))
    data_dir, auth_path = _prepare_setup_env(tmp_path, monkeypatch, setup_mod)
    monkeypatch.setenv("APP_BIND", bind)

    assert setup_mod.setup_container() == 0
    assert not auth_path.exists()
    assert not (data_dir / ".initial_admin_password").exists()

    mgr = AuthManager(auth_path=str(auth_path))
    assert not mgr.is_configured
    assert mgr.setup("captain", "a-long-password")
    created = auth_path.read_bytes()
    assert setup_mod.setup_container() == 0
    assert auth_path.read_bytes() == created


@pytest.mark.parametrize("bind, password", [("0.0.0.0", ""), ("192.168.1.20", ""), ("", ""), ("127.0.0.1", "chosen-password")])
def test_reachable_or_preseeded_container_still_creates_the_admin(tmp_path, monkeypatch, bind, password):
    setup_mod = _load_module("setup_startup_admin", Path("setup.py"))
    data_dir, auth_path = _prepare_setup_env(tmp_path, monkeypatch, setup_mod)
    monkeypatch.setenv("APP_BIND", bind)
    monkeypatch.setenv("ODYSSEUS_ADMIN_PASSWORD", password)

    assert setup_mod.setup_container() == 0
    assert auth_path.is_file()
    assert (data_dir / ".initial_admin_password").exists() is (not password)


@pytest.mark.parametrize("bind, in_browser", [("127.0.0.1", True), ("0.0.0.0", False)])
def test_native_setup_leaves_the_first_account_to_the_browser_on_loopback(tmp_path, monkeypatch, capsys, bind, in_browser):
    setup_mod = _load_module("setup_native_browser_first", Path("setup.py"))
    _prepare_setup_env(tmp_path, monkeypatch, setup_mod)
    monkeypatch.setenv("APP_BIND", bind)
    for step in ("check_arch", "create_dirs", "create_env", "check_deps", "init_database"):
        monkeypatch.setattr(setup_mod, step, lambda: None)
    calls = []
    monkeypatch.setattr(setup_mod, "create_default_admin", lambda: calls.append(1) or "created")

    setup_mod.main()

    assert calls == ([] if in_browser else [1])
    assert ("open Odysseus in your browser" in capsys.readouterr().out) is in_browser


def test_native_launchers_tell_setup_which_address_they_use():
    assert "$env:APP_BIND = $BindHost" in Path("launch-windows.ps1").read_text(encoding="utf-8")
    assert 'APP_BIND="$HOST"' in Path("start-macos.sh").read_text(encoding="utf-8")
