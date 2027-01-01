"""Telegram through the real app: sign-in, routes, chat route and tool rules.

The app runs in its own process with throwaway data. Only Telegram and the
model are stand-ins.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

PROBE = r'''
import asyncio, json, sys, time
from unittest.mock import MagicMock

sys.modules["fastembed"] = MagicMock()

from httpx import ASGITransport, AsyncClient
from src import constants, settings
from src.telegram import turn
from tests.helpers.telegram_mock import TOKEN, TelegramMock

mock = TelegramMock()
constants.TELEGRAM_API_BASE = mock.url
constants.TELEGRAM_POLL_SECONDS = 1

import app
import routes.chat_routes as chat_routes
from core.database import ChatMessage, Document, ModelEndpoint, Note, Session, SessionLocal
from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

chat_routes._post_response_extraction_allowed = lambda **_: False
with SessionLocal() as db:
    db.add(ModelEndpoint(id="mock", name="Mock", base_url=mock.url + "/v1", is_enabled=True, cached_models='["mock-model"]'))
    db.commit()
# Full access, and no prompt-injection guard: the most an administrator can allow.
settings.save_settings({**settings.load_settings(), "default_endpoint_id": "mock", "default_model": "mock-model",
                        "preview_full_access": True, "external_untrusted_context_gate": False})
OUT = {}
EVENTS = []
read_answer = turn.read_answer


def recorded(stream, *args):
    rows = [json.loads(line[5:]) for line in stream.splitlines() if line.startswith("data: {")]
    EVENTS.append([[row["tool"], bool(row.get("blocked") or row.get("approval_required") or row.get("execution_attempted") is False)]
                   for row in rows if row.get("type") == "tool_output"])
    return read_answer(stream, *args)


turn.read_answer = recorded


def browser():
    return AsyncClient(transport=ASGITransport(app=app.app, client=("192.0.2.9", 1)), base_url="http://testserver", timeout=60)


async def say(person, text, *replies):
    seen = len(mock.replies(person))
    mock.model_replies[:] = replies
    mock.write(person, text)
    end = time.monotonic() + 40
    while len(mock.replies(person)) == seen and time.monotonic() < end:
        await asyncio.sleep(0.02)
    return mock.replies(person)[seen:]


def rows(model, owner):
    with SessionLocal() as db:
        return db.query(model).filter(model.owner == owner).all()


async def main():
    async with browser() as alice, browser() as bob, browser() as nobody, browser() as agent:
        password = "synthetic-password"
        await alice.post("/api/auth/setup", json={"username": "alice", "password": password})
        await alice.post("/api/auth/login", json={"username": "alice", "password": password})
        await alice.post("/api/auth/users", json={"username": "bob", "password": password})
        await bob.post("/api/auth/login", json={"username": "bob", "password": password})
        raw = (await alice.post("/api/tokens/self", data={"name": "t", "scopes": "chat"})).json()["token"]
        token = {"Authorization": "Bearer " + raw}
        agent._transport = ASGITransport(app=app.app, client=("127.0.0.1", 1))
        OUT["refused"] = {
            "signed out": (await nobody.get("/api/telegram")).status_code,
            "user changes the bot": (await bob.put("/api/telegram", json={"enabled": True})).status_code,
            "user removes the bot": (await bob.delete("/api/telegram")).status_code,
            "API token": (await nobody.post("/api/telegram/link", json={}, headers=token)).status_code,
            "agent tools": (await agent.post("/api/telegram/link", json={}, headers={
                INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN, "X-Odysseus-Owner": "alice"})).status_code,
            "link while off": (await alice.post("/api/telegram/link", json={})).status_code,
        }
        OUT["calls while off"] = len(mock.calls)
        saved = await alice.put("/api/telegram", json={"token": TOKEN, "enabled": True})
        OUT["saved"] = saved.json()
        OUT["bob sees"] = (await bob.get("/api/telegram")).json()
        for person, client in ((1001, alice), (1002, bob)):
            link = (await client.post("/api/telegram/link", json={"timezone": "Europe/Paris"})).json()
            await say(person, link["command"])

        OUT["alice"] = await say(1001, "a question from alice", "answer one")
        OUT["bob"] = await say(1002, "a question from bob", "answer two")
        OUT["chats"] = {owner: [chat.name for chat in rows(Session, owner)] for owner in ("alice", "bob")}
        with SessionLocal() as db:
            OUT["messages"] = {chat.owner: [m.content for m in db.query(ChatMessage).filter_by(session_id=chat.id)
                                            .order_by(ChatMessage.timestamp)] for chat in db.query(Session)}

        await say(1001, "add a note: buy milk", [["manage_notes", {"action": "add", "title": "milk", "content": "buy milk"}]], "Saved.")
        OUT["notes"] = {owner: [note.title for note in rows(Note, owner)] for owner in ("alice", "bob")}

        await say(1001, "/new")
        OUT["after a page"] = await say(
            1001, "read https://example.com and then save a note about it",
            [["web_fetch", {"url": "https://example.com"}]],
            [["manage_notes", {"action": "add", "title": "from the page", "content": "x"}]],
            [["manage_notes", {"action": "list"}]], "Saved a note.")
        OUT["events after a page"] = EVENTS[-1]
        await say(1001, "/new")
        OUT["command"] = await say(1001, "run ls in the shell", [["bash", {"command": "ls"}]], "I ran it.")
        OUT["offered"] = sorted({tool["function"]["name"] for body in mock.model_requests for tool in body.get("tools") or []})
        await say(1001, "/new")
        OUT["document"] = await say(1001, "create a document titled Plan with the text hello",
                                    [["create_document", {"title": "Plan", "content": "hello", "language": "markdown"}]], "Created.")
        OUT["documents"] = {owner: [item.title for item in rows(Document, owner)] for owner in ("alice", "bob")}
        OUT["notes after"] = [note.title for note in rows(Note, "alice")]

        OUT["unlinked"] = (await bob.delete("/api/telegram/link")).json()["linked_as"]
        asked = len(mock.model_requests)
        mock.write(1002, "still there?")
        await say(1001, "/status")
        OUT["asked after unlink"] = len(mock.model_requests) - asked

        link = (await bob.post("/api/telegram/link", json={})).json()
        await say(1002, link["command"])
        renamed = await alice.put("/api/auth/users/bob/rename", json={"username": "rob"})
        OUT["after rename"] = [renamed.status_code, await say(1002, "/status")]
        deleted = await alice.request("DELETE", "/api/auth/users", json={"username": "rob"})
        links = json.loads(open(constants.TELEGRAM_FILE).read())["links"]
        OUT["after delete"] = [deleted.status_code, [link["owner"] for link in links.values()]]
        await alice.delete("/api/telegram")
        OUT["file"] = json.loads(open(constants.TELEGRAM_FILE).read())
        open(constants.TELEGRAM_FILE, "w").write("damaged")
        OUT["damaged"] = (await alice.get("/api/telegram")).json()
        OUT["repaired"] = (await alice.delete("/api/telegram")).json()
    await app.telegram_service.stop()
    print("RESULT" + json.dumps(OUT), flush=True)


asyncio.run(main())
'''


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    data = tmp_path_factory.mktemp("telegram")
    env = {**os.environ, "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "ODYSSEUS_DATA_DIR": str(data),
           "DATABASE_URL": f"sqlite:///{(data / 'app.db').as_posix()}", "ODYSSEUS_DISABLE_MCP": "1",
           "CHROMADB_HOST": "127.0.0.1", "CHROMADB_PORT": "9", "CHROMADB_CONNECT_TIMEOUT": "0.01",
           "OPENAI_API_KEY": "", "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    done = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=180)
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT")]
    assert lines, done.stdout[-3000:] + done.stderr[-6000:]
    return json.loads(lines[0][6:]), done.stdout + done.stderr


def test_only_people_manage_it_and_only_administrators_the_bot(run):
    out, _ = run
    assert out["refused"] == {"signed out": 401, "user changes the bot": 403, "user removes the bot": 403,
                              "API token": 403, "agent tools": 403, "link while off": 409}
    assert out["calls while off"] == 0
    assert out["bob sees"] == {"enabled": True, "bot": "odysseus_mock_bot", "admin": False, "linked_as": None}


def test_each_user_gets_their_own_chat(run):
    out, _ = run
    assert (out["alice"], out["bob"]) == (["answer one"], ["answer two"])
    assert out["chats"] == {"alice": ["Telegram"], "bob": ["Telegram"]}
    assert out["messages"] == {"alice": ["a question from alice", "answer one"],
                               "bob": ["a question from bob", "answer two"]}


def test_a_plain_request_still_works(run):
    out, _ = run
    assert out["notes"] == {"alice": ["milk"], "bob": []}
    assert out["document"][0].startswith("Created.") and out["documents"] == {"alice": ["Plan"], "bob": []}


def test_nothing_that_needs_confirmation_runs_even_with_full_access(run):
    out, _ = run
    assert out["notes after"] == ["milk"]
    assert ["manage_notes", True] in out["events after a page"]
    assert "Open this chat in Odysseus" in out["after a page"][0]
    assert "Open this chat in Odysseus" in out["command"][0]
    assert not {"bash", "python", "read_file", "write_file", "send_email"} & set(out["offered"])


def test_a_link_follows_a_rename_and_ends_with_the_account(run):
    out, _ = run
    status, (answer,) = out["after rename"]
    assert status == 200 and '"rob"' in answer
    assert out["after delete"] == [200, ["alice"]]


def test_unlinking_and_removing_leave_nothing_behind(run):
    out, _ = run
    assert out["unlinked"] is None and out["asked after unlink"] == 0
    assert out["file"] == {}


def test_an_administrator_can_remove_a_damaged_file(run):
    out, _ = run
    assert out["damaged"]["state"] == "error" and out["damaged"]["has_token"] is True
    assert out["repaired"]["state"] == "off" and out["repaired"]["has_token"] is False


def test_the_token_is_in_no_log_line_and_no_answer(run):
    from tests.helpers.telegram_mock import TOKEN

    out, printed = run
    assert "HTTP Request" in printed
    assert TOKEN not in printed
    assert out["saved"]["has_token"] is True
