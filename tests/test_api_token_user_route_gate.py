import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src import auth_helpers


def _request(*, current_user="api", api_token=True, api_token_owner="alice"):
    return SimpleNamespace(
        state=SimpleNamespace(
            current_user=current_user,
            api_token=api_token,
            api_token_owner=api_token_owner,
        ),
        app=SimpleNamespace(
            state=SimpleNamespace(
                auth_manager=SimpleNamespace(is_configured=True),
            ),
        ),
        client=SimpleNamespace(host="203.0.113.10"),
    )


def test_require_user_rejects_api_token_pseudo_user(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    req = _request()

    with pytest.raises(HTTPException) as exc:
        auth_helpers.require_user(req)

    assert exc.value.status_code == 403


def test_require_authenticated_request_allows_api_token_owner(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    req = _request()

    assert auth_helpers.require_authenticated_request(req) == "alice"


def test_codex_as_owner_can_call_nested_user_routes(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    from routes.codex_routes import _as_owner

    req = _request()

    async def nested_handler(request):
        return auth_helpers.require_user(request)

    assert asyncio.run(_as_owner(req, "alice", nested_handler, req)) == "alice"
    assert req.state.current_user == "api"
    assert req.state.api_token is True


def test_codex_plugin_downloads_use_general_authenticated_gate():
    source = Path("routes/codex_routes.py").read_text(encoding="utf-8")

    assert "require_authenticated_request" in source
    assert source.count("require_authenticated_request(request)") == 2


@pytest.mark.parametrize("scope", ["todos:read", "chat"])
@pytest.mark.parametrize("path", ["/api/gallery/library", "/api/documents/library", "/api/editor-drafts", "/api/signatures"])
def test_routes_without_a_token_scope_refuse_tokens(path, scope):
    """These used the shared name "api" as an owner, so tokens of different people shared a store."""
    from routes import editor_draft_routes, signature_routes
    from routes.document import document_routes
    from routes.gallery import gallery_routes

    app = FastAPI()

    @app.middleware("http")
    async def as_token(request, call_next):
        request.state.current_user, request.state.api_token = "api", True
        request.state.api_token_owner, request.state.api_token_scopes = "alice", [scope]
        return await call_next(request)

    app.include_router(gallery_routes.setup_gallery_routes())
    app.include_router(document_routes.setup_document_routes(None))
    app.include_router(editor_draft_routes.setup_editor_draft_routes())
    app.include_router(signature_routes.setup_signature_routes())
    assert TestClient(app).get(path).status_code == 403


def test_a_chat_token_gets_no_workspace_from_its_message(tmp_path):
    from routes.chat_routes import _resolve_workspace_from_message_path

    assert _resolve_workspace_from_message_path(_request(), f"read the file {tmp_path}/notes.txt") == ("", "")
