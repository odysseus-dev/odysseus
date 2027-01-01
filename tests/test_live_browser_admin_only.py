from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from routes.live_browser.live_browser_routes import setup_live_browser_routes


def client(user):
    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(
        is_configured=True, is_admin=lambda name: name == "admin", get_username_for_token=lambda token: user)

    @app.middleware("http")
    async def sign_in(request: Request, call_next):
        request.state.current_user = user
        return await call_next(request)

    app.include_router(setup_live_browser_routes())
    return TestClient(app)


def test_the_shared_browser_is_for_administrators(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    routes = [(method, route.path) for route in setup_live_browser_routes().routes for method in route.methods]
    assert len(routes) > 10
    user = client("someone")
    for method, path in routes:
        assert user.request(method, path, json={} if method == "POST" else None).status_code == 403, path
    assert client("admin").get("/api/live-browser/status").status_code == 200
