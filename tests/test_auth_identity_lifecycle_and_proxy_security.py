"""Regression tests for auth identity normalization, reserved cleanup safety,
username-reuse data purge, constant-time login, and trusted-proxy rate limiting."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.auth import AuthManager
from core.database import Base, EmailAccount, Session as DbSession
from routes.auth_routes import SESSION_COOKIE, setup_auth_routes
from src.rate_limiter import extract_client_ip


def test_case_normalized_privileges_and_admin_checks(tmp_path):
    """Case normalization preserves account authorization."""
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("bob", "BobPass12345!", is_admin=False)
    mgr.set_privileges("bob", {
        "can_use_agent": False,
        "can_use_research": False,
        "block_all_models": True,
        "allowed_models": ["tiny-model"],
        "allowed_models_restricted": True,
        "max_messages_per_day": 5,
    })

    for variant in ("bob", "Bob", "BOB", "  BoB  "):
        privs = mgr.get_privileges(variant)
        assert privs["can_use_agent"] is False
        assert privs["can_use_research"] is False
        assert privs["block_all_models"] is True
        assert privs["allowed_models_restricted"] is True
        assert privs["max_messages_per_day"] == 5

    for variant in ("admin", "Admin", "ADMIN", " admin "):
        assert mgr.is_admin(variant) is True


def test_ambiguous_case_colliding_auth_json_fails_closed(tmp_path):
    """Auth store refuses silent overwrite when auth.json contains colliding case variants."""
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(json.dumps({
        "users": {
            "Alice": {"password_hash": "x", "is_admin": False},
            "alice": {"password_hash": "y", "is_admin": True},
        }
    }))
    mgr = AuthManager(str(auth_path))
    assert mgr._load_error is True
    assert mgr.is_configured is True


def test_reserved_username_cleanup_protected_and_store_never_reopens_setup(tmp_path, monkeypatch):
    """Account removal protects reserved identities and existing data."""
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    admin_tok = mgr.create_session_trusted("admin")

    purged = []
    monkeypatch.setattr("core.notes_sharing.purge_notes_owned_by", lambda u, db=None: (purged.append(u), {})[1])
    monkeypatch.setattr("core.auth.delete_api_tokens_for_user", lambda db, u: 0)

    app = FastAPI()
    app.state.auth_manager = mgr
    app.include_router(setup_auth_routes(mgr))
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, admin_tok)

    for reserved in ("__odysseus_local__", "internal-tool", "api", "demo", "system", " __ODYSSEUS_LOCAL__ "):
        r = client.request("DELETE", "/api/auth/users", json={"username": reserved})
        assert r.status_code == 403
    assert purged == []

    # Reserved-only auth.json drops reserved user without reopening first-run setup:
    res_auth = tmp_path / "reserved_only.json"
    res_auth.write_text(json.dumps({"users": {"internal-tool": {"password_hash": "x", "is_admin": True}}}))
    am1 = AuthManager(str(res_auth))
    assert am1.users == {}
    assert am1.is_configured is True

    # Reload in a fresh process instance still stays configured (no setup takeover):
    am2 = AuthManager(str(res_auth))
    assert am2.is_configured is True


def test_reserved_username_whitespace_variants_return_403_on_signup_and_rename(tmp_path):
    """Username validation preserves reserved identities."""
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.signup_enabled = True
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    admin_tok = mgr.create_session_trusted("admin")

    app = FastAPI()
    app.state.auth_manager = mgr
    app.include_router(setup_auth_routes(mgr))
    client = TestClient(app)

    r_signup = client.post("/api/auth/signup", json={"username": " internal-tool ", "password": "ValidPassword123!"})
    assert r_signup.status_code == 403

    client.cookies.set(SESSION_COOKIE, admin_tok)
    r_rename = client.put("/api/auth/users/alice/rename", json={"username": " internal-tool "})
    assert r_rename.status_code == 403


def test_delete_user_purges_owned_data_preserving_shared_and_other_users(tmp_path, monkeypatch):
    """Account deletion and recreation preserve owner isolation."""
    db_path = tmp_path / "lifecycle.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    TestSessionLocal = sessionmaker(bind=engine)

    dr_dir = tmp_path / "deep_research"
    dr_dir.mkdir()
    (dr_dir / "rp-alice.json").write_text(json.dumps({"owner": "alice", "query": "secret"}))
    (dr_dir / "rp-bob.json").write_text(json.dumps({"owner": "bob", "query": "keep"}))
    mem_file = tmp_path / "memory.json"
    mem_file.write_text(json.dumps([
        {"owner": "alice", "text": "alice private"},
        {"owner": "bob", "text": "bob private"},
        {"owner": None, "text": "shared"},
    ]))

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    mgr.create_user("bob", "BobPass12345!", is_admin=False)
    admin_tok = mgr.create_session_trusted("admin")

    with TestSessionLocal() as db:
        db.add(DbSession(id="s-alice", name="Alice Chat", owner="alice", endpoint_url="http://x", model="m"))
        db.add(DbSession(id="s-bob", name="Bob Chat", owner="bob", endpoint_url="http://x", model="m"))
        db.add(DbSession(id="s-shared", name="Shared Chat", owner=None, endpoint_url="http://x", model="m"))
        db.add(EmailAccount(id="e-alice", name="Alice Mail", owner="alice", imap_host="imap.x", imap_user="alice@x"))
        db.add(EmailAccount(id="e-bob", name="Bob Mail", owner="bob", imap_host="imap.x", imap_user="bob@x"))
        db.commit()

    monkeypatch.setattr("core.database.SessionLocal", TestSessionLocal)
    monkeypatch.setattr("routes.auth_routes.DEEP_RESEARCH_DIR", str(dr_dir))
    monkeypatch.setattr("routes.auth_routes.MEMORY_FILE", str(mem_file))
    monkeypatch.setattr("core.notes_sharing.purge_notes_owned_by", lambda u, db=None: {})
    monkeypatch.setattr("core.auth.delete_api_tokens_for_user", lambda db, u: 0)

    app = FastAPI()
    app.state.auth_manager = mgr
    app.include_router(setup_auth_routes(mgr))
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, admin_tok)

    resp = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert resp.status_code == 200

    # Recreate alice and prove zero prior data survived:
    assert mgr.create_user("alice", "NewAlicePass12345!", is_admin=False, clean_orphaned=True)
    with TestSessionLocal() as db:
        assert db.query(DbSession).filter(DbSession.owner == "alice").count() == 0
        assert db.query(EmailAccount).filter(EmailAccount.owner == "alice").count() == 0
        # Bob and shared rows are untouched:
        assert db.query(DbSession).filter(DbSession.id == "s-bob").count() == 1
        assert db.query(DbSession).filter(DbSession.id == "s-shared").count() == 1
        assert db.query(EmailAccount).filter(EmailAccount.id == "e-bob").count() == 1

    assert not (dr_dir / "rp-alice.json").exists()
    assert (dr_dir / "rp-bob.json").exists()
    remaining_mem = json.loads(mem_file.read_text())
    assert [m["owner"] for m in remaining_mem] == ["bob", None]


def test_constant_time_verify_password_and_overlength_rejection(tmp_path):
    """Authentication handles unknown accounts and oversized passwords consistently."""
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")

    t0 = time.perf_counter()
    assert mgr.verify_password("admin", "WrongPassword123!") is False
    t_exist = time.perf_counter() - t0

    t1 = time.perf_counter()
    assert mgr.verify_password("nonexistent-account", "WrongPassword123!") is False
    t_miss = time.perf_counter() - t1

    # Both execute bcrypt (~100-300ms); missing account is no longer >10x faster:
    assert t_miss > t_exist * 0.25

    app = FastAPI()
    app.state.auth_manager = mgr
    app.include_router(setup_auth_routes(mgr))
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"username": "admin", "password": "A" * 100})
    assert r.status_code == 401


def test_trusted_proxy_client_ip_extraction_and_spoof_resistance(monkeypatch):
    """Forwarded headers require a trusted proxy."""
    def _req(peer: str, xff: str = ""):
        headers = {"x-forwarded-for": xff} if xff else {}
        return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)

    # Default (TRUSTED_PROXIES unset): spoofed X-Forwarded-For is completely ignored:
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    assert extract_client_ip(_req("198.51.100.10", "1.2.3.4")) == "198.51.100.10"
    assert extract_client_ip(_req("127.0.0.1", "203.0.113.9")) == "127.0.0.1"

    # Explicit TRUSTED_PROXIES configured: walks right-to-left skipping trusted hops:
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1,10.0.0.0/8")
    assert extract_client_ip(_req("127.0.0.1", "1.1.1.1, 203.0.113.55")) == "203.0.113.55"
    assert extract_client_ip(_req("10.0.0.5", "1.1.1.1, 203.0.113.55, 10.0.0.9")) == "203.0.113.55"
    # Untrusted peer still cannot spoof:
    assert extract_client_ip(_req("198.51.100.10", "203.0.113.55")) == "198.51.100.10"


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_document_imports_count_the_visitor_and_not_the_proxy(kind, monkeypatch):
    from routes.document.document_routes import setup_document_routes

    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.2")
    counted = []

    def save_upload(file, client_ip, owner=None):
        counted.append(client_ip)
        raise HTTPException(429, "limit")

    app = FastAPI()
    app.include_router(setup_document_routes(None, SimpleNamespace(save_upload=save_upload)))
    response = TestClient(app, client=("10.0.0.2", 50000)).post(
        f"/api/documents/import-{kind}", files={"file": (f"a.{kind}", b"x")},
        headers={"X-Forwarded-For": "203.0.113.7"})
    assert (response.status_code, counted) == (429, ["203.0.113.7"])


@pytest.fixture
def two_step_login(tmp_path, monkeypatch):
    """An account with two-step sign-in, and a way to try sign-ins from any address."""
    import pyotp

    monkeypatch.setenv("TRUSTED_PROXIES", "testclient,127.0.0.1")
    monkeypatch.setattr("routes.auth_routes.extract_client_ip", lambda request: request.headers["x-from"])
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("ada", "AdaPass12345!")
    totp = pyotp.TOTP(mgr.totp_generate_secret("ada"))
    assert mgr.totp_confirm_enable("ada", totp.now())
    app = FastAPI()
    app.include_router(setup_auth_routes(mgr))
    client = TestClient(app)

    def login(password="AdaPass12345!", code=None, address="198.51.100.1", name="ada"):
        return client.post("/api/auth/login", headers={"x-from": address},
                           json={"username": name, "password": password, "totp_code": code})

    return mgr, totp, login


def test_refused_sign_in_never_says_which_part_was_wrong(two_step_login):
    _, totp, login = two_step_login
    refused = [login(password="wrong"), login(), login(code="000000"), login(name="nobody")]
    assert {(r.status_code, r.text) for r in refused} == {(401, refused[0].text)}
    assert login(code=totp.now()).status_code == 200


def test_many_failures_stop_strangers_but_not_the_owner(two_step_login):
    _, totp, login = two_step_login
    assert login(code=totp.now(), address="192.0.2.7").status_code == 200
    for n in range(20):
        assert login(password="wrong", address=f"198.51.100.{n}").status_code == 401
    # The right password no longer helps from an unknown address.
    assert login(code=totp.now(), address="203.0.113.5").status_code == 429
    assert login(code=totp.now(), address="192.0.2.7").status_code == 200
    # Other accounts are not affected.
    assert login(name="nobody", address="203.0.113.5").status_code == 401


def test_a_sign_in_name_has_an_upper_limit(two_step_login):
    """Every refused name is kept for a while, so one request must not store a huge one."""
    mgr, _, login = two_step_login
    assert login(name="n" * 1000).status_code == 401
    assert login(name="n" * 1001).status_code == 422
    # Accounts from before the limit for new names still work.
    assert mgr.create_user("o" * 200, "AdaPass12345!")
    assert login(name="o" * 200, address="192.0.2.9").status_code == 200


def test_backup_codes_are_long_and_work_once(two_step_login):
    mgr, _, _ = two_step_login
    codes = mgr.users["ada"]["totp_backup_codes"]
    assert len(set(codes)) == 8 and all(len(code) == 16 for code in codes)
    code = codes[0]
    assert mgr.totp_verify("ada", code) is True
    assert mgr.totp_verify("ada", code) is False
    assert AuthManager(mgr.auth_path).totp_verify("ada", code) is False


def test_a_restart_does_not_make_the_owner_a_stranger(two_step_login):
    mgr, totp, login = two_step_login
    assert login(code=totp.now(), address="192.0.2.7").status_code == 200
    assert login(code=totp.now(), address="2001:db8:1:2:aaaa::1").status_code == 200

    restarted = AuthManager(mgr.auth_path)
    app = FastAPI()
    app.include_router(setup_auth_routes(restarted))
    client = TestClient(app)

    def again(address, password="AdaPass12345!"):
        return client.post("/api/auth/login", headers={"x-from": address},
                           json={"username": "ada", "password": password, "totp_code": totp.now()}).status_code

    for n in range(20):
        assert again(f"198.51.100.{n}", "wrong") == 401
    assert again("203.0.113.5") == 429 and again("2001:db8:1:3::1") == 429
    assert again("192.0.2.7") == 200
    # The rest of an IPv6 address changes by itself.
    assert again("2001:db8:1:2:bbbb::9") == 200


def test_only_successful_sign_ins_are_remembered_and_only_the_newest(two_step_login):
    from core.auth import MAX_SIGN_IN_NETWORKS

    mgr, totp, login = two_step_login
    login(password="wrong", address="198.51.100.1")
    assert not mgr.has_signed_in_from("ada", "198.51.100.1")
    for n in range(MAX_SIGN_IN_NETWORKS + 5):
        mgr.remember_sign_in("Ada", f"192.0.2.{n}")
    assert not mgr.has_signed_in_from("ada", "192.0.2.4") and mgr.has_signed_in_from("ada", "192.0.2.5")
    mgr.remember_sign_in("nobody", "192.0.2.1")
    assert "nobody" not in mgr.users
    assert "192.0.2." not in str(mgr.list_users())


def test_a_sign_in_works_when_its_address_cannot_be_stored(two_step_login, monkeypatch):
    mgr, totp, login = two_step_login
    monkeypatch.setattr(mgr, "remember_sign_in", Mock(side_effect=OSError("disk full")))
    assert login(code=totp.now()).status_code == 200


def test_recent_success_survives_eviction_restart_and_save_retry(two_step_login, monkeypatch):
    manager, totp, login = two_step_login
    for n in range(1, 21):
        manager.remember_sign_in("ada", f"192.0.2.{n}")
    assert login(address="192.0.2.1", code=totp.now()).status_code == 200
    with monkeypatch.context() as failed:
        failed.setattr(manager, "_save", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError):
            manager.remember_sign_in("ada", "192.0.2.21")
        assert not manager.has_signed_in_from("ada", "192.0.2.21")
    manager.remember_sign_in("ada", "192.0.2.21")
    manager.remember_sign_in("ada", "192.0.2.22", expected_generation=-1)
    reopened = AuthManager(manager.auth_path)
    assert reopened.has_signed_in_from("ada", "192.0.2.1")
    assert reopened.has_signed_in_from("ada", "192.0.2.21")
    assert not reopened.has_signed_in_from("ada", "192.0.2.2")
    assert not reopened.has_signed_in_from("ada", "192.0.2.22")
