"""S1: distinguish empty optional secret stores from unknown persistent state."""

import os

import pytest
from sqlalchemy import create_engine

from core import database as cdb
from src import secret_storage


STORES = ("vault", "settings", "integrations", "embedding", "cookbook", "prefs")


@pytest.fixture
def preflight(tmp_path, monkeypatch):
    key_path = tmp_path / ".app_key"
    monkeypatch.setattr(secret_storage, "_KEY_PATH", key_path)
    monkeypatch.setattr(secret_storage, "_key_bytes", None)
    monkeypatch.setattr(secret_storage, "_fernet", None)
    engine = create_engine(f"sqlite:///{tmp_path / 'probe.db'}")
    try:
        yield engine, key_path
    finally:
        engine.dispose()


@pytest.mark.parametrize("store", STORES)
def test_empty_optional_store_is_non_secret_and_preserved(preflight, tmp_path, store):
    engine, key_path = preflight
    path = tmp_path / f"{store}.json"
    path.touch()
    cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={store: path})
    assert path.read_bytes() == b""
    assert not key_path.exists()


@pytest.mark.parametrize("store", STORES)
def test_dangling_symlink_is_not_a_missing_store(preflight, tmp_path, store):
    engine, key_path = preflight
    path = tmp_path / f"{store}.json"
    try:
        path.symlink_to(tmp_path / "missing-target")
    except (NotImplementedError, OSError):
        pytest.skip("symlink creation unavailable")
    with pytest.raises(secret_storage.SecretStorageError, match=store):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={store: path})
    assert path.is_symlink()
    assert not key_path.exists()


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("payload", [b'{"truncated":', b'null', b'\xff'])
def test_unknown_store_state_blocks_without_writes(preflight, tmp_path, store, payload):
    engine, key_path = preflight
    path = tmp_path / f"{store}.json"
    path.write_bytes(payload)
    with pytest.raises(secret_storage.SecretStorageError, match=store):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={store: path})
    assert path.read_bytes() == payload
    assert not key_path.exists()


@pytest.mark.parametrize("store,payload", [
    ("integrations", b'[{"api_key": ["enc:unknown"]}]'),
    ("prefs", b'{"_users": ["enc:unknown"]}'),
    ("prefs", b'{"caldav_accounts": {"password": "enc:unknown"}}'),
    ("cookbook", b'{"env": ["enc:unknown"]}'),
])
def test_non_ciphertext_marker_in_user_controlled_shape_does_not_block(
    preflight, tmp_path, store, payload
):
    # Generic preferences can contain arbitrary user-provided JSON. Do not
    # expand a format check into a startup denial for marker-like text.
    engine, key_path = preflight
    path = tmp_path / f"{store}.json"
    path.write_bytes(payload)
    cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={store: path})
    assert path.read_bytes() == payload
    assert not key_path.exists()


def test_duplicate_json_keys_are_not_treated_as_known_state(preflight, tmp_path):
    engine, key_path = preflight
    path = tmp_path / "settings.json"
    payload = b'{"carddav_password":"enc:unknown","carddav_password":null}'
    path.write_bytes(payload)
    with pytest.raises(secret_storage.SecretStorageError, match="settings"):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={"settings": path})
    assert path.read_bytes() == payload
    assert not key_path.exists()


def test_regular_symlink_target_is_preserved(preflight, tmp_path):
    engine, key_path = preflight
    target = tmp_path / "actual.json"
    target.write_bytes(b'{}')
    path = tmp_path / "settings.json"
    try:
        path.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("symlink creation unavailable")
    with pytest.raises(secret_storage.SecretStorageError, match="settings"):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={"settings": path})
    assert path.is_symlink()
    assert target.read_bytes() == b'{}'
    assert not key_path.exists()


def test_directory_is_rejected(preflight, tmp_path):
    engine, key_path = preflight
    path = tmp_path / "settings.json"
    path.mkdir()
    with pytest.raises(secret_storage.SecretStorageError, match="settings"):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={"settings": path})
    assert path.is_dir()
    assert not key_path.exists()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="unprivileged POSIX permissions fixture")
def test_unreadable_store_is_not_absent(preflight, tmp_path):
    engine, key_path = preflight
    path = tmp_path / "settings.json"
    path.write_bytes(b'{}')
    path.chmod(0)
    try:
        with pytest.raises(secret_storage.SecretStorageError, match="settings"):
            cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={"settings": path})
    finally:
        path.chmod(0o600)
    assert path.read_bytes() == b'{}'
    assert not key_path.exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX filesystem fixture")
def test_nonregular_key_is_rejected_without_blocking(preflight, tmp_path):
    engine, key_path = preflight
    os.mkfifo(key_path)
    with pytest.raises(secret_storage.SecretStorageError, match="regular file"):
        secret_storage.get_app_key_bytes()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX filesystem fixture")
def test_fifo_is_rejected_without_opening(preflight, tmp_path):
    engine, key_path = preflight
    path = tmp_path / "settings.json"
    os.mkfifo(path)
    with pytest.raises(secret_storage.SecretStorageError, match="settings"):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={"settings": path})
    assert not key_path.exists()
