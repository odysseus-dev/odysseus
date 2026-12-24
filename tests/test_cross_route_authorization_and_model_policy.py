"""Regression tests for cross-route delegated-token boundaries, unified
allowed_models policy, model observability authorization, upload oracle closure,
app_api path canonicalization, and package-install CSRF protection."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from core.auth import AuthManager


def test_allowed_models_policy_enforced_across_chat_research_compare_tasks_and_tools(tmp_path, monkeypatch):
    """Model selection policy applies consistently across routes."""
    from routes.chat_helpers import _enforce_chat_privileges
    from routes.compare.compare_routes import setup_compare_routes
    from routes.research.research_routes import setup_research_routes
    from routes.task.task_routes import setup_task_routes
    from src.agent_tools.model_interaction_tools import ask_teacher, chat_with_model

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("bob", "BobPass12345!", is_admin=False)
    mgr.set_privileges("bob", {
        "allowed_models": ["cheap-mini"],
        "allowed_models_restricted": True,
        "block_all_models": False,
    })
    monkeypatch.setattr("core.auth.get_auth_manager", lambda *a, **kw: mgr)
    monkeypatch.setattr("src.model_policy.auth_disabled", lambda: False)

    # 1. Chat helper rejects empty model and disallowed model, allows case-variant match:
    req_bob = SimpleNamespace(
        state=SimpleNamespace(current_user="bob", api_token=False),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=mgr)),
    )
    with pytest.raises(HTTPException) as exc:
        _enforce_chat_privileges(req_bob, SimpleNamespace(model=""))
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        _enforce_chat_privileges(req_bob, SimpleNamespace(model="forbidden-opus"))
    assert exc.value.status_code == 403
    # Allowed model with different case/whitespace succeeds:
    _enforce_chat_privileges(req_bob, SimpleNamespace(model=" CHEAP-MINI "))

    # 2. chat_with_model and ask_teacher reject disallowed models:
    monkeypatch.setattr(
        "src.ai_interaction._resolve_model",
        lambda spec, owner=None: ("http://llm/v1/chat/completions", "forbidden-opus", {}),
    )
    llm_mock = AsyncMock(return_value="should-not-run")
    monkeypatch.setattr("src.llm_core.llm_call_async", llm_mock)
    res_chat = asyncio.run(chat_with_model("forbidden-opus\nhello", owner="bob"))
    assert res_chat["exit_code"] == 1
    assert "not allowed" in res_chat["error"].lower()
    res_teacher = asyncio.run(ask_teacher("forbidden-opus\nhelp", owner="bob"))
    assert res_teacher["exit_code"] == 1
    assert llm_mock.await_count == 0

    # 3. POST /api/research/start rejects disallowed model:
    fake_rh = MagicMock()
    monkeypatch.setattr(
        "routes.research.research_routes.resolve_endpoint",
        lambda role, owner=None: ("http://llm/v1/chat/completions", "cheap-mini", {}),
    )
    app = FastAPI()
    app.state.auth_manager = mgr

    @app.middleware("http")
    async def inject_bob(request, call_next):
        request.state.current_user = "bob"
        request.state.api_token = False
        return await call_next(request)

    app.include_router(setup_research_routes(fake_rh))
    app.include_router(setup_compare_routes(MagicMock()))
    app.include_router(setup_task_routes(MagicMock()))
    client = TestClient(app)

    r_res = client.post("/api/research/start", json={"query": "test", "model": "forbidden-opus"})
    assert r_res.status_code == 403
    assert fake_rh.start_research.call_count == 0

    # 4. POST /api/compare/start rejects disallowed model:
    r_cmp = client.post("/api/compare/start", data={
        "prompt": "hi", "model_a": "cheap-mini", "model_b": "forbidden-opus",
        "endpoint_a": "http://x", "endpoint_b": "http://y",
    })
    assert r_cmp.status_code == 403

    # 5. POST /api/tasks rejects disallowed model:
    r_task = client.post("/api/tasks", json={
        "name": "t", "prompt": "do x", "task_type": "llm",
        "trigger_type": "schedule", "schedule": "daily", "scheduled_time": "09:00",
        "model": "forbidden-opus",
    })
    assert r_task.status_code == 403


@pytest.fixture
def limited_bob(tmp_path, monkeypatch):
    """bob may use cheap-mini only. Every model name resolves to itself, and model calls are counted."""
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("bob", "BobPass12345!", is_admin=False)
    mgr.set_privileges("bob", {"allowed_models": ["cheap-mini"], "allowed_models_restricted": True})
    monkeypatch.setattr("core.auth.get_auth_manager", lambda *a, **kw: mgr)
    monkeypatch.setattr("src.model_policy.auth_disabled", lambda: False)
    monkeypatch.setattr("src.ai_interaction._resolve_model",
                        lambda spec, owner=None, model_type=None: ("http://llm/v1/chat/completions", spec, {}))
    llm = AsyncMock(return_value="ok")
    monkeypatch.setattr("src.llm_core.llm_call_async", llm)
    monkeypatch.setattr("src.ai_interaction.llm_call_async", llm, raising=False)
    return llm


@pytest.mark.asyncio
async def test_a_pipeline_uses_only_allowed_models(limited_bob):
    from src.ai_interaction import do_pipeline

    refused = await do_pipeline("cheap-mini | list\nforbidden-opus | improve", owner="bob")
    assert "not allowed to use model 'forbidden-opus'" in refused["error"]
    limited_bob.assert_not_awaited()
    assert (await do_pipeline("cheap-mini | list", owner="bob"))["final_output"] == "ok"
    assert (await do_pipeline("forbidden-opus | list", owner="admin"))["final_output"] == "ok"


def test_a_character_prompt_uses_only_allowed_models(limited_bob, monkeypatch):
    import routes.preset_routes as preset_routes

    monkeypatch.setattr(preset_routes, "effective_user", lambda request: "bob")
    monkeypatch.setattr(preset_routes, "is_delegated_credential", lambda request: False)
    app = FastAPI()
    app.include_router(preset_routes.setup_preset_routes(MagicMock()))
    client = TestClient(app)
    refused = client.post("/api/presets/expand", json={"name": "Ada", "model": "forbidden-opus"}).json()
    assert refused == {"success": False, "message": "Your account is not allowed to use model 'forbidden-opus'."}
    limited_bob.assert_not_awaited()
    assert client.post("/api/presets/expand", json={"name": "Ada", "model": "cheap-mini"}).json()["success"] is True


@pytest.mark.asyncio
async def test_a_named_image_model_must_be_allowed_and_the_configured_one_always_is(limited_bob, monkeypatch, tmp_path):
    import httpx

    from src import ai_interaction, settings

    monkeypatch.setattr(settings, "load_settings", lambda: {"image_model": "house-image", "image_gen_enabled": True})
    monkeypatch.setattr(settings, "get_user_setting", lambda key, owner="", default=None: (
        "house-image" if key == "image_model" else default))
    sent = []

    def refuse(request):
        sent.append(json.loads(request.content)["model"])
        return httpx.Response(500, json={"error": {"message": "stop here"}})

    monkeypatch.setattr("src.url_safety.image_http_client",
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    refused = await ai_interaction.do_generate_image("a cat\nforbidden-image", owner="bob")
    assert "not allowed to use model 'forbidden-image'" in refused["error"]
    assert sent == []
    await ai_interaction.do_generate_image("a cat", owner="bob")
    assert set(sent) == {"house-image"}

    picture = tmp_path / "cat.png"
    picture.write_bytes(b"x")
    refused = await ai_interaction.do_edit_image("add a hat", str(picture), model_spec="forbidden-image", owner="bob")
    assert "not allowed to use model 'forbidden-image'" in refused["error"]


def test_a_skill_audit_uses_only_allowed_models(limited_bob):
    from services.skills.model_selection import resolve_audit_models

    with pytest.raises(ValueError, match="not allowed to use model 'forbidden-opus'"):
        resolve_audit_models(owner="bob", model_spec="forbidden-opus")


def test_model_observability_auth_blocks_non_admin_hwfit_vllm_recipes_and_wrong_scope_tools(tmp_path, monkeypatch):
    """Model observability and recipe lookup enforce operator scope."""
    from routes.cookbook_routes import setup_cookbook_routes
    from routes.model_routes import setup_model_routes
    from src.agent_tools.model_interaction_tools import list_models

    # 1. Non-admin list_models('hardware') is blocked without calling do_app_api:
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: owner == "admin")
    app_api_mock = AsyncMock(return_value={"exit_code": 0})
    monkeypatch.setattr("src.tools.system.do_app_api", app_api_mock)
    out = asyncio.run(list_models("hardware", owner="bob"))
    assert out["exit_code"] == 1
    assert "admin" in out["error"].lower()
    assert app_api_mock.await_count == 0

    # 2. vllm-recipe routes require admin; GET /api/tools rejects wrong-scope tokens:
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("bob", "BobPass12345!", is_admin=False)

    app = FastAPI()
    app.state.auth_manager = mgr

    @app.middleware("http")
    async def inject_mode(request, call_next):
        mode = request.headers.get("X-Mode", "bob")
        if mode == "bob":
            request.state.current_user = "bob"
            request.state.api_token = False
        elif mode == "wrong-token":
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = "admin"
            request.state.api_token_scopes = ["todos:read"]
        elif mode == "chat-token":
            request.state.current_user = "api"
            request.state.api_token = True
            request.state.api_token_owner = "admin"
            request.state.api_token_scopes = ["chat"]
        return await call_next(request)

    app.include_router(setup_cookbook_routes())
    app.include_router(setup_model_routes(MagicMock()))
    client = TestClient(app)

    assert client.get("/api/cookbook/vllm-recipe-manifest", headers={"X-Mode": "bob"}).status_code == 403
    assert client.get("/api/cookbook/vllm-recipe?repo=org/model", headers={"X-Mode": "bob"}).status_code == 403
    assert client.get("/api/tools", headers={"X-Mode": "wrong-token"}).status_code == 403
    assert client.get("/api/tools", headers={"X-Mode": "chat-token"}).status_code == 200


def test_cross_route_delegated_token_rejected_without_scope(monkeypatch):
    """Research actions require delegated grants and matching ownership."""
    from routes.compare.compare_routes import setup_compare_routes
    from routes.preset_routes import setup_preset_routes
    from routes.research.research_routes import setup_research_routes
    from routes.task.task_routes import setup_task_routes

    app = FastAPI()

    @app.middleware("http")
    async def inject_wrong_token(request, call_next):
        request.state.current_user = "api"
        request.state.api_token = True
        request.state.api_token_owner = "alice"
        request.state.api_token_scopes = ["todos:read"]
        return await call_next(request)

    app.include_router(setup_research_routes(MagicMock()))
    app.include_router(setup_task_routes(MagicMock()))
    app.include_router(setup_compare_routes(MagicMock()))
    app.include_router(setup_preset_routes(MagicMock()))
    client = TestClient(app)

    assert client.get("/api/research/library").status_code == 403
    assert client.get("/api/research/active").status_code == 403
    assert client.get("/api/tasks/onboarding").status_code == 403
    assert client.post("/api/compare/start", data={"prompt": "x", "model_a": "a", "model_b": "b"}).status_code == 403
    assert client.post("/api/presets/expand", json={"prompt": "hi"}).status_code == 403


def test_upload_put_vision_eliminates_wrong_scope_existence_oracle(tmp_path, monkeypatch):
    """Upload queries enforce delegated grants and owner scope."""
    from routes.upload_routes import setup_upload_routes
    from src.upload_handler import UploadHandler, _build_upload_id

    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    handler = UploadHandler(base_dir=str(tmp_path), upload_dir=str(upload_dir))
    valid_id = _build_upload_id("secret.png")
    missing_id = _build_upload_id("missing.png")
    (upload_dir / valid_id).write_bytes(b"\x89PNG\r\n\x1a\n")
    (upload_dir / "uploads.json").write_text(json.dumps({
        "alice:deadbeef": {
            "id": valid_id, "name": "secret.png", "mime": "image/png",
            "hash": "deadbeef", "owner": "alice", "path": str(upload_dir / valid_id),
        }
    }))

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    monkeypatch.setattr("routes.upload_routes.auth_disabled", lambda: False)

    app = FastAPI()
    app.state.auth_manager = mgr

    @app.middleware("http")
    async def inject_token(request, call_next):
        request.state.current_user = "api"
        request.state.api_token = True
        request.state.api_token_owner = "alice"
        request.state.api_token_scopes = ["todos:read"]
        return await call_next(request)

    router, _ = setup_upload_routes(handler)
    app.include_router(router)
    client = TestClient(app)

    assert client.put(f"/api/upload/{valid_id}/vision", json={"text": "x"}).status_code == 403
    assert client.put(f"/api/upload/{missing_id}/vision", json={"text": "x"}).status_code == 403


def test_app_api_path_canonicalization_blocks_traversal_and_encoding_bypasses(monkeypatch):
    """App API validates and authorizes canonical paths."""
    from src.tools.system import do_app_api

    called = []

    class _FailClient:
        def __init__(self, *a, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            pass
        async def request(self, *a, **kw):
            called.append((a, kw))
            raise AssertionError("Blocked path must never issue outbound HTTP request")

    monkeypatch.setattr("httpx.AsyncClient", _FailClient)

    bypass_payloads = [
        {"action": "call", "method": "GET", "path": "/api/foo/../auth/users"},
        {"action": "call", "method": "GET", "path": "//api/auth/users"},
        {"action": "call", "method": "GET", "path": "/%61pi/auth/users"},
        {"action": "call", "method": "GET", "path": "/api/%2e%2e/api/auth/users"},
        {"action": "call", "method": "POST", "path": "//api//tools"},
        {"action": "call", "method": "POST", "path": "/api/cookbook/packages/install?foo=1"},
        {"action": "call", "method": "GET", "path": "/api\\auth\\users"},
    ]
    for payload in bypass_payloads:
        res = asyncio.run(do_app_api(json.dumps(payload), owner="admin"))
        assert res["exit_code"] == 1, f"Expected block for {payload}, got {res}"
    assert called == []


def test_cookbook_package_install_and_rebuild_reject_cross_site_csrf(tmp_path):
    """Cookbook package operations enforce browser request origin policy."""
    from routes.shell_routes import setup_shell_routes

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")

    app = FastAPI()
    app.state.auth_manager = mgr

    @app.middleware("http")
    async def inject_admin(request, call_next):
        request.state.current_user = "admin"
        request.state.api_token = False
        return await call_next(request)

    app.include_router(setup_shell_routes())
    client = TestClient(app)

    r_install = client.post(
        "/api/cookbook/packages/install",
        json={"pip": "playwright"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r_install.status_code == 403

    r_rebuild = client.post(
        "/api/cookbook/rebuild-engine",
        json={"engine": "llamacpp"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r_rebuild.status_code == 403
