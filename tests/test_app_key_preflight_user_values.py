"""User-supplied text must never become startup-blocking pseudo-ciphertext.

`secret_storage.encrypt()` used to pass through any value starting with the
`enc:` marker, so a password typed as `enc:...` was stored verbatim. The
startup key preflight decrypts stored ciphertext, so such a value would refuse
every later start. These tests drive the real CalDAV settings route as a
non-admin account and check the preflight contract that remains: a missing or
wrong key still blocks startup, while values that merely carry the marker, or
that fail beside ciphertext the active key verifies, are preserved and reported.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

import core.database as cdb
import routes.calendar_routes as cr
import routes.prefs_routes as prefs_routes
from src import caldav_sync, secret_storage
from src.secret_storage import SecretDecryptionError, SecretStorageError

REPO_ROOT = Path(__file__).resolve().parents[1]


def _encrypt_with(key: bytes, plaintext: str) -> str:
    return "enc:" + Fernet(key).encrypt(plaintext.encode("utf-8")).decode("ascii")


@pytest.fixture
def active_key(tmp_path, monkeypatch):
    key = Fernet.generate_key()
    key_path = tmp_path / ".app_key"
    key_path.write_bytes(key)
    os.chmod(key_path, 0o600)
    monkeypatch.setattr(secret_storage, "_KEY_PATH", key_path)
    secret_storage.reset_cached_key()
    yield SimpleNamespace(key=key, path=key_path)
    secret_storage.reset_cached_key()


@pytest.fixture
def probe_engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'probe.db'}", poolclass=NullPool)
    yield eng
    eng.dispose()


def _caldav_save_endpoint(prefs_file, monkeypatch):
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))
    monkeypatch.setattr(
        cr, "_require_user", lambda request: request.state.current_user
    )
    monkeypatch.setattr(caldav_sync, "validate_caldav_url", lambda url: url.strip())
    router = cr.setup_calendar_routes()
    return next(
        route.endpoint
        for route in router.routes
        if route.path == "/api/calendar/config" and "POST" in route.methods
    )


def _request(body, user):
    async def read_json():
        return body

    return SimpleNamespace(json=read_json, headers={}, state=SimpleNamespace(current_user=user))


def test_non_admin_marker_password_is_encrypted_and_cannot_block_startup(
    tmp_path, monkeypatch, active_key, probe_engine
):
    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(json.dumps({"_users": {}}), encoding="utf-8")
    save_config = _caldav_save_endpoint(prefs_file, monkeypatch)
    submitted = "enc:typed-by-a-regular-user"

    asyncio.run(
        save_config(
            _request(
                {"url": "https://cal.example.test/dav", "username": "mallory", "password": submitted},
                "mallory",
            )
        )
    )

    stored = json.loads(prefs_file.read_text(encoding="utf-8"))["_users"]["mallory"]
    stored_password = stored["caldav_accounts"][0]["password"]
    assert stored_password != submitted, "user text was stored verbatim as pseudo-ciphertext"
    assert secret_storage.decrypt_strict(stored_password) == submitted

    # The next startup's key preflight accepts the stored value.
    cdb._preflight_app_key_for_encrypted_rows(probe_engine, file_paths={"prefs": prefs_file})


def test_encrypt_passes_through_only_active_ciphertext(active_key):
    genuine = secret_storage.encrypt("provider-secret")
    assert secret_storage.encrypt(genuine) == genuine

    for marker_text in ("enc:", "enc:abc", "enc:" + "A" * 120, _encrypt_with(Fernet.generate_key(), "x")):
        wrapped = secret_storage.encrypt(marker_text)
        assert wrapped != marker_text
        assert secret_storage.decrypt_strict(wrapped) == marker_text


def test_preflight_ignores_marker_text_that_is_not_ciphertext(tmp_path, active_key, probe_engine, caplog):
    prefs_file = tmp_path / "user_prefs.json"
    genuine = _encrypt_with(active_key.key, "calendar-secret")
    prefs_file.write_text(
        json.dumps(
            {
                "_users": {
                    "legacy": {"caldav_accounts": [{"password": "enc:legacy-plaintext-password"}]},
                    "alice": {"caldav_accounts": [{"password": genuine}]},
                }
            }
        ),
        encoding="utf-8",
    )
    before = prefs_file.read_bytes()

    with caplog.at_level(logging.WARNING, logger=cdb.__name__):
        cdb._preflight_app_key_for_encrypted_rows(probe_engine, file_paths={"prefs": prefs_file})
    assert "not ciphertext" in caplog.text
    assert "legacy-plaintext-password" not in caplog.text
    assert prefs_file.read_bytes() == before

    # Marker text alone is not evidence of a lost key: nothing to protect.
    only_marker = tmp_path / "marker_only.json"
    only_marker.write_text(
        json.dumps({"caldav_accounts": [{"password": "enc:legacy-plaintext-password"}]}),
        encoding="utf-8",
    )
    active_key.path.unlink()
    secret_storage.reset_cached_key()
    cdb._preflight_app_key_for_encrypted_rows(probe_engine, file_paths={"prefs": only_marker})
    assert not active_key.path.exists()

    # Genuine ciphertext with the key missing still refuses startup.
    with pytest.raises(SecretStorageError, match="prefs"):
        cdb._preflight_app_key_for_encrypted_rows(probe_engine, file_paths={"prefs": prefs_file})
    assert not active_key.path.exists()


def test_preflight_reports_but_keeps_undecryptable_value_when_key_is_verified(
    tmp_path, active_key, probe_engine, caplog
):
    foreign = _encrypt_with(Fernet.generate_key(), "foreign-secret")
    genuine = _encrypt_with(active_key.key, "calendar-secret")
    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(
        json.dumps(
            {
                "_users": {
                    "mallory": {"caldav_accounts": [{"password": foreign}]},
                    "alice": {"caldav_accounts": [{"password": genuine}]},
                }
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger=cdb.__name__):
        cdb._preflight_app_key_for_encrypted_rows(probe_engine, file_paths={"prefs": prefs_file})
    assert "do not decrypt" in caplog.text
    assert foreign not in caplog.text

    # When no stored ciphertext verifies the key, the key is treated as wrong.
    only_foreign = tmp_path / "foreign_only.json"
    only_foreign.write_text(json.dumps({"caldav_accounts": [{"password": foreign}]}), encoding="utf-8")
    with pytest.raises(SecretDecryptionError, match="prefs"):
        cdb._preflight_app_key_for_encrypted_rows(probe_engine, file_paths={"prefs": only_foreign})


def _init_db_subprocess(data_dir: Path, db_path: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "ODYSSEUS_DATA_DIR": str(data_dir),
        "DATABASE_URL": f"sqlite:///{db_path}",
    }
    return subprocess.run(
        [sys.executable, "-c", "import core.database"],
        env=env,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_upgrade_with_legacy_marker_password_starts_and_preserves_it(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    key = Fernet.generate_key()
    key_path = data_dir / ".app_key"
    key_path.write_bytes(key)
    os.chmod(key_path, 0o600)
    legacy = "enc:password-stored-verbatim-by-an-older-release"
    prefs = {"_users": {"bob": {"caldav_accounts": [{"id": "a1", "password": legacy}]}}}
    prefs_path = data_dir / "user_prefs.json"
    prefs_path.write_text(json.dumps(prefs), encoding="utf-8")

    result = _init_db_subprocess(data_dir, tmp_path / "app.db")

    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(prefs_path.read_text(encoding="utf-8")) == prefs
    assert key_path.read_bytes() == key
