"""Regression coverage for optional credential-store boundaries."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine

from core import database as cdb
from src import secret_storage


@pytest.fixture
def isolated_key(tmp_path, monkeypatch):
    path = tmp_path / ".app_key"
    monkeypatch.setattr(secret_storage, "_KEY_PATH", path)
    monkeypatch.setattr(secret_storage, "_key_bytes", None)
    monkeypatch.setattr(secret_storage, "_fernet", None)
    return path


def test_generic_preferences_reject_reserved_credential_namespace(tmp_path, monkeypatch, isolated_key):
    from routes import prefs_routes as prefs

    path = tmp_path / "prefs.json"
    original = {"_users": {"alice": {"theme": "dark"}}}
    path.write_text(json.dumps(original))
    monkeypatch.setattr(prefs, "PREFS_FILE", str(path))
    monkeypatch.setattr(prefs, "get_current_user", lambda request: "alice")
    routes = prefs.setup_prefs_routes().routes
    put = next(r.endpoint for r in routes if "PUT" in r.methods)
    patch = next(r.endpoint for r in routes if "PATCH" in r.methods)
    request = SimpleNamespace()
    foreign = "enc:" + Fernet(Fernet.generate_key()).encrypt(b"synthetic").decode()
    for key in ("_users", "caldav", "caldav_accounts"):
        payload = {"password": [foreign]}
        with pytest.raises(HTTPException) as exc:
            asyncio.run(put(request, key, {"value": payload}))
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            asyncio.run(patch(request, {"values": {key: payload, "theme": "light"}}))
        assert exc.value.status_code == 400
    assert json.loads(path.read_text()) == original
    assert not isolated_key.exists()


def test_arbitrary_preference_json_is_not_a_credential_namespace(tmp_path, monkeypatch, isolated_key):
    from routes import prefs_routes as prefs

    path = tmp_path / "prefs.json"
    monkeypatch.setattr(prefs, "PREFS_FILE", str(path))
    monkeypatch.setattr(prefs, "get_current_user", lambda request: "alice")
    put = next(r.endpoint for r in prefs.setup_prefs_routes().routes if "PUT" in r.methods)
    value = {"caldav_accounts": [{"password": "enc:" + Fernet(Fernet.generate_key()).encrypt(b"fixture").decode()}]}
    asyncio.run(put(SimpleNamespace(), "custom_ui_state", {"value": value}))
    engine = create_engine("sqlite:///:memory:")
    try:
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={"prefs": path})
    finally:
        engine.dispose()
    assert not isolated_key.exists()
    assert prefs._load_for_user("alice")["custom_ui_state"] == value


@pytest.mark.parametrize("store,make_document", [
    ("vault", lambda token: {"session": [token]}),
    ("settings", lambda token: {"carddav_password": {"legacy": token}}),
    ("integrations", lambda token: [{"api_key": [token]}]),
    ("embedding", lambda token: {"api_key": {"value": token}}),
    ("cookbook", lambda token: {"env": [{"hfToken": token}]}),
    ("prefs", lambda token: {"_users": {"alice": {"caldav_accounts": {"password": token}}}}),
])
def test_malformed_reserved_subtree_does_not_hide_ciphertext(
    tmp_path, isolated_key, store, make_document
):
    key = Fernet.generate_key()
    token = "enc:" + Fernet(key).encrypt(b"fixture").decode()
    path = tmp_path / "store.json"
    path.write_text(json.dumps(make_document(token)))
    original = path.read_bytes()
    engine = create_engine("sqlite:///:memory:")
    try:
        with pytest.raises(secret_storage.SecretStorageError):
            cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={store: path})
        assert not isolated_key.exists()
        assert path.read_bytes() == original
        isolated_key.write_bytes(Fernet.generate_key())
        secret_storage.reset_cached_key()
        with pytest.raises(secret_storage.SecretStorageError):
            cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={store: path})
        assert path.read_bytes() == original
        isolated_key.write_bytes(key)
        secret_storage.reset_cached_key()
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={store: path})
        assert path.read_bytes() == original
    finally:
        engine.dispose()


def test_empty_loaders_do_not_destroy_or_rewrite_placeholders(tmp_path, monkeypatch, isolated_key):
    from routes.contacts import contacts_routes as contacts
    from routes.email import email_helpers
    from routes import embedding_routes, prefs_routes, cookbook_helpers
    from routes.vault import vault_routes
    from src import integrations, settings
    from src.tools import vault

    path = tmp_path / "store.json"
    path.write_bytes(b" \n\t")
    monkeypatch.setattr(contacts, "SETTINGS_FILE", path)
    monkeypatch.setattr(email_helpers, "SETTINGS_FILE", path)
    monkeypatch.setattr(embedding_routes, "_ENDPOINT_FILE", str(path))
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(path))
    monkeypatch.setattr(vault_routes, "VAULT_FILE", path)
    monkeypatch.setattr(vault, "VAULT_FILE", str(path))
    monkeypatch.setattr(integrations, "DATA_FILE", str(path))
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(path))
    monkeypatch.setattr(settings, "_settings_cache", None)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("HUGGING_FACE_HUB_TOKEN", raising=False)
    assert contacts._load_settings() == {}
    assert email_helpers._load_settings() == {}
    assert embedding_routes._load_custom_endpoint() == {}
    assert prefs_routes._load() == {}
    assert vault_routes._load_config() == {}
    assert vault._load_vault_config() == {}
    assert integrations.load_integrations() == []
    assert settings.load_settings() == settings.DEFAULT_SETTINGS
    assert cookbook_helpers.load_stored_hf_token(state_path=path) == ""
    assert path.read_bytes() == b" \n\t"
    assert not isolated_key.exists()


@pytest.mark.parametrize("payload", [b'{"truncated":', b'null', b'{"a":1,"a":2}'])
def test_feature_writers_refuse_unknown_persistent_bytes(tmp_path, monkeypatch, isolated_key, payload):
    from routes.contacts import contacts_routes as contacts
    from routes.email import email_helpers
    from routes import embedding_routes, prefs_routes
    from routes.vault import vault_routes
    from src import settings

    path = tmp_path / "store.json"
    path.write_bytes(payload)
    monkeypatch.setattr(contacts, "SETTINGS_FILE", path)
    monkeypatch.setattr(email_helpers, "SETTINGS_FILE", path)
    monkeypatch.setattr(embedding_routes, "_ENDPOINT_FILE", str(path))
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(path))
    monkeypatch.setattr(vault_routes, "VAULT_FILE", path)
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(path))
    for fn in (
        lambda: contacts._save_settings({}),
        lambda: email_helpers._save_settings({}),
        lambda: embedding_routes._save_custom_endpoint({}),
        lambda: prefs_routes._update_for_user("alice", {"theme": "dark"}),
        lambda: vault_routes._save_config({}),
        lambda: settings.save_settings({}),
    ):
        with pytest.raises(ValueError):
            fn()
        assert path.read_bytes() == payload
    assert not isolated_key.exists()


def test_malformed_caldav_shape_is_feature_local_and_preserved(tmp_path, monkeypatch):
    from routes import prefs_routes as prefs
    from src import caldav_sync

    path = tmp_path / "prefs.json"
    malformed = {"password": ["enc:marker"]}
    path.write_text(json.dumps({"_users": {
        "alice": {"caldav_accounts": malformed},
        "bob": {"theme": "light"},
    }}))
    monkeypatch.setattr(prefs, "PREFS_FILE", str(path))
    with pytest.raises(ValueError):
        caldav_sync._load_caldav_accounts("alice")
    prefs._update_for_user("bob", {"theme": "dark"})
    assert prefs._load_for_user("alice")["caldav_accounts"] == malformed
    assert prefs._load_for_user("bob")["theme"] == "dark"


def test_vault_readers_do_not_follow_symlink(tmp_path, monkeypatch, isolated_key):
    from routes.vault import vault_routes
    from src.tools import vault

    target = tmp_path / "other.json"
    target.write_text(json.dumps({"session": "synthetic"}))
    path = tmp_path / "vault.json"
    try:
        path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink unavailable")
    monkeypatch.setattr(vault_routes, "VAULT_FILE", path)
    monkeypatch.setattr(vault, "VAULT_FILE", str(path))
    for fn in (vault_routes._load_config, vault._load_vault_config):
        with pytest.raises(ValueError):
            fn()
    assert target.read_text() == json.dumps({"session": "synthetic"})
    assert not isolated_key.exists()


def test_integration_legacy_migration_preserves_foreign_ciphertext(tmp_path, monkeypatch, isolated_key):
    from src import integrations

    key = Fernet.generate_key()
    isolated_key.write_bytes(key)
    foreign = "enc:" + Fernet(Fernet.generate_key()).encrypt(b"foreign fixture").decode()
    path = tmp_path / "integrations.json"
    path.write_text(json.dumps([
        {"id": "plain", "api_key": "legacy fixture"},
        {"id": "foreign", "api_key": foreign},
    ]))
    monkeypatch.setattr(integrations, "DATA_FILE", str(path))
    before = path.read_bytes()
    with pytest.raises(secret_storage.SecretDecryptionError):
        integrations.load_integrations()
    assert path.read_bytes() == before
