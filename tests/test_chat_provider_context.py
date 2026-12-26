"""Inspect inert chat requests at the HTTP adapter, after provider formatting."""
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException

from core.models import ChatMessage, Session
from routes.webhook.webhook_routes import setup_webhook_routes
from src import llm_core
from src.prompt_security import GUARD_CLOSE, GUARD_OPEN

URL = "https://provider.invalid/v1/chat/completions"


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def post(client, url, headers, *, json, timeout):
        messages.extend(json["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "Received"}}]})

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware_async", post)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: None)
    monkeypatch.setattr(llm_core, "get_context_length", lambda *args: 32000)
    monkeypatch.setattr(llm_core, "_get_cached_response", lambda key: None)
    monkeypatch.setattr(llm_core, "_set_cached_response", lambda *args, **kwargs: None)
    return messages


@pytest.mark.asyncio
async def test_sync_chat_resumes_with_guarded_report_and_summary(sent):
    session = Session("s", "chat", URL, "model", owner="alice", history=[
        ChatMessage("system", "Use metric units."),
        ChatMessage("system", "Report sample 18", metadata={"research_spinoff_from": "report-id"}),
        ChatMessage("system", "[Conversation summary]\nSummary sample 19"),
    ])
    sessions = Mock()
    sessions.get_session.return_value = session
    router = setup_webhook_routes(Mock(), None, sessions)
    chat = next(route.endpoint for route in router.routes if route.path == "/api/v1/chat")
    body = SimpleNamespace(session="s", message="What were the results?")
    state = SimpleNamespace(api_token=True, api_token_scopes=["chat"], api_token_owner="bob")
    request = SimpleNamespace(state=state)
    with pytest.raises(HTTPException) as exc:
        await chat(request, body)
    assert exc.value.status_code == 404 and not sent
    state.api_token_owner = "alice"
    result = await chat(request, body)
    assert result["response"] == "Received"
    assert [m["content"] for m in sent if m["role"] == "system"] == ["Use metric units."]
    for sample in ("Report sample 18", "Summary sample 19"):
        carrier, = [m for m in sent if sample in m["content"]]
        text = carrier["content"]
        assert carrier["role"] == "user" and "metadata" not in carrier
        assert text.index(GUARD_OPEN) < text.index(sample) < text.index(GUARD_CLOSE)
        assert text.count(GUARD_OPEN) == 1
    assert sent[-1] == {"role": "user", "content": body.message}
    assert session.history[1].role == "system" and session.history[1].content == "Report sample 18"
    sessions.save_sessions.assert_called_once()


def test_each_setup_has_its_own_routes():
    first, second = Mock(), Mock()
    chats = [[route.endpoint for route in setup_webhook_routes(Mock(), None, manager).routes
              if route.path == "/api/v1/chat"] for manager in (first, second)]
    assert [len(found) for found in chats] == [1, 1] and chats[0] != chats[1]


def _limited_chat(privileges):
    """The token chat of an account with these limits, for a stored chat of its own."""
    accounts = Mock(is_configured=True)
    accounts.get_privileges.return_value = privileges
    session = Session("s", "chat", URL, "model", owner="alice", history=[])
    sessions = Mock()
    sessions.get_session.return_value = session
    router = setup_webhook_routes(Mock(), accounts, sessions)
    chat, = [route.endpoint for route in router.routes if route.path == "/api/v1/chat"]
    request = SimpleNamespace(
        state=SimpleNamespace(api_token=True, api_token_scopes=["chat"], api_token_owner="alice"),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=accounts)))
    return chat, request, session, sessions


RESUME = {"session": "s", "message": "Hi"}
OWN_KEY = {"session": None, "message": "Hi", "api_key": "k", "model": "model", "provider": "openai", "base_url": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [RESUME, OWN_KEY])
@pytest.mark.parametrize("privileges, status", [
    ({"allowed_models": ["other"], "allowed_models_restricted": True}, 403), ({"block_all_models": True}, 403),
    ({"max_messages_per_day": 1}, 429),
])
async def test_sync_chat_keeps_the_limits_of_the_account(sent, tmp_path, monkeypatch, body, privileges, status):
    from routes import chat_helpers
    from tests.helpers.database import isolated_session_database

    monkeypatch.setenv("AUTH_ENABLED", "true")
    with isolated_session_database(tmp_path) as (_manager, isolated):
        monkeypatch.setattr(chat_helpers, "SessionLocal", isolated.SessionLocal)
        with isolated.SessionLocal() as db:
            db.add(isolated.Session(id="s", owner="alice", name="chat", endpoint_url=URL, model="model"))
            db.add(isolated.ChatMessage(id="m", session_id="s", role="user", content="Earlier"))
            db.commit()
        chat, request, session, sessions = _limited_chat(privileges)
        with pytest.raises(HTTPException) as exc:
            await chat(request, SimpleNamespace(**body))
    assert exc.value.status_code == status
    assert not sent and not session.history
    sessions.create_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("privileges,status", [
    ({"block_all_models": True}, 403), ({"allowed_models_restricted": True}, 403),
    ({"max_messages_per_day": 1}, 429),
])
async def test_account_rejection_precedes_model_discovery(sent, monkeypatch, tmp_path, privileges, status):
    from routes import chat_helpers
    from routes.webhook import webhook_routes
    from tests.helpers.database import isolated_session_database

    monkeypatch.setenv("AUTH_ENABLED", "true")
    discovery = Mock(side_effect=AssertionError("unexpected discovery"))
    monkeypatch.setattr(webhook_routes, "httpx", SimpleNamespace(AsyncClient=discovery))
    monkeypatch.setattr(webhook_routes, "SessionLocal", Mock())
    monkeypatch.setattr(webhook_routes, "_select_api_chat_fallback_endpoint", lambda db, owner: SimpleNamespace(
        base_url="https://provider.invalid/v1", api_key=None, provider_auth_id=None))
    with isolated_session_database(tmp_path) as (_, isolated):
        monkeypatch.setattr(chat_helpers, "SessionLocal", isolated.SessionLocal)
        with isolated.SessionLocal() as db:
            db.add(isolated.Session(id="s", owner="alice", name="chat", endpoint_url=URL, model="model"))
            db.add(isolated.ChatMessage(id="m", session_id="s", role="user", content="Earlier"))
            db.commit()
        chat, request, _, sessions = _limited_chat(privileges)
        with pytest.raises(HTTPException) as exc:
            await chat(request, SimpleNamespace(session=None, message="Hi", api_key=None, model=None))
    assert exc.value.status_code == status and not sent
    discovery.assert_not_called()
    sessions.create_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("wanted, allowed, used", [
    (None, ["small"], "small"), ("small", ["small"], "small"), ("large", ["small"], None), (None, ["other"], None),
])
async def test_the_configured_endpoint_serves_only_allowed_models(sent, monkeypatch, wanted, allowed, used):
    from routes.webhook import webhook_routes

    def models(request):
        return httpx.Response(200, json={"data": [{"id": "large"}, {"id": "small"}]})

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(webhook_routes, "SessionLocal", Mock())
    monkeypatch.setattr(webhook_routes, "_select_api_chat_fallback_endpoint", lambda db, owner: SimpleNamespace(
        base_url="https://provider.invalid/v1", api_key=None, provider_auth_id=None, cached_models=None))
    monkeypatch.setattr(webhook_routes, "httpx", SimpleNamespace(
        AsyncClient=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(models))))
    chat, request, session, sessions = _limited_chat(
        {"allowed_models": allowed, "allowed_models_restricted": True})
    sessions.create_session.return_value = session
    body = SimpleNamespace(session=None, message="Hi", api_key=None, model=wanted)
    if used:
        await chat(request, body)
        assert sessions.create_session.call_args.kwargs["model"] == used and sent
    else:
        with pytest.raises(HTTPException) as exc:
            await chat(request, body)
        assert exc.value.status_code == 403 and not sent
        sessions.create_session.assert_not_called()


@pytest.mark.asyncio
async def test_sync_chat_answers_within_the_limits(sent):
    chat, request, session, _sessions = _limited_chat(
        {"allowed_models": ["model"], "allowed_models_restricted": True})
    assert (await chat(request, SimpleNamespace(**RESUME)))["response"] == "Received"
    assert len(session.history) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pins", range(6))
@pytest.mark.parametrize("message,agent,limit", [
    ("Which car do I drive?", False, 40),
    ("Which car do I drive?", True, 5),
    ("Explain car engines", False, 5),
])
async def test_pins_and_recall_share_one_provider_budget(sent, pins, message, agent, limit):
    from src.chat_processor import ChatProcessor

    rows = [{"id": f"entry-{i:02}", "text": f"Car engines sample [{i:02}]", "timestamp": i,
             "pinned": i < pins, "category": "identity" if i < pins else "fact"} for i in range(60)]
    manager = Mock()
    manager.load.return_value = rows
    vector = SimpleNamespace(healthy=True, search=lambda query, k: [
        {"memory_id": row["id"], "score": 1.0} for row in rows[pins:pins + k]
    ])
    processor = ChatProcessor(manager, None, memory_vector=vector)
    session = Session("s", "chat", URL, "model", owner="alice")
    preface, _, _ = processor.build_context_preface(message, session, use_rag=False, owner="alice",
                                                     agent_mode=agent, use_skills=False)
    await llm_core.llm_call_async(URL, "model", [*preface, {"role": "user", "content": message}])

    payload = "\n".join(m["content"] for m in sent)
    included = [row for row in rows if row["text"] in payload]
    assert len(included) == payload.count("Car engines sample") == limit
    assert included[:pins] == rows[:pins]
    assert {m["text"] for m in processor._last_used_memories} == {row["text"] for row in included}
    manager.load.assert_called_once_with(owner="alice")
    manager.increment_uses.assert_called_once_with([row["id"] for row in included], records=included)
