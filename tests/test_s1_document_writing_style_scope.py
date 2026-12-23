"""Private document styles must never fall back to another owner's text."""

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from routes import auth_routes, prefs_routes
from src import settings, tool_security
from src.settings_scrub import USER_SETTINGS_ALLOWLIST


PATH = "/api/auth/settings/document-style"
GLOBAL = "GLOBAL-ADMIN-PRIVATE-SIGNATURE"
ALICE = "ALICE-PRIVATE-WRITING-STYLE"
BOB = "BOB-PRIVATE-WRITING-STYLE"


@pytest.fixture
def styles(tmp_path, monkeypatch):
    from core.auth import AuthManager

    monkeypatch.setenv("AUTH_ENABLED", "true")
    auth = AuthManager(str(tmp_path / "auth.json"))
    assert auth.setup("admin", "disposable-style-password")
    assert auth.create_user("alice", "disposable-style-password")
    assert auth.create_user("bob", "disposable-style-password")
    tokens = {owner: auth.create_session_trusted(owner) for owner in ("admin", "alice", "bob")}
    assert all(tokens.values())
    prefs_path = tmp_path / "user_prefs.json"
    prefs_path.write_text(json.dumps({"_users": {
        "alice": {"document_writing_style": ALICE, "theme": "dark"},
        "bob": {"document_writing_style": BOB},
    }}))
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_path))
    sample = dict(settings.DEFAULT_SETTINGS)
    sample.update(document_writing_style=GLOBAL, email_writing_style="GLOBAL-EMAIL-PRIVATE",
                  email_writing_styles_by_account={"alice-mail": "ALICE-MAIL-PRIVATE",
                                                  "bob-mail": "BOB-MAIL-PRIVATE"},
                  brave_api_key="SECRET-KEY")
    monkeypatch.setattr(auth_routes, "_load_settings", lambda: dict(sample))
    monkeypatch.setattr(settings, "load_settings", lambda: dict(sample))
    monkeypatch.setattr(auth_routes, "_save_settings", lambda value: sample.update(value))
    monkeypatch.setattr(auth_routes, "migrate_from_settings", lambda: None)
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: owner == "admin")
    from routes.email import email_routes
    from core import database
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(f"sqlite:///{tmp_path / 'style-accounts.db'}")
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    with factory() as db:
        for owner in ("alice", "bob"):
            db.add(database.EmailAccount(id=f"{owner}-mail", name=owner, owner=owner, enabled=True))
        db.commit()
    monkeypatch.setattr(email_routes, "_load_settings", lambda: dict(sample))
    monkeypatch.setattr(email_routes, "_save_settings", lambda value: sample.update(value))
    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    app = FastAPI()
    app.state.auth_manager = auth
    @app.middleware("http")
    async def session(request: Request, call_next):
        request.state.current_user = auth.get_username_for_token(request.cookies.get("odysseus_session"))
        if request.headers.get("x-test-delegated"):
            request.state.api_token = True
        return await call_next(request)
    app.include_router(auth_routes.setup_auth_routes(auth))
    app.include_router(prefs_routes.setup_prefs_routes())
    app.include_router(email_routes.setup_email_routes())

    with TestClient(app) as client:
        def as_user(owner):
            client.cookies.clear()
            if owner:
                client.cookies.set("odysseus_session", tokens[owner])
        yield SimpleNamespace(client=client, as_user=as_user, sample=sample, prefs_path=prefs_path,
                              factory=factory, database=database)
    engine.dispose()


def test_document_style_read_write_scope(styles, monkeypatch):
    client = styles.client
    assert client.get(PATH).status_code == 401
    assert client.put(PATH, json={"style": "x"}).status_code == 401
    styles.as_user("alice")
    response = client.get(PATH)
    assert response.json() == {"style": ALICE, "scope": "personal"}
    assert response.headers["cache-control"] == "no-store"
    assert client.get(PATH + "?owner=bob").json()["style"] == ALICE
    assert client.get(PATH, headers={"x-test-delegated": "1"}).status_code == 403
    assert client.put(PATH, json={"style": "x"}, headers={"x-test-delegated": "1"}).status_code == 403
    settings_response = client.get("/api/auth/settings").json()
    assert set(settings_response) <= USER_SETTINGS_ALLOWLIST
    assert "document_writing_style" not in settings_response
    assert GLOBAL not in json.dumps(settings_response)
    assert client.post("/api/auth/settings", json={"document_writing_style": "x"}).status_code == 403
    assert client.put(PATH, json={"style": "x", "owner": "bob"}).status_code == 400
    assert client.put(PATH, json={"style": ["bad"]}).status_code == 400
    assert client.put(PATH, json={"style": "x" * 8001}).status_code == 400
    response = client.put(PATH, json={"style": "updated Alice"})
    assert response.json()["style"] == "updated Alice"
    assert response.headers["cache-control"] == "no-store"
    assert client.get(PATH).json()["style"] == "updated Alice"
    styles.as_user("bob")
    assert client.get(PATH).json()["style"] == BOB
    styles.as_user("admin")
    assert client.get(PATH).json() == {"style": GLOBAL, "scope": "admin"}
    assert client.put(PATH, json={"style": "x"}).status_code == 403
    assert styles.sample["document_writing_style"] == GLOBAL
    styles.as_user("alice")
    assert client.put(PATH, json={"style": ""}).status_code == 200
    assert client.get(PATH).json()["style"] == ""
    styles.as_user(None)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert client.get(PATH).json() == {"style": GLOBAL, "scope": "admin"}
    assert client.get(PATH, headers={"x-test-delegated": "1"}).status_code == 403


def test_email_document_style_only_uses_owned_account_conventions(styles):
    client = styles.client
    styles.as_user("alice")
    assert client.get(PATH + "?email=true&account_id=alice-mail").json() == {
        "style": ALICE, "scope": "personal", "email_style": "ALICE-MAIL-PRIVATE",
    }
    assert client.get(PATH + "?email=true&account_id=bob-mail").status_code == 404
    assert client.get(PATH + "?email=true").json()["email_style"] == ""
    styles.as_user("bob")
    assert client.get(PATH + "?email=true&account_id=bob-mail").json()["email_style"] == "BOB-MAIL-PRIVATE"
    styles.as_user("admin")
    assert client.get(PATH + "?email=true").json()["email_style"] == "GLOBAL-EMAIL-PRIVATE"


def test_no_owner_preferences_do_not_borrow_member_style(styles, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert "document_writing_style" not in prefs_routes._load_for_user(None)
    prefs_routes._update_for_user(None, {"document_writing_style": "local prefs"})
    assert prefs_routes._load_for_user("alice")["document_writing_style"] == ALICE
    assert prefs_routes._load_for_user("bob")["document_writing_style"] == BOB
    prefs_routes._save_for_user(None, prefs_routes._load_for_user(None))
    result = prefs_routes._mutate_for_user(None, lambda prefs: prefs)
    assert result["document_writing_style"] == "local prefs"
    assert prefs_routes._load_for_user("alice")["document_writing_style"] == ALICE
    assert prefs_routes._load_for_user("bob")["document_writing_style"] == BOB
    assert prefs_routes._load_for_user(None)["document_writing_style"] == "local prefs"


# Harness V2 retired dev's legacy agent prompt builder (src.agent_loop
# _build_system_prompt) and its canonical runtime injects no stored writing
# style, so no account's style can reach another's prompt. See
# CONFLICT-RESOLUTIONS (src/clean_agent_preview.py, src/agent_loop.py).
@pytest.mark.xfail(strict=True, raises=AttributeError,
                   reason="dev's legacy agent prompt builder is retired by Harness V2")
def test_native_document_prompt_only_contains_callers_style(styles, monkeypatch):
    from src import agent_loop

    monkeypatch.setattr(agent_loop, "_build_base_prompt", lambda *a, **k: ("BASE", ""))
    monkeypatch.setattr(agent_loop, "_cached_base_prompt", None)
    monkeypatch.setattr(agent_loop, "_cached_base_prompt_key", None)
    document = SimpleNamespace(id="fixture-doc", title="Draft", language="markdown",
                               current_content="Example text.")
    prompt = "Rewrite the open document to match my configured Writing Style setting."
    for owner, expected, forbidden in (
        ("alice", ALICE, [BOB, GLOBAL, "GLOBAL-EMAIL-PRIVATE"]),
        ("bob", BOB, [ALICE, GLOBAL, "GLOBAL-EMAIL-PRIVATE"]),
        ("admin", GLOBAL, [ALICE, BOB]),
        (None, None, [ALICE, BOB, GLOBAL, "GLOBAL-EMAIL-PRIVATE"]),
    ):
        out, _ = agent_loop._build_system_prompt(
            [{"role": "user", "content": prompt}], model="fixture-model",
            active_document=document, mcp_mgr=None, owner=owner, suppress_skills=True,
            relevant_tools={"suggest_document"},
        )
        payload = json.dumps(out)
        assert not any(value in payload for value in forbidden)
        if expected:
            assert any(expected in str(m.get("content")) and m.get("metadata", {}).get("trusted") is False
                       for m in out)
        else:
            assert "There is no saved document writing style" in payload
    out, _ = agent_loop._build_system_prompt(
        [{"role": "user", "content": prompt}], model="fixture-model",
        active_document=document, mcp_mgr=None, owner="alice", suppress_skills=True,
        relevant_tools={"suggest_document"}, delegated_credential=True,
    )
    assert not any(value in json.dumps(out) for value in (ALICE, BOB, GLOBAL, "GLOBAL-EMAIL-PRIVATE"))
    styles.client.cookies.clear()
    prefs_routes._update_for_user("__odysseus_local__", {"document_writing_style": "LOCAL-PRIVATE"})
    from src.document_writing_style import document_style_for_owner
    assert document_style_for_owner("__odysseus_local__") == ""


def test_email_style_routes_never_read_or_write_the_global_member_fallback(styles):
    client = styles.client
    path = "/api/email/style"
    styles.as_user("alice")
    assert client.get(path).json() == {"style": ""}
    response = client.get(path + "?account_id=alice-mail")
    assert response.json() == {"style": "ALICE-MAIL-PRIVATE"}
    assert response.headers["cache-control"] == "no-store"
    assert client.get(path + "?account_id=bob-mail").status_code == 404
    assert client.put(path + "?account_id=bob-mail", json={"style": "overwrite"}).status_code == 404
    assert client.put(path, json={"style": "overwrite"}).status_code == 400
    assert client.post("/api/email/extract-style", json={"sample_count": 3}).status_code == 400
    assert client.get(path, headers={"x-test-delegated": "1"}).status_code == 403
    assert client.put(path + "?account_id=alice-mail", json={"style": "Alice updated"}).status_code == 200
    assert client.get(path + "?account_id=alice-mail").json()["style"] == "Alice updated"
    styles.as_user("bob")
    assert client.get(path + "?account_id=bob-mail").json()["style"] == "BOB-MAIL-PRIVATE"
    styles.as_user("admin")
    assert client.get(path).json()["style"] == "GLOBAL-EMAIL-PRIVATE"


def test_email_prompt_style_scope_and_deleted_account(styles, monkeypatch):
    from src.email_task_intent import email_style_context
    from src.document_writing_style import email_style_for_owner

    settings = styles.sample
    message = email_style_context(settings, account="alice-mail", owner="alice")
    assert "ALICE-MAIL-PRIVATE" in message["content"]
    assert message["metadata"]["trusted"] is False
    assert email_style_context(settings, account="bob-mail", owner="alice") is None
    assert email_style_context(settings, account="", owner="alice") is None
    assert email_style_context(settings, account="alice-mail") is None
    assert email_style_context(settings, account="alice-mail", owner=None) is None
    assert email_style_context(settings, account="alice-mail", owner="admin") is None
    styles.as_user("alice")
    assert styles.client.delete("/api/email/accounts/alice-mail").status_code == 200
    # Deliberately retain stale settings to model deletion/cleanup races.
    assert settings["email_writing_styles_by_account"]["alice-mail"] == "ALICE-MAIL-PRIVATE"
    assert email_style_for_owner(settings, "alice-mail", "alice") == ""
    assert styles.client.get("/api/email/style?account_id=alice-mail").status_code == 404
    assert email_style_for_owner(settings, "bob-mail", "bob") == "BOB-MAIL-PRIVATE"
    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert email_style_for_owner(settings, "alice-mail", None) == ""
    assert email_style_for_owner(settings, "bob-mail", "alice") == ""
    assert email_style_for_owner(settings, "", "alice") == ""
    assert email_style_for_owner(settings, "", "api") == ""
    assert email_style_for_owner(settings, "", None) == "GLOBAL-EMAIL-PRIVATE"
    from src.document_writing_style import document_style_for_owner
    assert document_style_for_owner("alice", settings=settings) == ALICE
    assert document_style_for_owner(None, settings=settings) == GLOBAL


def test_preferences_cannot_bypass_style_validation_or_owner_deletion(styles):
    client = styles.client
    path = "/api/prefs/document_writing_style"
    styles.as_user("alice")
    assert client.put(path, json={"value": ["bad"]}).status_code == 400
    assert client.patch("/api/prefs", json={"values": {"document_writing_style": "x" * 8001}}).status_code == 400
    assert client.get(path, headers={"x-test-delegated": "1"}).status_code == 403
    assert "document_writing_style" not in client.get("/api/prefs", headers={"x-test-delegated": "1"}).json()
    assert client.put(path, json={"value": "Alice private"}).status_code == 200
    assert client.get(PATH).json()["style"] == "Alice private"
    assert prefs_routes.purge_user_prefs("alice") == 1
    assert client.get(PATH).json()["style"] == ""
    styles.as_user("bob")
    assert client.get(PATH).json()["style"] == BOB


def test_mcp_style_uses_fresh_owner_rows_not_failed_selector_or_cache(styles, tmp_path, monkeypatch):
    from mcp_servers import email_server
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(styles.sample))
    monkeypatch.setattr(email_server, "DATA_DIR", tmp_path)
    rows = [{"id": "alice-mail", "owner": "alice", "name": "Alice", "is_default": True},
            {"id": "bob-mail", "owner": "bob", "name": "Bob", "is_default": True}]
    monkeypatch.setattr(email_server, "_read_accounts_from_db", lambda: list(rows))
    monkeypatch.setattr(email_server, "_current_owner", lambda: "alice")
    assert email_server._load_email_writing_style("alice-mail") == "ALICE-MAIL-PRIVATE"
    assert email_server._load_email_writing_style("bob-mail") == ""
    assert email_server._load_email_writing_style() == "ALICE-MAIL-PRIVATE"
    assert "ALICE-MAIL-PRIVATE" not in email_server._writing_style_guidance()
    assert "GLOBAL-EMAIL-PRIVATE" not in email_server._writing_style_guidance()
    rows.pop(0)
    assert email_server._load_email_writing_style("alice-mail") == ""
    assert email_server._load_email_writing_style() == ""
