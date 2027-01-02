"""Issue #2137: never preselect an embedding or other non-chat model."""

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.database import ModelEndpoint
from routes import model_routes, prefs_routes
from src import settings as settings_mod
from tests.helpers.database import disposable_database


@pytest.fixture
def defaults_api(monkeypatch, tmp_path):
    defaults = {}
    settings_file = tmp_path / "settings.json"
    prefs_file = tmp_path / "user_prefs.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", settings_file)
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", prefs_file)
    settings_mod._invalidate_caches()
    orig_load_for_user = prefs_routes._load_for_user
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(model_routes, "SessionLocal", factory)
        monkeypatch.setattr(prefs_routes, "_load_for_user", lambda owner: defaults)
        app = FastAPI()
        app.state.auth_manager = SimpleNamespace(is_admin=lambda owner: False)
        app.state.identity = {"current_user": "alice"}
        app.state.settings_file = settings_file
        app.state.prefs_file = prefs_file
        app.state.real_load_for_user = orig_load_for_user

        @app.middleware("http")
        async def owner(request, call_next):
            for key, value in app.state.identity.items():
                setattr(request.state, key, value)
            return await call_next(request)

        app.include_router(model_routes.setup_model_routes(model_discovery=None))
        with TestClient(app) as client:
            yield client, factory, defaults
    settings_mod._invalidate_caches()


def _write_settings(client, data):
    client.app.state.settings_file.write_text(json.dumps(data), encoding="utf-8")
    settings_mod._invalidate_caches()


def _write_user_prefs(client, data):
    client.app.state.prefs_file.write_text(json.dumps(data), encoding="utf-8")


def _endpoint(factory, *, cached=(), pinned=(), hidden=(), owner="alice", endpoint_id="ep", is_enabled=True):
    with factory() as db:
        db.add(ModelEndpoint(
            id=endpoint_id, name="Fixture", base_url="http://127.0.0.1:11434/v1", owner=owner,
            is_enabled=is_enabled, cached_models=json.dumps(cached),
            pinned_models=json.dumps(pinned), hidden_models=json.dumps(hidden),
        ))
        db.commit()


@pytest.mark.parametrize("non_chat", [
    "text-embedding-3-small", "nomic-embed-text:latest", "jina-reranker-v2-base",
    "tts-1", "whisper-1", "gpt-image-1",
])
def test_automatic_default_skips_non_chat_models(defaults_api, non_chat):
    client, factory, _ = defaults_api
    _endpoint(factory, cached=[non_chat, "chat-model"])
    assert client.get("/api/default-chat").json()["model"] == "chat-model"


def test_non_chat_saved_default_falls_back_to_visible_pinned_chat(defaults_api):
    client, factory, defaults = defaults_api
    _endpoint(factory, cached=["text-embedding-3-small", "hidden-chat"],
              pinned=["jina-reranker-v2-base", "pinned-chat"], hidden=["hidden-chat"])
    defaults.update(default_endpoint_id="ep", default_model="text-embedding-3-small")
    assert client.get("/api/default-chat").json()["model"] == "pinned-chat"


def test_no_chat_candidate_leaves_model_empty(defaults_api):
    client, factory, defaults = defaults_api
    _endpoint(factory, cached=["text-embedding-3-small", "hidden-chat"],
              pinned=["jina-reranker-v2-base"], hidden=["hidden-chat"])
    defaults.update(default_endpoint_id="ep", default_model="text-embedding-3-small")
    result = client.get("/api/default-chat").json()
    assert result == {"endpoint_id": "ep", "endpoint_url": "http://127.0.0.1:11434/v1/chat/completions", "model": ""}


def test_valid_explicit_model_survives_stale_catalog(defaults_api):
    client, factory, defaults = defaults_api
    _endpoint(factory, cached=["text-embedding-3-small", "other-chat"])
    defaults.update(default_endpoint_id="ep", default_model="my-custom-chat")
    assert client.get("/api/default-chat").json()["model"] == "my-custom-chat"


def test_model_filter_preserves_owner_scope(defaults_api):
    client, factory, defaults = defaults_api
    _endpoint(factory, owner="bob", endpoint_id="bobs-endpoint", cached=["bobs-chat"])
    _endpoint(factory, cached=["text-embedding-3-small", "alices-chat"])
    defaults.update(default_endpoint_id="bobs-endpoint", default_model="bobs-chat")
    result = client.get("/api/default-chat").json()
    assert result["endpoint_id"] == "ep"
    assert result["model"] == "alices-chat"


def test_disabled_saved_endpoint_clears_stale_model_on_fallback(defaults_api):
    client, factory, defaults = defaults_api
    _endpoint(factory, endpoint_id="disabled-ep", cached=["stale-chat"], is_enabled=False)
    _endpoint(factory, endpoint_id="live-ep", cached=["live-chat"])
    defaults.update(default_endpoint_id="disabled-ep", default_model="stale-chat")
    result = client.get("/api/default-chat").json()
    assert result["endpoint_id"] == "live-ep"
    assert result["model"] == "live-chat"


def test_paired_member_uses_personal_saved_chat_default(defaults_api, monkeypatch):
    client, factory, _ = defaults_api
    _endpoint(factory, cached=["first"])
    _endpoint(factory, endpoint_id="books", cached=["one", "two"])
    _write_user_prefs(client, {"_users": {"alice": {"default_endpoint_id": "books", "default_model": "two"}}})
    monkeypatch.setattr(prefs_routes, "_load_for_user", client.app.state.real_load_for_user)
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="alice", api_token_scopes=["chat"],
    )

    response = client.get("/api/default-chat")
    assert response.status_code == 200
    assert response.json()["endpoint_id"] == "books"
    assert response.json()["model"] == "two"


@pytest.mark.parametrize("share_defaults", [False, True], ids=["share_off", "share_on"])
@pytest.mark.parametrize("shared_endpoint", [False, True], ids=["owned_endpoints", "shared_endpoint"])
def test_paired_admin_falls_back_to_server_default_with_empty_personal_prefs(
    defaults_api, monkeypatch, share_defaults, shared_endpoint,
):
    client, factory, _ = defaults_api
    if shared_endpoint:
        _endpoint(factory, owner=None, endpoint_id="shared-ep", cached=["alpha", "shared-chat"])
        expected_ep, expected_model = "shared-ep", "shared-chat"
    else:
        _endpoint(factory, owner="admin", endpoint_id="first-ep", cached=["first-chat"])
        _endpoint(factory, owner="admin", endpoint_id="second-ep", cached=["alpha", "second-chat"])
        expected_ep, expected_model = "second-ep", "second-chat"

    _write_settings(client, {
        "default_endpoint_id": expected_ep,
        "default_model": expected_model,
        "share_defaults_with_users": share_defaults,
    })
    _write_user_prefs(client, {"_users": {"admin": {}}})
    seen_owners = []

    def spy_load(owner):
        seen_owners.append(owner)
        return client.app.state.real_load_for_user(owner)

    monkeypatch.setattr(prefs_routes, "_load_for_user", spy_load)
    client.app.state.auth_manager.is_admin = lambda owner: owner == "admin"
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="admin", api_token_scopes=["chat"],
    )

    response = client.get("/api/default-chat")
    assert response.status_code == 200
    assert seen_owners == ["admin"]
    assert response.json()["endpoint_id"] == expected_ep
    assert response.json()["model"] == expected_model


def test_paired_admin_personal_override_and_partial_override_precedence(defaults_api, monkeypatch):
    client, factory, _ = defaults_api
    _endpoint(factory, owner="admin", endpoint_id="ep-a", cached=["a-first", "a-second"])
    _endpoint(factory, owner="admin", endpoint_id="ep-b", cached=["b-first", "b-second"])
    _write_settings(client, {
        "default_endpoint_id": "ep-b",
        "default_model": "b-second",
        "share_defaults_with_users": False,
    })
    personal = {"default_endpoint_id": "ep-a", "default_model": "a-second"}

    def load_admin(owner):
        assert owner == "admin"
        return personal

    monkeypatch.setattr(prefs_routes, "_load_for_user", load_admin)
    client.app.state.auth_manager.is_admin = lambda owner: owner == "admin"
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="admin", api_token_scopes=["chat"],
    )

    # Full personal override beats settings.json.
    res = client.get("/api/default-chat").json()
    assert res["endpoint_id"] == "ep-a"
    assert res["model"] == "a-second"

    # Personal endpoint without model does not attach a different global endpoint's model.
    personal.clear()
    personal.update(default_endpoint_id="ep-a")
    res = client.get("/api/default-chat").json()
    assert res["endpoint_id"] == "ep-a"
    assert res["model"] == "a-first"

    # Personal endpoint matching global endpoint inherits global model when personal model is blank.
    personal.clear()
    personal.update(default_endpoint_id="ep-b")
    res = client.get("/api/default-chat").json()
    assert res["endpoint_id"] == "ep-b"
    assert res["model"] == "b-second"

    # Orphaned global model with empty global endpoint does not attach to personal endpoint.
    _write_settings(client, {"default_endpoint_id": "", "default_model": "orphan-model"})
    personal.clear()
    personal.update(default_endpoint_id="ep-a")
    res = client.get("/api/default-chat").json()
    assert res["endpoint_id"] == "ep-a"
    assert res["model"] == "a-first"

    # Orphaned global model with empty personal prefs does not attach to last-resort endpoint.
    personal.clear()
    res = client.get("/api/default-chat").json()
    assert res["endpoint_id"] == "ep-a"
    assert res["model"] == "a-first"

    # Orphaned personal model with blank personal endpoint does not attach to global endpoint.
    _write_settings(client, {
        "default_endpoint_id": "ep-b",
        "default_model": "b-second",
        "share_defaults_with_users": False,
    })
    personal.clear()
    personal.update(default_endpoint_id="", default_model="orphan-personal")
    res = client.get("/api/default-chat").json()
    assert res["endpoint_id"] == "ep-b"
    assert res["model"] == "b-second"


def test_default_chat_ignores_non_string_saved_defaults(defaults_api, monkeypatch):
    client, factory, _ = defaults_api
    _endpoint(factory, owner="admin", endpoint_id="ep-a", cached=["a-first"])
    _write_settings(client, {"default_endpoint_id": 123, "default_model": True})
    _write_user_prefs(client, {"_users": {"admin": {"default_endpoint_id": ["bad"], "default_model": 456}}})
    monkeypatch.setattr(prefs_routes, "_load_for_user", client.app.state.real_load_for_user)
    client.app.state.auth_manager.is_admin = lambda owner: owner == "admin"
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="admin", api_token_scopes=["chat"],
    )

    response = client.get("/api/default-chat")
    assert response.status_code == 200
    assert response.json()["endpoint_id"] == "ep-a"
    assert response.json()["model"] == "a-first"


def test_paired_admin_cannot_reach_other_users_private_endpoint(defaults_api, monkeypatch):
    client, factory, _ = defaults_api
    _endpoint(factory, owner="bob", endpoint_id="bobs-ep", cached=["bobs-chat"])
    _endpoint(factory, owner="admin", endpoint_id="admins-ep", cached=["admins-chat"])
    _write_settings(client, {
        "default_endpoint_id": "bobs-ep",
        "default_model": "bobs-chat",
        "share_defaults_with_users": False,
    })

    def load_admin(owner):
        assert owner == "admin"
        return {}

    monkeypatch.setattr(prefs_routes, "_load_for_user", load_admin)
    client.app.state.auth_manager.is_admin = lambda owner: owner == "admin"
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="admin", api_token_scopes=["chat"],
    )

    response = client.get("/api/default-chat")
    assert response.status_code == 200
    assert response.json()["endpoint_id"] == "admins-ep"
    assert response.json()["model"] == "admins-chat"


@pytest.mark.parametrize("share_defaults", [False, True], ids=["share_off", "share_on"])
def test_paired_member_respects_share_defaults_setting(defaults_api, monkeypatch, share_defaults):
    client, factory, _ = defaults_api
    _endpoint(factory, owner=None, endpoint_id="shared-ep", cached=["alpha", "shared-chat"])
    _endpoint(factory, owner="alice", endpoint_id="alices-ep", cached=["alices-chat"])
    _write_settings(client, {
        "default_endpoint_id": "shared-ep",
        "default_model": "shared-chat",
        "share_defaults_with_users": share_defaults,
    })

    def load_alice(owner):
        assert owner == "alice"
        return {}

    monkeypatch.setattr(prefs_routes, "_load_for_user", load_alice)
    client.app.state.auth_manager.is_admin = lambda owner: owner == "admin"
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="alice", api_token_scopes=["chat"],
    )

    response = client.get("/api/default-chat")
    assert response.status_code == 200
    if share_defaults:
        assert response.json()["endpoint_id"] == "shared-ep"
        assert response.json()["model"] == "shared-chat"
    else:
        assert response.json()["endpoint_id"] == "alices-ep"
        assert response.json()["model"] == "alices-chat"


@pytest.mark.parametrize("member_owns_endpoint", [False, True], ids=["no_owned_ep", "has_owned_ep"])
def test_paired_member_with_share_on_still_cannot_reach_admins_private_endpoint(
    defaults_api, monkeypatch, member_owns_endpoint,
):
    client, factory, _ = defaults_api
    _endpoint(factory, owner="admin", endpoint_id="admins-ep", cached=["admins-chat"])
    if member_owns_endpoint:
        _endpoint(factory, owner="alice", endpoint_id="alices-ep", cached=["alices-chat"])
    _write_settings(client, {
        "default_endpoint_id": "admins-ep",
        "default_model": "admins-chat",
        "share_defaults_with_users": True,
    })

    def load_alice(owner):
        assert owner == "alice"
        return {}

    monkeypatch.setattr(prefs_routes, "_load_for_user", load_alice)
    client.app.state.auth_manager.is_admin = lambda owner: owner == "admin"
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="alice", api_token_scopes=["chat"],
    )

    response = client.get("/api/default-chat")
    assert response.status_code == 200
    if member_owns_endpoint:
        assert response.json()["endpoint_id"] == "alices-ep"
        assert response.json()["model"] == "alices-chat"
    else:
        assert response.json() == {"endpoint_id": "", "endpoint_url": "", "model": ""}


def test_default_chat_still_requires_chat_scope(defaults_api):
    client, _, _ = defaults_api
    client.app.state.identity = dict(
        current_user="api", api_token=True, api_token_owner="alice", api_token_scopes=["todos:read"],
    )
    assert client.get("/api/default-chat").status_code == 403
