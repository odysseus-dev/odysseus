"""Startup must refuse to run without `.app_key` when encrypted rows exist.

The encrypt migrations in `init_db()` call `secret_storage.encrypt()`, which
creates a fresh `.app_key` when none exists. If they run before the key-loss
check, a missing key is silently replaced by a throwaway one: the operator
never sees "restore your key", existing `enc:` values become unreadable, and
any plaintext encrypted during that boot is lost once the real key is back.

The end-to-end test runs `init_db()` in a subprocess, because the engine binds
to DATABASE_URL at import time (same approach as test_app_db_permissions.py).
"""

from __future__ import annotations

import os
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

import core.database as cdb
from src import secret_storage
from src.secret_storage import SecretDecryptionError, SecretStorageError

REPO_ROOT = Path(__file__).resolve().parents[1]
ENC_PREFIX = "enc:"


def _encrypt_with(key: bytes, plaintext: str) -> str:
    return ENC_PREFIX + Fernet(key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def _init_db_subprocess(tmp_path: Path) -> subprocess.CompletedProcess:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "ODYSSEUS_DATA_DIR": str(data_dir),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
    }
    return subprocess.run(
        [sys.executable, "-c", "import core.database"],
        env=env,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_missing_key_with_encrypted_email_password_aborts_before_any_key_is_generated(tmp_path):
    # First boot builds the schema under the original key.
    key_path = tmp_path / "data" / ".app_key"
    key_path.parent.mkdir()
    original_key = Fernet.generate_key()
    key_path.write_bytes(original_key)
    os.chmod(key_path, 0o600)
    first = _init_db_subprocess(tmp_path)
    assert first.returncode == 0, first.stderr[-2000:]

    db_path = tmp_path / "app.db"
    encrypted_pw = _encrypt_with(original_key, "imap-secret-123")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO email_accounts "
            "(id, owner, name, is_default, enabled, imap_password, created_at, updated_at) "
            "VALUES ('acct-1', 'alice', 'Work', 1, 1, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (encrypted_pw,),
        )
        # A legacy plaintext provider key that an encrypt migration would pick up.
        conn.execute(
            "INSERT INTO model_endpoints (id, name, base_url, api_key, created_at, updated_at) "
            "VALUES ('ep-1', 'Provider', 'https://api.example/v1', 'sk-plaintext-legacy', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.commit()
    finally:
        conn.close()

    key_path.unlink()
    second = _init_db_subprocess(tmp_path)

    assert second.returncode != 0, "startup succeeded with a missing key and encrypted rows"
    assert "email_accounts.imap_password" in second.stderr
    assert "restore the original key file" in second.stderr
    assert not key_path.exists(), "a throwaway .app_key was generated"

    conn = sqlite3.connect(db_path)
    try:
        api_key = conn.execute("SELECT api_key FROM model_endpoints WHERE id = 'ep-1'").fetchone()[0]
        imap_pw = conn.execute("SELECT imap_password FROM email_accounts WHERE id = 'acct-1'").fetchone()[0]
    finally:
        conn.close()
    # Nothing was encrypted under a key the operator will throw away.
    assert api_key == "sk-plaintext-legacy"
    assert imap_pw == encrypted_pw

    # Restoring the original key lets startup proceed and keeps the data readable.
    key_path.write_bytes(original_key)
    os.chmod(key_path, 0o600)
    third = _init_db_subprocess(tmp_path)
    assert third.returncode == 0, third.stderr[-2000:]
    conn = sqlite3.connect(db_path)
    try:
        api_key = conn.execute("SELECT api_key FROM model_endpoints WHERE id = 'ep-1'").fetchone()[0]
    finally:
        conn.close()
    assert Fernet(original_key).decrypt(api_key[len(ENC_PREFIX):].encode()).decode() == "sk-plaintext-legacy"


def test_encrypted_column_list_covers_every_enc_column():
    columns = set(cdb._encrypted_columns())
    assert {
        ("sessions", "headers"),
        ("model_endpoints", "api_key"),
        ("provider_auth_sessions", "access_token"),
        ("provider_auth_sessions", "refresh_token"),
        ("mcp_servers", "oauth_tokens"),
        ("signatures", "data_png"),
        ("signatures", "svg"),
        ("email_accounts", "imap_password"),
        ("email_accounts", "smtp_password"),
        ("email_accounts", "oauth_access_token"),
        ("email_accounts", "oauth_refresh_token"),
    } <= columns


@pytest.mark.parametrize("table,column", sorted(cdb._encrypted_columns()))
def test_preflight_flags_enc_value_in_each_column(tmp_path, monkeypatch, table, column):
    monkeypatch.setattr(secret_storage, "_KEY_PATH", tmp_path / ".app_key")
    secret_storage.reset_cached_key()
    original_key = Fernet.generate_key()
    eng = create_engine(f"sqlite:///{tmp_path / 'probe.db'}", poolclass=NullPool)
    with eng.begin() as conn:
        conn.execute(text(f'CREATE TABLE "{table}" (id TEXT, "{column}" TEXT)'))
        # Recovery-only column never accepts unencrypted content.
        empty_value = None if column == "headers_quarantine" else "plain"
        conn.execute(text(f'INSERT INTO "{table}" VALUES (\'r1\', :v)'), {"v": empty_value})

    # Plaintext only: nothing to protect, the migrations may create the key.
    cdb._preflight_app_key_for_encrypted_rows(eng, file_paths={})

    with eng.begin() as conn:
        conn.execute(
            text(f'INSERT INTO "{table}" VALUES (\'r2\', :v)'),
            {"v": _encrypt_with(original_key, json.dumps({
                "__odysseus_session_headers_quarantine_v1__": {
                    "reason": "fixture", "original": "fixture"
                }
            }) if column == "headers_quarantine" else "stored-secret")},
        )
    with pytest.raises(SecretStorageError, match=f"{table}.{column}"):
        cdb._preflight_app_key_for_encrypted_rows(eng, file_paths={})
    assert not (tmp_path / ".app_key").exists()

    # A present but incorrect key still blocks before migrations can write.
    wrong_key = Fernet.generate_key()
    (tmp_path / ".app_key").write_bytes(wrong_key)
    with pytest.raises(SecretDecryptionError, match=f"{table}.{column}"):
        cdb._preflight_app_key_for_encrypted_rows(eng, file_paths={})

    (tmp_path / ".app_key").write_bytes(original_key)
    secret_storage.reset_cached_key()
    cdb._preflight_app_key_for_encrypted_rows(eng, file_paths={})


@pytest.mark.parametrize(
    ("store", "document"),
    [
        ("vault", {"session": None}),
        ("settings", {"carddav_password": None}),
        ("integrations", [{"id": "i1", "api_key": None}]),
        ("embedding", {"api_key": None}),
        ("cookbook", {"env": {"hfToken": None}}),
        ("prefs", {"_users": {"alice": {"caldav_accounts": [{"password": None}]}}}),
        ("prefs", {"caldav": {"password": None}}),
    ],
)
def test_preflight_covers_file_backed_app_key_consumers(tmp_path, monkeypatch, store, document):
    original_key = Fernet.generate_key()
    ciphertext = _encrypt_with(original_key, f"{store}-secret")

    def replace(value):
        if isinstance(value, dict):
            return {key: (ciphertext if item is None else replace(item)) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        return value

    path = tmp_path / f"{store}.json"
    path.write_text(json.dumps(replace(document)), encoding="utf-8")
    key_path = tmp_path / ".app_key"
    monkeypatch.setattr(secret_storage, "_KEY_PATH", key_path)
    secret_storage.reset_cached_key()
    eng = create_engine(f"sqlite:///{tmp_path / 'files.db'}", poolclass=NullPool)

    with pytest.raises(SecretStorageError, match=store):
        cdb._preflight_app_key_for_encrypted_rows(eng, file_paths={store: path})
    assert not key_path.exists()

    key_path.write_bytes(Fernet.generate_key())
    secret_storage.reset_cached_key()
    with pytest.raises(SecretDecryptionError, match=store):
        cdb._preflight_app_key_for_encrypted_rows(eng, file_paths={store: path})

    key_path.write_bytes(original_key)
    secret_storage.reset_cached_key()
    cdb._preflight_app_key_for_encrypted_rows(eng, file_paths={store: path})
