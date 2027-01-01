"""SQLite migration and access regressions for unresolved legacy mailboxes."""
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import database as cdb


@pytest.fixture
def store(tmp_path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'mail.db'}")
    cdb.Base.metadata.create_all(eng)
    factory = sessionmaker(bind=eng)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    monkeypatch.setattr(cdb, "engine", eng)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    auth_file = tmp_path / "auth.json"
    monkeypatch.setattr(cdb, "AUTH_FILE", str(auth_file))
    with factory.begin() as db:
        db.add_all([
            cdb.EmailAccount(id="legacy", owner=None, name="Legacy", enabled=True,
                             is_default=True, imap_user="victim@example.test"),
            cdb.EmailAccount(id="owned", owner="alice", name="Owned", enabled=True,
                             is_default=True),
        ])
    yield eng, factory, auth_file
    eng.dispose()


def test_legacy_single_user_format_migrates_before_auth_upgrade(store):
    eng, factory, path = store
    path.write_text(json.dumps({
        "username": "Alice",
        "password_hash": "$2b$04$abcdefghijklmnopqrstuuBzzIgyKkz7xMWYSzkIjUSnxEQFQ0WNe",
    }))
    assert cdb._migrate_assign_ownerless_email_accounts(eng, auth_file=path) == 1
    with factory() as db:
        assert db.get(cdb.EmailAccount, "legacy").owner == "alice"
        assert not db.get(cdb.EmailAccount, "legacy").is_default
        assert db.get(cdb.EmailAccount, "owned").is_default
    assert cdb._migrate_assign_ownerless_email_accounts(eng, auth_file=path) == 0


@pytest.mark.parametrize("users", [
    {},
    {"alice": {"is_admin": True}},
    {"alice": {"is_admin": True}, "victim@example.test": {"is_admin": True}},
])
def test_current_user_map_is_not_historical_provenance(store, users):
    eng, factory, path = store
    path.write_text(json.dumps({"users": users}))
    assert cdb._migrate_assign_ownerless_email_accounts(eng, auth_file=path) == 0
    with factory() as db:
        assert db.get(cdb.EmailAccount, "legacy").owner is None
        assert db.get(cdb.EmailAccount, "legacy").is_default
        assert db.get(cdb.EmailAccount, "owned").owner == "alice"


def test_named_owner_never_gets_global_legacy_fallback(store, monkeypatch):
    from routes.email import email_helpers as eh
    monkeypatch.setattr(eh, "_load_settings", lambda: {
        "imap_host": "private.example.test", "imap_user": "victim",
        "imap_password": "fixture",
    })
    with pytest.raises(eh.EmailNotConfiguredError):
        eh._get_email_config(owner="victim@example.test")
    with pytest.raises(eh.EmailNotConfiguredError):
        eh._get_email_config("legacy", owner="victim@example.test")
    with pytest.raises(eh.EmailNotConfiguredError):
        eh._get_email_config("legacy")
    assert [row["account_id"] for row in eh._list_email_accounts()] == ["owned"]


def test_mcp_never_claims_legacy_mailbox_by_address(monkeypatch):
    from mcp_servers import email_server as es
    monkeypatch.setattr(es, "_current_owner", lambda: "victim@example.test")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    row = {"id": "legacy", "owner": None, "imap_user": "victim@example.test"}
    assert not es._account_visible_to_owner(row, "victim@example.test")
    assert es._filter_accounts_for_owner([row]) == []


def test_operator_resolution_is_explicit_audited_and_not_reassignable(store):
    from core.auth import AuthManager
    from scripts.resolve_legacy_mailbox import list_unresolved, resolve_mailbox

    eng, factory, path = store
    manager = AuthManager(str(path))
    assert manager.create_user("alice", "fixture-password", is_admin=True)
    assert manager.create_user("bob", "fixture-password")
    assert cdb._migrate_assign_ownerless_email_accounts(eng, auth_file=path) == 0
    with factory() as db:
        assert list_unresolved(db) == [
            {"account_id": "legacy", "enabled": True, "is_default": True}
        ]
    with pytest.raises(ValueError):
        resolve_mailbox(factory, manager, "legacy", "alice", "wrong")
    with pytest.raises(ValueError):
        resolve_mailbox(factory, manager, "legacy", "missing", "legacy:missing")
    resolve_mailbox(factory, manager, "legacy", "alice", "legacy:alice")
    with pytest.raises(ValueError):
        resolve_mailbox(factory, manager, "legacy", "bob", "legacy:bob")
    with factory() as db:
        assert list_unresolved(db) == []
        row = db.get(cdb.EmailAccount, "legacy")
        assert row.owner == "alice" and not row.is_default
        receipt = db.get(cdb.EmailAccountOwnershipResolution, "legacy")
        assert receipt.assigned_owner == "alice" and receipt.source == "operator-verified"
    with factory.begin() as db:
        db.delete(db.get(cdb.EmailAccount, "legacy"))
    with factory() as db:
        assert db.get(cdb.EmailAccountOwnershipResolution, "legacy") is None


def test_conflicting_explicit_owner_precludes_automatic_assignment(store):
    eng, factory, path = store
    path.write_text(json.dumps({
        "username": "bob",
        "password_hash": "$2b$04$abcdefghijklmnopqrstuuBzzIgyKkz7xMWYSzkIjUSnxEQFQ0WNe",
    }))
    assert cdb._migrate_assign_ownerless_email_accounts(eng, auth_file=path) == 0
    with factory() as db:
        assert db.get(cdb.EmailAccount, "legacy").owner is None
        assert db.get(cdb.EmailAccount, "owned").owner == "alice"


def test_legacy_flat_seed_not_resurrected_after_deletion(store, monkeypatch, tmp_path):
    eng, factory, path = store
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"imap_host": "fixture.example.test"}))
    monkeypatch.setattr(cdb, "SETTINGS_FILE", str(settings))
    with factory.begin() as db:
        db.query(cdb.EmailAccount).delete()
    cdb._migrate_seed_email_account()
    with factory.begin() as db:
        assert db.query(cdb.EmailAccount).count() == 1
        db.query(cdb.EmailAccount).delete()
    cdb._migrate_seed_email_account()
    with factory() as db:
        assert db.query(cdb.EmailAccount).count() == 0


def test_first_run_anonymous_not_authorized(store, monkeypatch):
    from routes.email import email_helpers as eh
    from fastapi import HTTPException
    monkeypatch.setattr(eh, "get_current_user", lambda request: "")
    with pytest.raises(HTTPException) as exc:
        eh._require_auth(None)
    assert exc.value.status_code == 401
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert eh._require_auth(None) == ""


def test_mcp_uses_authoritative_database_not_stale_local_copy(store, monkeypatch, tmp_path):
    from mcp_servers import email_server as es
    eng, factory, path = store
    stale = tmp_path / "stale.db"
    stale_engine = create_engine(f"sqlite:///{stale}")
    cdb.Base.metadata.create_all(stale_engine)
    with sessionmaker(bind=stale_engine).begin() as db:
        db.add(cdb.EmailAccount(id="stale", owner="alice", name="Stale", enabled=True))
    stale_engine.dispose()
    monkeypatch.setattr(es, "APP_DB", str(stale))
    monkeypatch.setenv("DATABASE_URL", str(eng.url))
    monkeypatch.setattr(es, "_current_owner", lambda: "alice")
    assert [row["id"] for row in es._list_accounts_raw()] == ["owned"]
    with pytest.raises(ValueError):
        es._load_config("stale")
    with factory.begin() as db:
        db.delete(db.get(cdb.EmailAccount, "owned"))
    with pytest.raises(ValueError):
        es._load_config()


def test_duplicate_legacy_auth_keys_are_not_provenance(store):
    eng, factory, path = store
    path.write_text('{"username":"bob","username":"alice","password_hash":"$2b$04$abcdefghijklmnopqrstuuBzzIgyKkz7xMWYSzkIjUSnxEQFQ0WNe"}')
    assert cdb._migrate_assign_ownerless_email_accounts(eng, auth_file=path) == 0
    with factory() as db:
        assert db.get(cdb.EmailAccount, "legacy").owner is None
