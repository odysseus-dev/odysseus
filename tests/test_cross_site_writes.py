"""Another website must not be able to act through the user's browser."""
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from core.middleware import RejectCrossSiteWritesMiddleware

EVIL = "https://evil.example"


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    app.add_middleware(RejectCrossSiteWritesMiddleware, allowed_origins=["https://friend.example/"])

    @app.api_route("/x", methods=["GET", "POST"])
    async def endpoint(request: Request):
        return {"ok": True}

    return TestClient(app, base_url="http://box:7000")


@pytest.mark.parametrize("headers", [
    {"Origin": EVIL},
    {"Origin": "null"},
    {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "cross-site"},
])
def test_other_websites_are_refused(client, headers):
    response = client.post("/x", headers=headers)
    assert response.status_code == 403
    assert "ALLOWED_ORIGINS" in response.json()["detail"]
    assert client.get("/x", headers=headers).status_code == 200


@pytest.mark.parametrize("headers", [
    {},
    {"Origin": "http://box:7000"},
    {"Origin": "https://ody.example", "Sec-Fetch-Site": "same-origin"},
    {"Origin": "https://ody.example", "X-Forwarded-Host": "ody.example"},
    {"Origin": "https://friend.example", "Sec-Fetch-Site": "cross-site"},
    {"Origin": EVIL, "Authorization": "Bearer ody_x"},
])
def test_the_app_itself_scripts_and_allowed_sites_still_work(client, headers):
    assert client.post("/x", headers=headers).status_code == 200
