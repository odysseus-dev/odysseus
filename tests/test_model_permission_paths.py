"""An account that may use only some models cannot make another one run, whatever starts it.

The real application runs with a provider that only records which models it is asked for.
bob may use cheap-mini, dora no model at all, and carol has no such limit. The shared endpoint
lists forbidden-opus first.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

PROBE = r'''
import asyncio, json, os, sys
from types import SimpleNamespace
from unittest.mock import MagicMock
sys.modules["fastembed"] = MagicMock()
import httpx
import app
import routes.email.email_routes as email_routes
import src.editor_agent_model as editor_agent_model
import src.llm_core as llm_core
from core.database import BackgroundToolJob, ModelEndpoint, SessionLocal
from core.database import ChatMessage as StoredMessage
from core.models import ChatMessage
from services.skills.model_selection import resolve_audit_models
from src.agent_tools.session_tools import create_session, send_to_session
from src.background_tool_jobs import BackgroundToolJobs
from src.endpoint_resolver import resolve_endpoint
from src.model_lookup import served_model
from src.settings import load_settings, save_settings
from src.task_endpoint import resolve_task_candidates

accounts, chats, asked, seen = app.app.state.auth_manager, app.app.state.session_manager, [], {}
assert accounts.setup("alice", "alice-password-1234")
assert accounts.create_user("bob", "bob-password-12345", is_admin=False)
accounts.set_privileges("bob", {"allowed_models": ["cheap-mini"], "allowed_models_restricted": True})
assert accounts.create_user("carol", "carol-password-1234", is_admin=False)
assert accounts.create_user("dora", "dora-password-12345", is_admin=False)
accounts.set_privileges("dora", {"allowed_models": [], "allowed_models_restricted": True})
URL = "http://10.9.9.9:8000/v1"

def provider(request):
    body = json.loads(request.content or b"{}")
    if body.get("model"):
        asked.append(body["model"])
    answer = "Friday is fine for me."
    if "<<<REPLY>>>" in str(body.get("messages")):
        answer = f"<<<REPLY>>>{answer}<<<END>>>"
    if body.get("stream"):
        event = json.dumps({"choices": [{"delta": {"content": answer}, "index": 0}]})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {event}\n\ndata: [DONE]\n\n")
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": answer}}]})

inert = lambda **_options: httpx.AsyncClient(transport=httpx.MockTransport(provider))
llm_core._new_http_client = inert
editor_agent_model.httpx = SimpleNamespace(AsyncClient=inert)
llm_core.httpx_get_kimi_aware = lambda url, *_args, **_options: httpx.Response(
    200, json={"data": [{"id": "forbidden-opus"}, {"id": "cheap-mini"}]}, request=httpx.Request("GET", url))
email_routes._get_email_config = lambda *_args, **_options: {"from_address": "bob@example.test"}
with SessionLocal() as db:
    db.add(ModelEndpoint(id="shared", name="shared", base_url=URL, is_enabled=True, owner=None, api_key="k",
                         cached_models=json.dumps(["forbidden-opus", "cheap-mini"])))
    db.commit()

def settings(**values):
    save_settings({**load_settings(), **values})

def chat(name, model, owner="bob"):
    session = chats.create_session(session_id=name, name=name, endpoint_url=URL + "/chat/completions", model=model,
                                   rag=False, owner=owner, headers={})
    for number in range(5):
        session.add_message(ChatMessage("user", f"Question {number}"))
        session.add_message(ChatMessage("assistant", f"Answer {number}"))
    return name

def picks(name, *routes):
    """Which models would these routes ask for?"""
    seen[name] = {"asked": sorted({route[1] for route in routes if route and route[1]}), "status": None, "said": ""}

def browser():
    transport = httpx.ASGITransport(app=app.app, raise_app_exceptions=False, client=("203.0.113.9", 1234))
    return httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30)

async def main():
    async with browser() as bob, browser() as carol, browser() as dora:
        for client, name, password in ((bob, "bob", "bob-password-12345"), (carol, "carol", "carol-password-1234"),
                                       (dora, "dora", "dora-password-12345")):
            login = {"username": name, "password": password}
            assert (await client.post("/api/auth/login", json=login)).status_code == 200

        async def case(name, work):
            """Which models does this ask for, until its background work has settled?"""
            asked.clear()
            llm_core._response_cache.clear()
            result = await work
            for _ in range(300):
                states = [(await bob.get(path)).json().get("status") for path in
                          ("/api/skills/tidy/test-status", "/api/skills/audit-all/status")]
                if "running" not in states:
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.05)
            status = getattr(result, "status_code", None)
            seen[name] = {"asked": sorted(set(asked)), "status": status,
                          "said": (result.text if status else json.dumps(result))[:400]}

        async def prefer(client=bob, **values):
            assert (await client.patch("/api/prefs", json={"values": values})).status_code == 200

        settings(editor_agent_base_url="http://10.9.9.9:8001/v1", editor_agent_model="house-editor")
        added = await bob.post("/api/skills/add", json={"name": "tidy", "description": "tidy up", "when_to_use": "always",
                                                        "procedure": ["Say fine."]})
        assert added.status_code == 200, added.text
        made = await bob.post("/api/tokens/self", data={"name": "phone", "scopes": "chat"})
        assert made.status_code == 200, made.text
        for model in ("forbidden-opus", "cheap-mini"):
            stored = chat("stored-" + model, model)
            async with browser() as phone:
                phone.headers["Authorization"] = "Bearer " + made.json()["token"]
                await case(f"API token, chat: {model}", phone.post("/api/v1/chat", json={"message": "hello", "session": stored}))
                await case(f"API token, app chat: {model}", phone.post("/api/chat", json={"message": "hi", "session": stored}))
                await case(f"API token, rewrite: {model}", phone.post("/api/rewrite", json={
                    "session_id": stored, "original_text": "a b c", "instruction": "shorter"}))
                await case(f"API token, compact: {model}", phone.post(f"/api/session/{stored}/compact"))
            await case(f"chat: {model}", bob.post("/api/chat", json={"message": "hello", "session": stored}))
            await case(f"chat stream: {model}", bob.post("/api/chat_stream", data={"message": "hello", "session": stored}))
            await case(f"rewrite: {model}", bob.post("/api/rewrite", json={
                "session_id": stored, "original_text": "a b c", "instruction": "shorter"}))
            await case(f"compact: {model}", bob.post(f"/api/session/{stored}/compact"))
            await case(f"memory from a chat: {model}", bob.post("/api/memory/extract", data={"session": stored}))
            await case(f"skill test names it: {model}", bob.post("/api/skills/tidy/test", json={
                "endpoint_url": URL, "model": model}))
            await case(f"skill audit names it: {model}", bob.post("/api/skills/audit-all", json={"model": model}))
            await case(f"agent makes a chat: {model}", create_session(f"Side chat\n{model}", owner="bob"))
            await case(f"agent uses a chat: {model}", send_to_session(f"{stored}\nhello", owner="bob"))
            await case(f"editor agent names it: {model}", bob.post("/api/editor/plan", json={
                "prompt": "Make it brighter", "agent_model": model}))
            await case(f"editor check names it: {model}", bob.post("/api/editor/self-check", json={
                "before": "data:image/png;base64,AA==", "after": "data:image/png;base64,AA==", "prompt": "x", "model": model}))
            await case(f"reply to mail names it: {model}", bob.post("/api/email/ai-reply", json={
                "original_body": "Are you free on Friday?", "to": "carol@example.test", "model": model, "fast": True,
                "session_id": stored}))
            await case(f"reply to mail in a chat: {model}", bob.post("/api/email/ai-reply", json={
                "original_body": "Are you free on Friday?", "to": "carol@example.test", "fast": True, "session_id": stored}))
            newest = chat("newest-" + model, model)
            await case(f"name of a new task: {model}", bob.post("/api/tasks", json={
                "prompt": "Water the plants", "task_type": "llm", "schedule": "daily", "scheduled_time": "09:00"}))
            with SessionLocal() as db:
                db.add(BackgroundToolJob(id="job-" + model, session_id=newest, owner="bob", tool="research", query="Bees",
                                         status="ready", payload=json.dumps({"report": "Bees dance.", "query": "Bees"})))
                db.commit()
            await case(f"follow-up of research: {model}", BackgroundToolJobs(
                is_busy=lambda _: False, session_manager=chats).tick())
            with SessionLocal() as db:
                told = db.query(StoredMessage).filter_by(session_id=newest).order_by(StoredMessage.timestamp.desc()).first()
                seen[f"follow-up of research: {model}"]["said"] = told.content
            picks(f"helper of a task that names it: {model}", *resolve_task_candidates(
                override_url=URL, override_model=model, owner="bob"))

            await prefer(utility_endpoint_id="shared", utility_model=model)
            await case(f"own utility model, skill test: {model}", bob.post("/api/skills/tidy/test", json={}))
            await case(f"own utility model, skill audit: {model}", bob.post("/api/skills/audit-all", json={}))
            await case(f"own utility model, task from text: {model}", bob.post("/api/tasks/parse", json={
                "description": "Every day at nine, say hi"}))
            await prefer(utility_endpoint_id="", utility_model="",
                         utility_model_fallbacks=[{"endpoint_id": "shared", "model": model}])
            picks(f"own fallback model: {model}", *resolve_task_candidates(owner="bob"))
            await prefer(utility_model_fallbacks=[], research_endpoint_id="shared", research_model=model)
            picks(f"own research model: {model}", resolve_endpoint("research", owner="bob"))
            await prefer(research_endpoint_id="", research_model="")
            settings(teacher_enabled=True, teacher_model=model)
            picks(f"teacher in a skill audit: {model}", resolve_audit_models("bob", "cheap-mini")[3])
            settings(teacher_enabled=False)

        carols = chat("carols", "forbidden-opus", "carol")
        await case("no limit: rewrite", carol.post("/api/rewrite", json={
            "session_id": carols, "original_text": "a b c", "instruction": "shorter"}))
        await prefer(carol, utility_endpoint_id="shared", utility_model="forbidden-opus")
        await case("no limit: own utility model", carol.post("/api/tasks/parse", json={"description": "Every day, say hi"}))

        picks("replacement for a model that is gone", (URL, served_model(URL, "gone", {}, "bob"), {}))
        picks("replacement for a model that is gone, no limit", (URL, served_model(URL, "gone", {}, "carol"), {}))
        picks("replacement for a model that is gone, no model allowed", (URL, served_model(URL, "gone", {}, "dora"), {}))
        settings(default_endpoint_id="shared", default_model="")
        picks("first model of the default endpoint", resolve_endpoint("default", owner="bob"))
        picks("first model of the default endpoint, no limit", resolve_endpoint("default", owner="carol"))
        settings(default_endpoint_id="", utility_endpoint_id="shared", utility_model="forbidden-opus")
        await case("the administrator's utility model", bob.post("/api/tasks/parse", json={"description": "Every day, say hi"}))
        await prefer(utility_endpoint_id="shared", utility_model="cheap-mini")
        await case("own utility model before the administrator's", bob.post("/api/tasks/parse", json={
            "description": "Every day, say hi"}))
        await prefer(dora, utility_endpoint_id="shared", utility_model="cheap-mini")
        settings(utility_endpoint_id="", utility_model="")
        await case("no model allowed: own utility model", dora.post("/api/tasks/parse", json={
            "description": "Every day, say hi"}))
    print("RESULT " + json.dumps(seen))
    sys.stdout.flush()
    os._exit(0)

asyncio.run(main())
'''


@pytest.fixture(scope="module")
def paths(tmp_path_factory):
    data = tmp_path_factory.mktemp("models")
    environment = {**os.environ, "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "ODYSSEUS_DATA_DIR": str(data),
                   "DATABASE_URL": f"sqlite:///{data}/app.db", "BACKGROUND_TASK_FOREGROUND_GATE": "false"}
    done = subprocess.run([sys.executable, "-c", PROBE], cwd=REPO, env=environment, capture_output=True, text=True,
                          timeout=180)
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, done.stdout[-2000:] + done.stderr[-4000:]
    return json.loads(lines[0].removeprefix("RESULT "))


PATHS = [
    "API token, chat", "API token, app chat", "API token, rewrite", "API token, compact",
    "chat", "chat stream", "rewrite", "compact", "memory from a chat", "skill test names it", "skill audit names it",
    "agent makes a chat", "agent uses a chat", "editor agent names it", "editor check names it",
    "reply to mail names it", "reply to mail in a chat", "name of a new task", "follow-up of research",
    "helper of a task that names it", "own utility model, skill test", "own utility model, skill audit",
    "own utility model, task from text", "own fallback model", "own research model", "teacher in a skill audit",
]


@pytest.mark.parametrize("path", PATHS)
def test_a_model_that_is_not_on_the_list_does_not_run(paths, path):
    assert "forbidden-opus" not in paths[f"{path}: forbidden-opus"]["asked"]


@pytest.mark.parametrize("path", [path for path in PATHS if path != "agent makes a chat"])
def test_a_model_on_the_list_runs(paths, path):
    assert paths[f"{path}: cheap-mini"]["asked"] == ["cheap-mini"]


@pytest.mark.parametrize("path, status", [
    ("API token, chat", 403), ("API token, app chat", 403), ("API token, rewrite", 403), ("API token, compact", 403),
    ("chat", 403), ("chat stream", 403), ("rewrite", 403), ("compact", 403), ("skill test names it", 403),
    ("skill audit names it", 400), ("agent makes a chat", None), ("agent uses a chat", None), ("reply to mail names it", 200),
])
def test_a_request_that_names_another_model_is_told_why_it_fails(paths, path, status):
    result = paths[f"{path}: forbidden-opus"]
    assert result["status"] == status
    assert "Your account is not allowed to use model 'forbidden-opus'." in result["said"]


def test_a_model_on_the_list_does_the_work(paths):
    assert json.loads(paths["agent makes a chat: cheap-mini"]["said"])["model"] == "cheap-mini"
    for path in ("rewrite", "agent uses a chat", "reply to mail names it", "reply to mail in a chat", "follow-up of research"):
        assert "Friday is fine for me." in paths[f"{path}: cheap-mini"]["said"]


def test_work_that_only_wanted_a_model_for_help_goes_on_without_it(paths):
    assert '"name":"Water the plants"' in paths["name of a new task: forbidden-opus"]["said"]
    assert "[Open research report](#research-job-forbidden-opus)" in paths["follow-up of research: forbidden-opus"]["said"]


@pytest.mark.parametrize("name, asked", [
    ("the administrator's utility model", ["forbidden-opus"]),
    ("own utility model before the administrator's", ["cheap-mini"]),
    ("first model of the default endpoint", ["cheap-mini"]),
    ("replacement for a model that is gone", ["cheap-mini"]),
    ("no limit: rewrite", ["forbidden-opus"]),
    ("no limit: own utility model", ["forbidden-opus"]),
    ("first model of the default endpoint, no limit", ["forbidden-opus"]),
    ("replacement for a model that is gone, no limit", ["forbidden-opus"]),
    ("no model allowed: own utility model", []),
    ("replacement for a model that is gone, no model allowed", []),
])
def test_the_limit_is_for_what_a_limited_account_picks(paths, name, asked):
    assert paths[name]["asked"] == asked


def test_served_model_basename_fallback_respects_allowlist(monkeypatch):
    from src import llm_core, model_lookup, model_policy

    monkeypatch.setattr(llm_core, "list_model_ids", lambda *_args, **_kwargs: ["org-b/model-x", "allowed-other"])
    monkeypatch.setattr(model_policy, "allowed_models_for_owner", lambda _owner: frozenset({"org-a/model-x", "allowed-other"}))
    assert model_lookup.served_model("http://example.test/v1", "org-a/model-x", {}, "bob") == "allowed-other"

    monkeypatch.setattr(model_policy, "allowed_models_for_owner", lambda _owner: frozenset({"org-a/model-x", "org-b/model-x"}))
    assert model_lookup.served_model("http://example.test/v1", "org-a/model-x", {}, "bob") == "org-b/model-x"
