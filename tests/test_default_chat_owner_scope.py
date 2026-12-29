"""The default chat model of an account comes from what that account may use.

An API token acts for the account that made it and gets the same answer. Nobody
learns the id, the address or the models of an endpoint that belongs to somebody else.
"""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.auth import AuthManager

NOTHING = {"endpoint_id": "", "endpoint_url": "", "model": ""}
ACCOUNTS = ("root", "alice", "bob")


@pytest.fixture
def server(tmp_path, monkeypatch):
    import core.database as database
    from routes import model_routes, prefs_routes

    monkeypatch.setenv("AUTH_ENABLED", "true")
    engine = create_engine(f"sqlite:///{tmp_path}/models.db", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    settings, preferences, caller = {}, {}, {}
    monkeypatch.setattr(model_routes, "SessionLocal", sessions)
    monkeypatch.setattr(model_routes, "_load_settings", lambda: dict(settings))
    monkeypatch.setattr(prefs_routes, "_load_for_user", lambda user: dict(preferences.get(user, {})))
    accounts = AuthManager(str(tmp_path / "auth.json"))
    for name in ACCOUNTS:
        accounts.create_user(name, "disposable-pass-1", is_admin=name == "root")
    app = FastAPI()
    app.state.auth_manager = accounts

    @app.middleware("http")
    async def signed_in(request, call_next):
        for key, value in caller.items():
            setattr(request.state, key, value)
        return await call_next(request)

    app.include_router(model_routes.setup_model_routes(model_discovery=None))
    client = TestClient(app)

    def endpoint(name, owner):
        with sessions() as db:
            db.add(database.ModelEndpoint(
                id=f"id-{name}", name=name, base_url=f"http://10.0.0.1:8000/{name}/v1", is_enabled=True, owner=owner,
                cached_models=json.dumps([f"model-{name}"])))
            db.commit()

    def ask(owner, token=False, scopes=("chat",)):
        caller.clear()
        caller.update({"current_user": "api", "api_token": True, "api_token_owner": owner,
                       "api_token_scopes": list(scopes)} if token else {"current_user": owner})
        return client.get("/api/default-chat")

    yield SimpleNamespace(endpoint=endpoint, ask=ask, settings=settings, preferences=preferences)
    client.close()
    engine.dispose()


def _answer(name):
    return {"endpoint_id": f"id-{name}", "endpoint_url": f"http://10.0.0.1:8000/{name}/v1/chat/completions",
            "model": f"model-{name}"}


@pytest.mark.parametrize("token", [False, True], ids=["session", "token"])
def test_a_member_gets_nothing_about_the_endpoints_of_others(server, token):
    server.endpoint("admins", "root")
    server.endpoint("alices", "alice")
    server.settings.update(default_endpoint_id="id-admins", default_model="model-admins")
    assert server.ask("bob", token).json() == NOTHING
    # The same when the default is shared, or the member's own choice names that endpoint.
    server.settings.update(share_defaults_with_users=True, default_model="")
    assert server.ask("bob", token).json() == NOTHING
    server.preferences["bob"] = {"default_endpoint_id": "id-alices"}
    assert server.ask("bob", token).json() == NOTHING


@pytest.mark.parametrize("token", [False, True], ids=["session", "token"])
def test_an_account_gets_what_it_may_use(server, token):
    server.endpoint("admins", "root")
    server.endpoint("alices", "alice")
    server.endpoint("bobs", "bob")
    server.endpoint("everyones", None)
    server.settings.update(default_endpoint_id="id-admins", default_model="model-admins")
    assert server.ask("bob", token).json() == _answer("bobs")
    server.preferences["bob"] = {"default_endpoint_id": "id-everyones", "default_model": "model-everyones"}
    assert server.ask("bob", token).json() == _answer("everyones")
    assert server.ask("alice", token).json() == _answer("alices")
    assert server.ask("root", token).json() == _answer("admins")


@pytest.mark.parametrize("owner, scopes", [("bob", ("documents:read",)), (None, ("chat",))])
def test_a_token_without_the_scope_or_without_an_owner_is_refused(server, owner, scopes):
    server.endpoint("admins", "root")
    refused = server.ask(owner, token=True, scopes=scopes)
    assert refused.status_code == 403 and "admins" not in refused.text


def test_without_accounts_the_first_endpoint_is_the_default(server, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    server.endpoint("mine", None)
    assert server.ask(None).json() == _answer("mine")


def test_an_admin_token_does_not_expose_another_users_private_endpoint(server):
    server.endpoint("alices", "alice")
    server.endpoint("admins", "root")
    server.settings.update(default_endpoint_id="id-alices", default_model="model-alices")
    assert server.ask("root", token=False).json() == _answer("alices")
    assert server.ask("root", token=True).json() == _answer("admins")

    server.settings.update(default_endpoint_id="", default_model="")
    assert server.ask("root", token=True).json() == _answer("admins")
