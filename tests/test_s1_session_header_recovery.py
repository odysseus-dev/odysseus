"""Private S1 regression coverage for encrypted session-header migration."""

import json

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text

from core import database as cdb
from core.session_header_migration import migrate_encrypt_session_headers
from src import secret_storage


@pytest.fixture
def header_store(tmp_path, monkeypatch):
    key_path = tmp_path / ".app_key"
    monkeypatch.setattr(secret_storage, "_KEY_PATH", key_path)
    monkeypatch.setattr(secret_storage, "_key_bytes", None)
    monkeypatch.setattr(secret_storage, "_fernet", None)
    key = Fernet.generate_key()
    key_path.write_bytes(key)
    engine = create_engine(f"sqlite:///{tmp_path / 'headers.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE sessions (id TEXT PRIMARY KEY, headers TEXT)"))
    try:
        yield engine, key_path, key
    finally:
        engine.dispose()


def _token(key, value):
    return "enc:" + Fernet(key).encrypt(json.dumps(value).encode()).decode()


def _insert(engine, rows):
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO sessions (id, headers) VALUES (:id, :headers)"),
                     [{"id": sid, "headers": raw} for sid, raw in rows])


def _rows(engine):
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT id, headers FROM sessions")).all())


@pytest.mark.parametrize("layers", [1, 2, 3])
def test_quoted_ciphertext_is_normalized_without_reencryption(header_store, layers):
    engine, _, key = header_store
    original = _token(key, {"X-Test": "fixture"})
    raw = original
    for _ in range(layers):
        raw = json.dumps(raw)
    _insert(engine, [("quoted", raw)])
    cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={})
    migrate_encrypt_session_headers(engine)
    assert _rows(engine)["quoted"] == original
    migrate_encrypt_session_headers(engine)
    assert _rows(engine)["quoted"] == original


@pytest.mark.parametrize("layers", [1, 2, 3])
@pytest.mark.parametrize("missing", [True, False])
def test_quoted_ciphertext_preflight_refuses_missing_or_wrong_key(
    header_store, layers, missing
):
    engine, key_path, _ = header_store
    raw = _token(Fernet.generate_key(), {"X-Test": "fixture"})
    for _ in range(layers):
        raw = json.dumps(raw)
    _insert(engine, [("a-plain", '{"X-Test":"legacy"}'), ("z-encrypted", raw)])
    before = _rows(engine)
    if missing:
        key_path.unlink()
    with pytest.raises(secret_storage.SecretStorageError):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={})
    assert _rows(engine) == before
    with pytest.raises(secret_storage.SecretStorageError):
        migrate_encrypt_session_headers(engine, batch_size=1)
    assert _rows(engine) == before
    assert key_path.exists() is not missing


def test_unsupported_wrapped_ciphertext_is_not_hidden_from_key_preflight(header_store):
    engine, key_path, key = header_store
    raw = _token(key, {"X-Test": "fixture"})
    for _ in range(4):
        raw = json.dumps(raw)
    _insert(engine, [("quoted", raw)])
    before = _rows(engine)
    key_path.unlink()
    with pytest.raises(secret_storage.SecretStorageError, match="wrapping depth"):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={})
    with pytest.raises(secret_storage.SecretStorageError, match="wrapping depth"):
        migrate_encrypt_session_headers(engine)
    assert _rows(engine) == before
    assert not key_path.exists()


def test_standalone_migration_does_not_write_before_wrong_key_failure(header_store):
    engine, _, _ = header_store
    raw = _token(Fernet.generate_key(), {"X-Test": "fixture"})
    _insert(engine, [("a-plain", '{"X-Test":"legacy"}'), ("z-encrypted", raw)])
    before = _rows(engine)
    with pytest.raises(secret_storage.SecretStorageError):
        migrate_encrypt_session_headers(engine, batch_size=1)
    assert _rows(engine) == before



def _quarantined_original(engine, sid):
    from sqlalchemy import inspect
    from core.session_header_migration import recover_quarantined_session_headers

    columns = {c["name"] for c in inspect(engine).get_columns("sessions")}
    column = "headers_quarantine" if "headers_quarantine" in columns else "headers"
    with engine.connect() as conn:
        raw = conn.execute(
            text(f"SELECT {column} FROM sessions WHERE id = :id"), {"id": sid}
        ).scalar_one()
    return recover_quarantined_session_headers(raw)


def test_quarantine_survives_normal_header_write_and_session_delete(header_store):
    from sqlalchemy.orm import sessionmaker

    engine, _, _ = header_store
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE sessions"))
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory.begin() as db:
        db.add(cdb.Session(id="legacy", name="Legacy", endpoint_url="https://example.test",
                           model="fixture", owner="alice", headers={}))
    original = '["fixture malformed legacy data"]'
    with engine.begin() as conn:
        conn.execute(text("UPDATE sessions SET headers = :raw WHERE id = 'legacy'"),
                     {"raw": original})
    migrate_encrypt_session_headers(engine)
    assert _quarantined_original(engine, "legacy") == original
    with factory.begin() as db:
        session = db.get(cdb.Session, "legacy")
        assert session.headers == {}
        session.headers = {"X-Test": "replacement"}
        session.name = "Renamed"
    with factory() as db:
        assert db.get(cdb.Session, "legacy").headers == {"X-Test": "replacement"}
    assert _quarantined_original(engine, "legacy") == original
    migrate_encrypt_session_headers(engine)
    assert _quarantined_original(engine, "legacy") == original
    with factory.begin() as db:
        db.delete(db.get(cdb.Session, "legacy"))
    assert not _rows(engine)


def test_mixed_header_ciphertext_is_recoverable_without_destroying_bytes(header_store):
    engine, _, key = header_store
    good = _token(key, {"X-Test": "valid"})
    foreign = _token(Fernet.generate_key(), {"X-Test": "unreadable with active key"})
    _insert(engine, [("valid", good), ("damaged", foreign)])
    cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={})
    migrate_encrypt_session_headers(engine)
    assert _rows(engine)["valid"] == good
    assert _quarantined_original(engine, "damaged") == foreign
    before = _rows(engine)
    migrate_encrypt_session_headers(engine)
    assert _rows(engine) == before
    assert _quarantined_original(engine, "damaged") == foreign



def test_legacy_envelope_and_replacement_rotate_together(header_store):
    from core.session_header_migration import (
        read_session_header_quarantine, rotate_session_headers_key,
        verify_session_headers_readable,
    )

    engine, key_path, key = header_store
    original = "fixture legacy data"
    envelope = _token(key, {"__odysseus_session_headers_quarantine_v1__": {
        "reason": "legacy value is not a JSON object", "original": original
    }})
    _insert(engine, [("legacy", envelope)])
    migrate_encrypt_session_headers(engine)
    assert _rows(engine)["legacy"] == "{}"
    assert read_session_header_quarantine(engine, "legacy") == original
    replacement = _token(key, {"X-Test": "replacement"})
    with engine.begin() as conn:
        conn.execute(text("UPDATE sessions SET headers = :raw WHERE id = 'legacy'"),
                     {"raw": replacement})
    new_key = Fernet.generate_key()
    assert rotate_session_headers_key(engine, old_key=key, new_key=new_key) == {
        "rotated": 1, "skipped": 0
    }
    key_path.write_bytes(new_key)
    secret_storage.reset_cached_key()
    assert read_session_header_quarantine(engine, "legacy") == original
    assert secret_storage.decrypt_json_strict(_rows(engine)["legacy"]) == {"X-Test": "replacement"}
    assert verify_session_headers_readable(engine)["unreadable_ids"] == []


def test_verified_other_store_allows_recoverable_header_without_assuming_key_ownership(
    header_store, tmp_path
):
    from core.session_header_migration import read_session_header_quarantine

    engine, _, key = header_store
    foreign = _token(Fernet.generate_key(), {"X-Test": "foreign fixture"})
    _insert(engine, [("damaged", foreign)])
    prefs = tmp_path / "prefs.json"
    prefs.write_text(json.dumps({"caldav": {"password": _token(key, {"fixture": True})}}))
    evidence = cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={"prefs": prefs})
    migrate_encrypt_session_headers(engine, verified_key_digest=evidence)
    assert read_session_header_quarantine(engine, "damaged") == foreign
    assert _rows(engine)["damaged"] == "{}"


def test_second_corruption_never_replaces_existing_quarantine(header_store):
    from core.session_header_migration import read_session_header_quarantine

    engine, _, _ = header_store
    _insert(engine, [("legacy", "[1,2]")])
    migrate_encrypt_session_headers(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE sessions SET headers = 'not-json' WHERE id = 'legacy'"))
    with pytest.raises(secret_storage.SecretStorageError, match="existing quarantine"):
        migrate_encrypt_session_headers(engine)
    assert _rows(engine)["legacy"] == "not-json"
    assert read_session_header_quarantine(engine, "legacy") == "[1,2]"


def test_quarantine_alone_prevents_key_replacement(header_store):
    from core.session_header_migration import read_session_header_quarantine

    engine, key_path, key = header_store
    _insert(engine, [("legacy", "enc:marker-like fixture")])
    migrate_encrypt_session_headers(engine)
    assert read_session_header_quarantine(engine, "legacy") == "enc:marker-like fixture"
    key_path.unlink()
    secret_storage.reset_cached_key()
    with pytest.raises(secret_storage.SecretStorageError, match="missing"):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={})
    assert not key_path.exists()
    key_path.write_bytes(Fernet.generate_key())
    with pytest.raises(secret_storage.SecretDecryptionError):
        cdb._preflight_app_key_for_encrypted_rows(engine, file_paths={})
    key_path.write_bytes(key)
    secret_storage.reset_cached_key()
    assert read_session_header_quarantine(engine, "legacy") == "enc:marker-like fixture"



def test_account_deletion_removes_only_owned_quarantine(header_store, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker
    from core.auth import AuthManager
    from routes.auth_routes import setup_auth_routes
    from routes import prefs_routes
    from core.session_header_migration import read_session_header_quarantine

    engine, _, _ = header_store
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE sessions"))
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "prefs.json"))
    with factory.begin() as db:
        for owner in ("alice", "bob"):
            db.add(cdb.Session(id=owner, name=owner, owner=owner, endpoint_url="https://example.test",
                               model="fixture", headers={}))
    with engine.begin() as conn:
        conn.execute(text("UPDATE sessions SET headers = '[1,2]'"))
    migrate_encrypt_session_headers(engine)

    mgr = AuthManager(str(tmp_path / "auth.json"))
    assert mgr.setup("admin", "FixtureAdminPassword123!")
    assert mgr.create_user("alice", "FixtureAlicePassword123!")
    assert mgr.create_user("bob", "FixtureBobPassword123!")
    app = FastAPI()
    app.state.auth_manager = mgr
    app.state.session_manager = SimpleNamespace(
        sessions={}, _session_deleted=lambda owner, sid: None
    )
    app.state.upload_handler = None
    app.state.invalidate_token_cache = lambda: None
    app.include_router(setup_auth_routes(mgr))
    client = TestClient(app)
    auth_cookie = mgr.create_session_trusted("admin")
    assert auth_cookie
    client.cookies.set("odysseus_session", auth_cookie)
    response = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert response.status_code == 200 and response.json()["ok"] is True
    assert "alice" not in _rows(engine)
    assert read_session_header_quarantine(engine, "bob") == "[1,2]"
    assert mgr.create_user("alice", "FixtureNewAlicePassword123!")
    with factory() as db:
        assert db.query(cdb.Session).filter_by(owner="alice").count() == 0
