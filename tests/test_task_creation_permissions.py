"""A daily task can be scheduled from an interactive session."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.task import task_routes
from tests.helpers.database import disposable_database


@pytest.mark.parametrize(
    "scope,status",
    [
        pytest.param(None, 200, id="signed-in"),
        pytest.param("chat", 403, id="chat-client"),
        pytest.param("memory:write", 403, id="memory-client"),
    ],
)
def test_task_creation_requires_interactive_access(monkeypatch, tmp_path, scope, status):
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
        monkeypatch.setattr(task_routes, "SessionLocal", store)
        app.include_router(task_routes.setup_task_routes(None))
        task = {
            "name": "Reading list",
            "prompt": "Summarize my reading list.",
            "schedule": "daily",
            "scheduled_time": "09:00",
        }
        with TestClient(app) as client:
            response = client.post("/api/tasks", json=task)
        assert response.status_code == status, response.text

        with store() as db:
            rows = db.query(task_routes.ScheduledTask).all()
            if status == 200:
                (saved,) = rows
                assert saved.id == response.json()["id"]
                assert saved.owner == "alice"
                assert saved.schedule == "daily"
            else:
                assert rows == []
