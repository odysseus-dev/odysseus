"""Editor sampling settings at the direct provider request boundary."""

import asyncio
import json

import pytest

from core import database
from src import editor_agent_model
from src import model_customization as mc
from tests.helpers.sqlite_db import make_temp_sqlite

DESK = "http://192.168.1.20:8080/v1"          # local-openai
DESK_CHAT = DESK + "/chat/completions"
MODEL = "qwen3-coder"
SAMPLING = {"top_k": 40, "min_p": 0.05, "repeat_penalty": 1.1, "top_p": 0.9}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "STORE_PATH", str(tmp_path / "model_customizations.json"))
    mc._reset_cache()
    factory, engine, tmpfile = make_temp_sqlite(database.Base.metadata)
    monkeypatch.setattr(mc, "_session_factory", lambda: factory)
    mc._reset_endpoint_cache()
    with factory() as s:
        s.add(database.ModelEndpoint(
            id="desk", name="desk", base_url=DESK, cached_models=json.dumps([MODEL]),
        ))
        s.commit()
    yield
    engine.dispose()
    tmpfile.close()


class _Response:
    status_code = 200
    text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": "ok"}}]}


def _editor_request_body(monkeypatch):
    seen = []

    class _Client:
        def __init__(self, timeout=None, verify=True):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            seen.append(json)
            return _Response()

    monkeypatch.setattr(editor_agent_model.httpx, "AsyncClient", _Client)
    asyncio.run(editor_agent_model._post_chat(DESK, MODEL, [{"role": "user", "content": "hi"}], {}, 5))
    return seen[0]


def test_editor_agent_requests_carry_the_sampling_settings_and_keep_their_own_temperature(monkeypatch):
    mc.save_entry("desk", DESK, MODEL, {**SAMPLING, "temperature": 0.9})
    body = _editor_request_body(monkeypatch)
    assert body["top_k"] == 40
    assert body["min_p"] == 0.05
    assert body["repetition_penalty"] == 1.1
    assert body["temperature"] == 0.2


def test_uncustomized_editor_agent_requests_are_unchanged(monkeypatch):
    body = _editor_request_body(monkeypatch)
    assert set(body) == {"model", "messages", "temperature", "max_tokens", "stream"}
