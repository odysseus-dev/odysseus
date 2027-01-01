"""Changing a folder label follows the session's chat permissions."""

from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from routes import session_routes
from tests.helpers.database import disposable_database


@pytest.mark.parametrize(
    "scope,owner,status",
    [
        pytest.param(None, "alice", 200, id="signed-in"),
        pytest.param("chat", "alice", 200, id="chat-client"),
        pytest.param("todos:read", "alice", 403, id="unrelated-scope"),
        pytest.param("chat", "bob", 404, id="other-owner"),
    ],
)
def test_folder_label_follows_the_chat(monkeypatch, tmp_path, scope, owner, status):
    app = FastAPI()

    @app.middleware("http")
    async def identify(request, call_next):
        request.state.current_user = "api" if scope else "alice"
        if scope:
            request.state.api_token = True
            request.state.api_token_owner = "alice"
            request.state.api_token_scopes = [scope]
        return await call_next(request)

    with disposable_database(tmp_path) as store:
        monkeypatch.setattr(session_routes, "SessionLocal", store)
        # setup_session_routes registers endpoints on a module-level router.
        router = APIRouter(prefix="/api", dependencies=session_routes.router.dependencies)
        monkeypatch.setattr(session_routes, "router", router)
        with store() as db:
            db.add(session_routes.DbSession(
                id="chat", owner=owner, name="Notes", folder="Inbox",
                model="fixture", endpoint_url="https://example.test",
            ))
            db.commit()

        manager = SimpleNamespace(get_session=lambda sid: SimpleNamespace(id=sid))
        app.include_router(session_routes.setup_session_routes(manager, {}))
        with TestClient(app) as client:
            response = client.patch("/api/session/chat", data={"folder": "Reading"})
        assert response.status_code == status, response.text
        if status == 200:
            assert response.json()["folder"] == "Reading"

        with store() as db:
            chat = db.get(session_routes.DbSession, "chat")
            assert chat.owner == owner
            assert chat.folder == ("Reading" if status == 200 else "Inbox")
