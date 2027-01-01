"""The image editor follows an account's list of allowed models, like the image tools in a chat.

bob may use cheap-image and carol has no list. The administrator chose house-image and house-edit
for everybody. The image server only records which model it is asked for.
"""
import base64
import io
import json
import re

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from PIL import Image

import routes.gallery.gallery_routes as gallery
from core.auth import AuthManager
from core.database import ModelEndpoint

OPERATIONS = ["inpaint", "replace-background", "outpaint", "extend", "harmonize"]
SERVER = "http://10.9.9.9:8188/v1"


def _picture():
    output = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


@pytest.fixture(scope="module")
def accounts(tmp_path_factory):
    accounts = AuthManager(str(tmp_path_factory.mktemp("accounts") / "auth.json"))
    accounts.setup("alice", "alice-password-1234")
    accounts.create_user("bob", "bob-password-12345", is_admin=False)
    accounts.create_user("carol", "carol-password-1234", is_admin=False)
    accounts.set_privileges("bob", {"allowed_models": ["cheap-image"], "allowed_models_restricted": True})
    return accounts


@pytest.fixture
def editor(monkeypatch, accounts):
    """Send an operation of the image editor; returns the answer and the models that the server was asked for."""
    monkeypatch.setattr("core.auth.get_auth_manager", lambda *args, **options: accounts)
    monkeypatch.setattr("src.model_policy.auth_disabled", lambda: False)
    monkeypatch.setattr("src.editor_image_settings.load_settings", lambda: {
        "image_model": "house-image", "image_edit_model": "house-edit"})
    own = {}
    monkeypatch.setattr("src.editor_image_settings.get_user_setting", lambda key, owner="", default=None: (
        own.get(key, default) if owner == "bob" else default))
    monkeypatch.setattr("src.ai_interaction._resolve_model", lambda spec, owner=None: (
        SERVER + "/chat/completions", spec.partition("@")[0], {}))
    server = ModelEndpoint(id="images", name="images", base_url=SERVER, api_key="k", model_type="image", is_enabled=True)
    monkeypatch.setattr(gallery, "_first_visible_image_endpoint", lambda *args: server)
    monkeypatch.setattr(gallery, "_visible_image_endpoint_for_base", lambda *args: server)
    asked = []

    def image_server(request):
        if request.url.path.endswith("/harmonize"):
            return httpx.Response(404)  # an older server, which only has the routes that take a model
        if request.headers["content-type"].startswith("application/json"):
            asked.append(json.loads(request.content).get("model", ""))
        else:
            asked.extend(name.decode() for name in re.findall(rb'name="model"\r\n\r\n([^\r]*)\r\n', request.content))
        return httpx.Response(200, json={"data": [{"b64_json": _picture()}]})

    monkeypatch.setattr("src.url_safety.SafeAsyncTransport", lambda **options: httpx.MockTransport(image_server))
    app = FastAPI()
    app.state.auth_manager = accounts

    @app.middleware("http")
    async def sign_in(request: Request, call_next):
        request.state.current_user = request.headers["x-account"]
        return await call_next(request)

    app.include_router(gallery.setup_gallery_routes())
    client = TestClient(app)

    def send(operation, account="bob", settings=None, **body):
        own.update(settings or {})
        asked.clear()
        answer = client.post(f"/api/image/{operation}", headers={"x-account": account}, json={
            "image": _picture(), "mask": _picture(), "prompt": "a hat", **body})
        return answer, [name for name in asked if name]

    return send


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_model_that_is_not_on_the_list_is_refused(editor, operation):
    answer, asked = editor(operation, _model="forbidden-image")
    assert answer.status_code == 403
    assert answer.json()["detail"] == "Your account is not allowed to use model 'forbidden-image'."
    assert asked == []


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("account, model", [
    ("bob", "cheap-image"), ("bob", "house-image"), ("bob", "house-edit"), ("carol", "forbidden-image")])
def test_an_allowed_model_and_the_administrators_choice_work(editor, operation, account, model):
    answer, asked = editor(operation, account, _model=model)
    assert answer.status_code == 200, answer.text
    assert asked == [model]


@pytest.mark.parametrize("operation", OPERATIONS)
def test_without_a_named_model_the_image_server_decides(editor, operation):
    answer, asked = editor(operation)
    assert answer.status_code == 200, answer.text
    assert asked == []


def test_the_other_field_for_a_model_is_checked_too(editor):
    answer, asked = editor("inpaint", model="forbidden-image")
    assert (answer.status_code, asked) == (403, [])


@pytest.mark.parametrize("chosen, status, asked", [
    ({}, 200, ["house-edit"]),
    ({"image_edit_model": "cheap-image@images"}, 200, ["cheap-image"]),
    ({"image_edit_model": "forbidden-image@images"}, 403, []),
])
def test_the_saved_image_settings_follow_the_same_rule(editor, chosen, status, asked):
    answer, used = editor("inpaint", settings=chosen, _use_image_settings=True, _model="ignored")
    assert (answer.status_code, used) == (status, asked)


@pytest.mark.parametrize("account, body, status, asked", [
    ("bob", {}, 403, []),
    ("bob", {"model": "cheap-image"}, 403, []),
    ("bob", {"_model": "cheap-image"}, 200, ["cheap-image"]),
    ("carol", {}, 200, ["gpt-image-1"]),
])
def test_the_default_model_of_an_openai_server_is_checked_too(editor, monkeypatch, account, body, status, asked):
    server = ModelEndpoint(id="openai", name="openai", base_url="https://api.openai.com/v1", api_key="k",
                           model_type="image", is_enabled=True)
    monkeypatch.setattr(gallery, "_first_visible_image_endpoint", lambda *args: server)
    answer, used = editor("inpaint", account, **body)
    assert (answer.status_code, used) == (status, asked)


def test_the_administrators_choice_covers_the_default_model(editor, monkeypatch):
    server = ModelEndpoint(id="openai", name="openai", base_url="https://api.openai.com/v1", api_key="k",
                           model_type="image", is_enabled=True)
    monkeypatch.setattr(gallery, "_first_visible_image_endpoint", lambda *args: server)
    monkeypatch.setattr("src.editor_image_settings.load_settings", lambda: {"image_model": "gpt-image-1"})
    answer, used = editor("inpaint")
    assert (answer.status_code, used) == (200, ["gpt-image-1"])
