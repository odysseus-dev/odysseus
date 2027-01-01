import json

import pytest

import routes.prefs_routes as prefs_routes
from core.optional_json import OptionalJSONError


def test_load_refuses_non_object_prefs_file_without_replacing_it(tmp_path, monkeypatch):
    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(json.dumps(["not", "a", "prefs", "object"]), encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))

    before = prefs_file.read_bytes()
    with pytest.raises(OptionalJSONError):
        prefs_routes._load()
    with pytest.raises(OptionalJSONError):
        prefs_routes._load_for_user("alice")
    assert prefs_file.read_bytes() == before


def test_load_keeps_object_prefs_file(tmp_path, monkeypatch):
    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))

    assert prefs_routes._load_for_user(None) == {"theme": "dark"}
    assert prefs_routes._load_for_user("alice") == {}


def test_named_preference_write_does_not_copy_flat_fallback_consent(tmp_path, monkeypatch):
    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(json.dumps({
        "theme": "light",
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "legacy-single-user", "model": "legacy-model"},
        ],
    }), encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))

    bob = prefs_routes._load_for_user("bob")
    bob["theme"] = "dark"
    prefs_routes._save_for_user("bob", bob)

    raw = prefs_routes._load()
    assert raw["_users"] == {"bob": {"theme": "dark"}}
    assert raw["foreground_fallback_enabled"] is True
    assert raw["foreground_model_fallbacks"][0]["endpoint_id"] == "legacy-single-user"


def test_browser_block_toggle_is_admin_only(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes.prefs_routes import setup_prefs_routes
    import src.tool_security as tool_security

    app = FastAPI()
    app.include_router(setup_prefs_routes())
    monkeypatch.setattr(prefs_routes, "get_current_user", lambda request: "bob")
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: False)

    with TestClient(app) as client:
        response = client.put("/api/prefs/browser_block_adult", json={"value": True})

    assert response.status_code == 403


@pytest.mark.parametrize(
    "key,value",
    [
        ("browser_block_adult", False),
        ("browser_block_ads", False),
        ("browser_home_url", "https://example.com"),
        ("browser_clear_on_close", True),
        ("browser_custom_flag", True),
    ],
)
def test_patch_prefs_rejects_browser_keys_for_non_admins(tmp_path, monkeypatch, key, value):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes.prefs_routes import setup_prefs_routes
    import src.tool_security as tool_security

    prefs_file = tmp_path / "user_prefs.json"
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))
    app = FastAPI()
    app.include_router(setup_prefs_routes())
    monkeypatch.setattr(prefs_routes, "get_current_user", lambda request: "bob")
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: False)

    with TestClient(app) as client:
        response = client.patch("/api/prefs", json={"values": {"theme": "dark", key: value}})

    assert response.status_code == 403
    assert not prefs_file.exists()


def test_patch_prefs_allows_admin_and_validates_browser_home_url(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes.prefs_routes import setup_prefs_routes
    import src.tool_security as tool_security

    prefs_file = tmp_path / "user_prefs.json"
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))
    app = FastAPI()
    app.include_router(setup_prefs_routes())
    monkeypatch.setattr(prefs_routes, "get_current_user", lambda request: "admin")
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: True)

    with TestClient(app) as client:
        bad = client.patch("/api/prefs", json={"values": {"browser_home_url": "javascript:alert(1)"}})
        assert bad.status_code == 400
        ok = client.patch("/api/prefs", json={"values": {"browser_home_url": "example.com", "browser_clear_on_close": 1}})
        assert ok.status_code == 200
        assert ok.json()["values"] == {
            "browser_home_url": "https://example.com",
            "browser_clear_on_close": True,
        }
