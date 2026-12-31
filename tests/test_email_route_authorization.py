"""Regression tests for email route API-token scopes, session boundaries, and owner isolation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from routes.email import email_helpers, email_pollers, email_routes


def _request(*, api_token=False, scopes=None, owner="alice", current_user=None):
    return SimpleNamespace(
        state=SimpleNamespace(
            api_token=api_token,
            api_token_scopes=scopes or [],
            api_token_owner=owner,
            current_user=("api" if api_token else owner) if current_user is None else current_user,
        ),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=SimpleNamespace(is_configured=True))),
        client=SimpleNamespace(host="127.0.0.1"),
    )


# Exhaustive capability matrix for all 66 routes in routes/email/email_routes.py.
# Any new or modified route not listed here causes test_all_66_email_routes_explicitly_bound to fail.
EXPECTED_EMAIL_ROUTE_DEPS = {
    ("GET", "/api/email/list"): email_helpers.require_email_read,
    ("GET", "/api/email/unread-state"): email_helpers.require_email_read,
    ("GET", "/api/email/reply-draft"): email_helpers.require_email_read,
    ("POST", "/api/email/{uid}/unflag-spam"): email_helpers.require_email_browser_session,
    ("GET", "/api/email/unsubscribe/scan"): email_helpers.require_email_read,
    ("POST", "/api/email/unsubscribe/execute"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/unsubscribe/cleanup"): email_helpers.require_email_browser_session,
    ("GET", "/api/email/contacts"): email_helpers.require_email_read,
    ("GET", "/api/email/search"): email_helpers.require_email_read,
    ("GET", "/api/email/read/{uid}"): email_helpers.require_email_read,
    ("GET", "/api/email/attachments/{uid}"): email_helpers.require_email_read,
    ("GET", "/api/email/attachment/{uid}/{index}"): email_helpers.require_email_read,
    ("GET", "/api/email/attachments-download/{uid}"): email_helpers.require_email_read,
    ("POST", "/api/email/attachments-download-bulk"): email_helpers.require_email_read,
    ("POST", "/api/email/messages-download-bulk"): email_helpers.require_email_read,
    ("GET", "/api/email/blocked-senders"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/block-sender"): email_helpers.require_email_browser_session_owner,
    ("DELETE", "/api/email/block-sender"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/organize"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/organize/undo"): email_helpers.require_email_browser_session_owner,
    ("GET", "/api/email/inline-image/{uid}"): email_helpers.require_email_read,
    ("POST", "/api/email/attachment-as-doc/{uid}/{index}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/attachment-path/{uid}/{index}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/mark-unread/{uid}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/flag/{uid}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/mark-read/{uid}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/archive/{uid}"): email_helpers.require_email_browser_session_owner,
    ("DELETE", "/api/email/delete/{uid}"): email_helpers.require_email_browser_session_owner,
    ("DELETE", "/api/email/delete-permanent/{uid}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/delete-bulk"): email_helpers.require_email_browser_session,
    ("DELETE", "/api/email/odysseus/reminders"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/move/{uid}"): email_helpers.require_email_browser_session_owner,
    ("GET", "/api/email/folders"): email_helpers.require_email_read,
    ("POST", "/api/email/mark-answered/{uid}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/clear-answered/{uid}"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/compose-upload"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/compose-from-odysseus"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/compose-from-odysseus-zip"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/compose-from-attachment/{uid}/{index}"): email_helpers.require_email_browser_session_owner,
    ("DELETE", "/api/email/compose-upload/{token}"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/schedule"): email_helpers.require_email_send,
    ("GET", "/api/email/scheduled"): email_helpers.require_email_read,
    ("DELETE", "/api/email/scheduled/{sid}"): email_helpers.require_email_send,
    ("GET", "/api/email/pending"): email_helpers.require_email_read,
    ("POST", "/api/email/pending/{sid}/approve"): email_helpers.require_email_browser_session,
    ("DELETE", "/api/email/pending/{sid}"): email_helpers.require_email_draft,
    ("GET", "/api/email/resolve-contact"): email_helpers.require_email_read,
    ("POST", "/api/email/send"): email_helpers.require_email_send,
    ("POST", "/api/email/draft"): email_helpers.require_email_draft,
    ("POST", "/api/email/extract-style"): email_helpers.require_email_browser_session_owner,
    ("POST", "/api/email/summarize"): email_helpers.require_email_read,
    ("POST", "/api/email/translate"): email_helpers.require_email_read,
    ("POST", "/api/email/ai-reply"): email_helpers.require_email_draft,
    ("GET", "/api/email/style"): email_helpers.require_email_browser_session_owner,
    ("PUT", "/api/email/style"): email_helpers.require_email_browser_session_owner,
    ("GET", "/api/email/config"): email_helpers.require_email_browser_session_owner,
    ("PUT", "/api/email/config"): email_helpers.require_email_browser_session_owner,
    ("GET", "/api/email/urgency-state"): email_helpers.require_email_read,
    ("GET", "/api/email/accounts"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/accounts"): email_helpers.require_email_browser_session,
    ("PUT", "/api/email/accounts/{account_id}"): email_helpers.require_email_browser_session,
    ("DELETE", "/api/email/accounts/{account_id}"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/accounts/test"): email_helpers.require_email_browser_session,
    ("POST", "/api/email/accounts/{account_id}/set-default"): email_helpers.require_email_browser_session,
    ("GET", "/api/email/oauth/google/authorize"): email_helpers.require_email_browser_session_owner,
    ("GET", "/api/email/oauth/google/callback"): None,  # HMAC state-verified redirect callback
}


def test_core_lazy_session_manager_attribute():
    import core

    cls = getattr(core, "SessionManager")
    assert cls.__name__ == "SessionManager"
    assert "SessionManager" in core.__all__
    with pytest.raises(AttributeError):
        getattr(core, "DoesNotExistAttribute123")


def test_all_66_email_routes_explicitly_bound(monkeypatch):
    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    router = email_routes.setup_email_routes()
    observed = {}
    for route in router.routes:
        methods = [m for m in getattr(route, "methods", set()) if m in {"GET", "POST", "PUT", "DELETE", "PATCH"}]
        for method in methods:
            owner_dep = None
            for dep in route.dependant.dependencies:
                if dep.name == "owner":
                    owner_dep = dep.call
                    break
            observed[(method, route.path)] = owner_dep

    assert len(observed) == 66
    assert set(observed.keys()) == set(EXPECTED_EMAIL_ROUTE_DEPS.keys())
    for key, expected in EXPECTED_EMAIL_ROUTE_DEPS.items():
        assert observed[key] is expected, f"Mismatch for {key}: got {observed[key]}, expected {expected}"


def test_scoped_api_token_enforces_email_scopes_without_db_lookup(monkeypatch):
    db_calls = []

    def fail_if_db_touched(account_id, owner):
        db_calls.append((account_id, owner))

    monkeypatch.setattr(email_helpers, "_assert_owns_account", fail_if_db_touched)

    # Wrong-scope token MUST fail 403 BEFORE any DB lookup, even with account_id supplied:
    with pytest.raises(HTTPException) as exc:
        email_helpers.require_email_read(
            _request(api_token=True, scopes=["todos:read"], owner="alice"),
            account_id="acct-alice",
        )
    assert exc.value.status_code == 403
    assert db_calls == []

    # Ownerless token MUST fail 403 BEFORE any DB lookup:
    with pytest.raises(HTTPException) as exc:
        email_helpers.require_email_read(
            _request(api_token=True, scopes=["email:read"], owner=None),
            account_id="acct-alice",
        )
    assert exc.value.status_code == 403
    assert db_calls == []

    # Valid scoped token resolves human owner ("alice"), NOT "api", and then verifies account_id:
    assert email_helpers.require_email_read(
        _request(api_token=True, scopes=["email:read"], owner="alice"),
        account_id="acct-alice",
    ) == "alice"
    assert db_calls == [("acct-alice", "alice")]

    # Read token cannot draft or send (and triggers zero DB queries):
    db_calls.clear()
    with pytest.raises(HTTPException) as exc:
        email_helpers.require_email_draft(
            _request(api_token=True, scopes=["email:read"], owner="alice"),
            account_id="acct-alice",
        )
    assert exc.value.status_code == 403
    assert db_calls == []

    with pytest.raises(HTTPException) as exc:
        email_helpers.require_email_send(
            _request(api_token=True, scopes=["email:draft"], owner="alice"),
            account_id="acct-alice",
        )
    assert exc.value.status_code == 403
    assert db_calls == []

    # Matching draft/send scopes succeed:
    assert email_helpers.require_email_draft(
        _request(api_token=True, scopes=["email:draft"], owner="alice"), account_id=None
    ) == "alice"
    assert email_helpers.require_email_send(
        _request(api_token=True, scopes=["email:send"], owner="alice"), account_id=None
    ) == "alice"


def test_delegated_api_token_blocked_from_account_and_destructive_routes():
    for dep in (email_helpers.require_email_browser_session, email_helpers.require_email_browser_session_owner):
        with pytest.raises(HTTPException) as exc:
            dep(_request(api_token=True, scopes=["email:read", "email:draft", "email:send"], owner="alice"))
        assert exc.value.status_code == 403

    assert email_helpers.require_email_browser_session(_request(api_token=False, owner="alice")) == "alice"


def test_production_middleware_email_auth_and_account_isolation(tmp_path, monkeypatch):
    """End-to-end production-middleware tests with real SQLite EmailAccount rows
    and zero _require_auth monkeypatching."""
    from core.database import Base, EmailAccount

    db_path = tmp_path / "email_auth.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    TestSessionLocal = sessionmaker(bind=engine)

    with TestSessionLocal() as db:
        db.add(EmailAccount(
            id="acct-alice", name="Alice", owner="alice",
            imap_host="imap.alice.test", imap_user="alice@test", imap_password="",
            smtp_host="smtp.alice.test", smtp_user="alice@test", smtp_password="",
            from_address="alice@test", is_default=True, enabled=True,
        ))
        db.add(EmailAccount(
            id="acct-bob", name="Bob", owner="bob",
            imap_host="imap.bob.test", imap_user="bob@test", imap_password="",
            smtp_host="smtp.bob.test", smtp_user="bob@test", smtp_password="",
            from_address="bob@test", is_default=True, enabled=True,
        ))
        db.add(EmailAccount(
            id="acct-legacy-alice", name="LegacyAlice", owner="",
            imap_host="imap.legacy.test", imap_user="alice", imap_password="",
            from_address="alice", is_default=False, enabled=True,
        ))
        db.commit()

    db_query_count = 0

    def counting_session_local():
        nonlocal db_query_count
        db_query_count += 1
        return TestSessionLocal()

    monkeypatch.setattr("core.database.SessionLocal", counting_session_local)
    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    monkeypatch.setattr(email_routes, "_POOL_HOOKS", {})
    monkeypatch.setattr(email_helpers, "_auth_disabled", lambda: False)

    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(is_configured=True)

    @app.middleware("http")
    async def prod_like_auth(request, call_next):
        mode = request.headers.get("X-Auth-Mode", "anon")
        if mode == "browser-alice":
            request.state.current_user = "alice"
            request.state.api_token = False
        elif mode == "browser-Alice-case":
            request.state.current_user = "Alice"
            request.state.api_token = False
        elif mode == "browser-bob":
            request.state.current_user = "bob"
            request.state.api_token = False
        elif mode == "token-wrong-scope":
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = "alice"
            request.state.api_token_scopes = ["todos:read"]
        elif mode == "token-read-alice":
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = "alice"
            request.state.api_token_scopes = ["email:read"]
        elif mode == "token-send-alice":
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = "alice"
            request.state.api_token_scopes = ["email:send"]
        return await call_next(request)

    app.include_router(email_routes.setup_email_routes())
    client = TestClient(app)

    # 1. Unauthenticated -> 401
    assert client.get("/api/email/list?account_id=acct-alice").status_code == 401
    assert client.get("/api/email/accounts").status_code == 401

    # 2. Wrong-scope bearer token with ?account_id=acct-alice -> 403 and ZERO DB queries
    db_query_count = 0
    r_wrong = client.get("/api/email/list?account_id=acct-alice", headers={"X-Auth-Mode": "token-wrong-scope"})
    assert r_wrong.status_code == 403
    assert db_query_count == 0

    # 3. Valid email:read token with ?account_id=acct-bob -> 404 (not bob's owner)
    r_foreign = client.get("/api/email/list?account_id=acct-bob", headers={"X-Auth-Mode": "token-read-alice"})
    assert r_foreign.status_code == 404

    # 4. Valid email:read token with ?account_id=acct-alice passes ownership (does NOT 404 with "Account not found")
    email_helpers._assert_owns_account("acct-alice", "alice")
    email_helpers._assert_owns_account("acct-alice", "Alice")
    for claimant in ("alice", "bob"):
        with pytest.raises(HTTPException) as exc:
            email_helpers._assert_owns_account("acct-legacy-alice", claimant)
        assert exc.value.status_code == 404

    # 5. Browser bob -> DELETE /delete-permanent/42?account_id=acct-alice -> 404 (F-7237-02 fixed)
    r_del = client.delete("/api/email/delete-permanent/42?account_id=acct-alice", headers={"X-Auth-Mode": "browser-bob"})
    assert r_del.status_code == 404

    # 6. Delegated email:send token -> POST /pending/{sid}/approve -> 403 (F-7237-04a fixed)
    r_app = client.post("/api/email/pending/fake-sid/approve", headers={"X-Auth-Mode": "token-send-alice"})
    assert r_app.status_code == 403

    # 7. POST /attachments-download-bulk with foreign body account_id -> 404 (F-7237-04b fixed)
    r_bulk = client.post(
        "/api/email/attachments-download-bulk",
        json={"messages": [{"uid": "1", "folder": "INBOX", "account_id": "acct-alice"}]},
        headers={"X-Auth-Mode": "browser-bob"},
    )
    assert r_bulk.status_code == 404

    # 8. _get_email_config fails closed on explicit unowned account_id instead of falling back to bob/legacy
    with pytest.raises(email_helpers.EmailNotConfiguredError):
        email_helpers._get_email_config("acct-alice", owner="bob")


def test_scheduled_email_summary_enforces_owner_isolation_and_no_settings_write(tmp_path, monkeypatch):
    """Scheduled summarize/reply/calendar email actions thread owner through
    _run_auto_summarize_once -> _auto_summarize_pass, never scan other users'
    mailboxes, and never mutate settings.json on disk."""
    from core.database import Base, EmailAccount
    from src.builtin_actions import action_summarize_emails

    db_path = tmp_path / "sched_email.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    TestSessionLocal = sessionmaker(bind=engine)

    with TestSessionLocal() as db:
        db.add(EmailAccount(
            id="acct-alice", name="Alice", owner="alice",
            imap_host="imap.alice.test", imap_user="alice@test", enabled=True, is_default=True,
        ))
        db.commit()

    monkeypatch.setattr("core.database.SessionLocal", TestSessionLocal)
    settings_saved = []
    monkeypatch.setattr(email_pollers, "_save_settings", lambda s: settings_saved.append(s))
    imap_called = []
    monkeypatch.setattr(email_pollers, "_imap_connect", lambda *a, **kw: imap_called.append((a, kw)))

    # Bob specifying Alice's account_id is rejected without connecting to IMAP or writing settings.json:
    out_targeted = asyncio.run(
        email_pollers._run_auto_summarize_once(do_summary=True, do_reply=False, account_id="acct-alice", owner="bob")
    )
    assert out_targeted == "Email account not found"
    assert imap_called == []
    assert settings_saved == []

    # Bob with account_id=None sees zero accounts (does NOT fan out into Alice's account):
    out_fanout = asyncio.run(
        email_pollers._run_auto_summarize_once(do_summary=True, do_reply=False, account_id=None, owner="bob")
    )
    assert out_fanout == "No email accounts configured"
    assert imap_called == []
    assert settings_saved == []

    # action_summarize_emails threads owner through:
    seen = {}

    async def fake_run_once(**kwargs):
        seen.update(kwargs)
        return "No email accounts configured"

    monkeypatch.setattr("routes.email_pollers._run_auto_summarize_once", fake_run_once)
    asyncio.run(action_summarize_emails(owner="bob", prompt="account_id=acct-alice"))
    assert seen["owner"] == "bob"
    assert seen["account_id"] == "acct-alice"


def test_new_email_organize_and_block_routes_reject_api_tokens():
    api_req = _request(api_token=True, scopes=["email:read", "email:send"], owner="alice")
    with pytest.raises(HTTPException) as exc:
        email_helpers.require_email_browser_session(api_req)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc_owner:
        email_helpers.require_email_browser_session_owner(api_req, account_id="acct-alice")
    assert exc_owner.value.status_code == 403
