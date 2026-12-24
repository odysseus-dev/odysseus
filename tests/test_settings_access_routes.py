"""Server contracts behind Settings scope presentation.

`/api/auth/status` reports whether the caller may change server-wide settings
(`can_manage_settings`) and whether accounts exist at all (`auth_enabled`).
These mirror `require_admin()`: an explicit AUTH_ENABLED=false operator may
manage settings although `is_admin` stays false. They are presentation hints;
the write routes keep authorizing on their own.

`PATCH /api/prefs` writes several of the caller's preferences in one store
write so paired values (endpoint and model) cannot be half applied.
"""

import json

import pytest

import routes.prefs_routes as prefs_routes


class _AuthManager:
    is_configured = True
    signup_enabled = False

    def get_username_for_token(self, token):
        return {"admin-token": "admin", "user-token": "user"}.get(token)

    def is_admin(self, user):
        return user == "admin"

    def status(self, token):
        username = self.get_username_for_token(token)
        return {
            "configured": True,
            "authenticated": username is not None,
            "username": username,
            "is_admin": self.is_admin(username) if username else False,
        }

    def get_privileges(self, username):
        return {}


@pytest.fixture
def auth_client(monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from routes import auth_routes

    monkeypatch.setattr(auth_routes, "migrate_from_settings", lambda: None)
    app = fastapi.FastAPI()
    app.include_router(auth_routes.setup_auth_routes(_AuthManager()))
    return TestClient(app)


@pytest.mark.parametrize(
    ("auth_env", "token", "expected"),
    [
        ("true", "admin-token", {"auth_enabled": True, "can_manage_settings": True, "is_admin": True}),
        ("true", "user-token", {"auth_enabled": True, "can_manage_settings": False, "is_admin": False}),
        ("true", None, {"auth_enabled": True, "can_manage_settings": False, "is_admin": False}),
        ("false", None, {"auth_enabled": False, "can_manage_settings": True, "is_admin": False}),
    ],
)
def test_status_reports_settings_access_like_require_admin(auth_client, monkeypatch, auth_env, token, expected):
    monkeypatch.setenv("AUTH_ENABLED", auth_env)
    if token:
        auth_client.cookies.set("odysseus_session", token)
    body = auth_client.get("/api/auth/status").json()
    assert {key: body[key] for key in expected} == expected


def test_status_access_hint_does_not_grant_settings_writes(auth_client, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    auth_client.cookies.set("odysseus_session", "user-token")
    assert auth_client.get("/api/auth/status").json()["can_manage_settings"] is False
    assert auth_client.post("/api/auth/settings", json={"default_model": "x"}).status_code == 403


def test_get_settings_authorization_and_explicit_schema_matrix(monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from routes import auth_routes
    from src.settings import DEFAULT_SETTINGS
    from src.settings_scrub import USER_SETTINGS_ALLOWLIST

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(auth_routes, "migrate_from_settings", lambda: None)
    sample = dict(DEFAULT_SETTINGS)
    sample.update({
        "smtp_host": "mail.internal.corp",
        "imap_user": "ceo@internal.corp",
        "email_writing_style": "Private signoff",
        "reminder_email_to": "ops@internal.corp",
        "reminder_ntfy_topic": "private-ops-alerts",
        "tool_path_extra_roots": ["/srv/private"],
        "search_url": "http://10.0.0.55:8080",
        "custom_webhook_url": "https://hooks.internal.corp?token=secret",
        "brave_api_key": "BSA-secret",
    })
    monkeypatch.setattr(auth_routes, "_load_settings", lambda: dict(sample))

    app = fastapi.FastAPI()

    @app.middleware("http")
    async def inject_token_flag(request, call_next):
        if request.headers.get("X-Delegated") == "1":
            request.state.api_token = True
            request.state.api_token_owner = "admin"
            request.state.api_token_scopes = ["chat"]
        return await call_next(request)

    app.include_router(auth_routes.setup_auth_routes(_AuthManager()))
    client = TestClient(app)

    # 1. Unauthenticated caller -> 401
    assert client.get("/api/auth/settings").status_code == 401

    # 2. Delegated API token -> 403
    assert client.get("/api/auth/settings", headers={"X-Delegated": "1"}).status_code == 403

    # 3. Authenticated non-admin -> explicit allowlisted schema only
    client.cookies.set("odysseus_session", "user-token")
    r_user = client.get("/api/auth/settings")
    assert r_user.status_code == 200
    body_user = r_user.json()
    assert set(body_user.keys()).issubset(USER_SETTINGS_ALLOWLIST)
    assert "keybinds" in body_user
    for forbidden in (
        "smtp_host", "imap_user", "email_writing_style", "reminder_email_to",
        "reminder_ntfy_topic", "tool_path_extra_roots", "search_url",
        "custom_webhook_url", "brave_api_key", "tool_approval_mode",
        "reminder_webhook_integration_id",
    ):
        assert forbidden not in body_user
    assert "reminder_ntfy_topic" not in USER_SETTINGS_ALLOWLIST

    # 4. Admin -> full settings
    client.cookies.set("odysseus_session", "admin-token")
    r_admin = client.get("/api/auth/settings")
    assert r_admin.status_code == 200
    body_admin = r_admin.json()
    assert body_admin["smtp_host"] == "mail.internal.corp"
    # The admin-only approval gate field. Harness V2 retired the environment switch,
    # so the field reports the retirement (tests/test_retired_settings_interfaces.py).
    assert "tool_approval_gate_env_retired" in body_admin

    # 5. AUTH_ENABLED=false -> full settings without cookie
    client.cookies.clear()
    monkeypatch.setenv("AUTH_ENABLED", "false")
    r_local = client.get("/api/auth/settings")
    assert r_local.status_code == 200
    assert r_local.json()["smtp_host"] == "mail.internal.corp"


def test_get_settings_non_admin_receives_frontend_display_defaults(monkeypatch):
    """Regular users need the non-secret defaults the UI reads from this route:
    search provider label, email reminder bell and Deep Research defaults."""
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from routes import auth_routes
    from src.settings import DEFAULT_SETTINGS

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(auth_routes, "migrate_from_settings", lambda: None)
    sample = dict(DEFAULT_SETTINGS)
    expected = {
        "search_provider": "brave",
        "reminder_channel": "email",
        "research_endpoint_id": "ep-research",
        "research_model": "qwen3:8b",
    }
    sample.update(expected)
    sample["reminder_ntfy_topic"] = "private-ops-alerts"
    monkeypatch.setattr(auth_routes, "_load_settings", lambda: dict(sample))

    app = fastapi.FastAPI()
    app.include_router(auth_routes.setup_auth_routes(_AuthManager()))
    client = TestClient(app)
    client.cookies.set("odysseus_session", "user-token")

    r_user = client.get("/api/auth/settings")
    assert r_user.status_code == 200
    body_user = r_user.json()
    for key, value in expected.items():
        assert body_user.get(key) == value
    assert "reminder_ntfy_topic" not in body_user


@pytest.fixture
def prefs_client(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(json.dumps({"_users": {
        "alice": {"theme": "light", "default_model": "old-model"},
        "bob": {"default_model": "bob-model"},
    }}), encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))
    current = {"user": "alice"}
    monkeypatch.setattr(prefs_routes, "get_current_user", lambda request: current["user"])
    app = fastapi.FastAPI()
    app.include_router(prefs_routes.setup_prefs_routes())
    return TestClient(app), prefs_file, current


def test_patch_prefs_writes_pairs_and_removals_for_the_caller_only(prefs_client):
    client, prefs_file, _ = prefs_client
    response = client.patch("/api/prefs", json={"values": {
        "default_endpoint_id": "ep-beta",
        "default_model": "beta-chat",
        "theme": None,
    }})
    assert response.status_code == 200
    assert response.json() == {"values": {
        "default_endpoint_id": "ep-beta",
        "default_model": "beta-chat",
        "theme": None,
    }}
    stored = json.loads(prefs_file.read_text())["_users"]
    assert stored["alice"] == {"default_model": "beta-chat", "default_endpoint_id": "ep-beta"}
    assert stored["bob"] == {"default_model": "bob-model"}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"values": {}},
        {"values": ["default_model"]},
        {"values": {"": "x"}},
        {"values": {f"k{i}": i for i in range(prefs_routes._MAX_PATCH_KEYS + 1)}},
    ],
)
def test_patch_prefs_rejects_malformed_bodies_without_writing(prefs_client, body):
    client, prefs_file, _ = prefs_client
    before = prefs_file.read_text()
    assert client.patch("/api/prefs", json=body).status_code == 400
    assert prefs_file.read_text() == before


def test_patch_prefs_with_auth_disabled_keeps_other_users(prefs_client):
    client, prefs_file, current = prefs_client
    current["user"] = None
    assert client.patch("/api/prefs", json={"values": {"default_model": "solo"}}).status_code == 200
    stored = json.loads(prefs_file.read_text())["_users"]
    assert stored["alice"]["default_model"] == "solo"
    assert stored["bob"] == {"default_model": "bob-model"}
