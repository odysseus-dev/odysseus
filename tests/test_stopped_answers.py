"""A stopped agent answer stays visible, but models get its draft only to resume it."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import core.database as database
from core.models import ChatMessage, Session
from routes.chat_helpers import _attach_history_coordinates
from src.stopped_answers import DRAFT_KEY, NOTICE, RESUME_LABEL, shown_messages, with_resumed_draft
from src.tool_approval_scopes import sanitize_client_message_metadata
from src.tool_capabilities import ToolRunSecurityContext
from tests.helpers.database import isolated_session_database
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint
from tests.test_hv2_g032_metadata_merge import SID, routes  # noqa: F401

RESUME = "Your previous response was interrupted. Continue exactly from where you stopped."


def _stopped(draft="The first half", **metadata):
    return ChatMessage("assistant", NOTICE, metadata={
        "stopped": True, "unverified": True, **({DRAFT_KEY: draft} if draft else {}), **metadata})


def _for_model(*history):
    session = Session("s", "chat", "https://provider.invalid", "m", history=list(history))
    return with_resumed_draft(_attach_history_coordinates(session.get_context_messages(), session.history),
                              session.history)


def _gate(messages):
    gate = ToolRunSecurityContext()
    gate.observe_messages(messages)
    return gate


def test_only_the_request_that_resumes_it_gives_a_model_the_draft():
    question, stopped = ChatMessage("user", "Explain it"), _stopped()
    resumed = _for_model(question, stopped, ChatMessage("user", RESUME))
    assert resumed[1]["content"] == f"{NOTICE}\n\n{RESUME_LABEL}\nThe first half"
    assert DRAFT_KEY not in str(resumed) and stopped.content == NOTICE

    other = _for_model(question, stopped, ChatMessage("user", "Something else"))
    later = _for_model(question, stopped, ChatMessage("user", RESUME), ChatMessage("assistant", "The rest"),
                       ChatMessage("user", "And now?"))
    for messages in (other, later):
        assert messages[1]["content"] == NOTICE and "first half" not in str(messages)


def test_an_answer_that_was_stopped_twice_is_resumed_with_both_parts():
    messages = _for_model(ChatMessage("user", "Explain it"), _stopped("One,"), ChatMessage("user", RESUME),
                          _stopped("two,"), ChatMessage("user", RESUME))
    assert [m["content"].rsplit("\n", 1)[-1] for m in messages if m["role"] == "assistant"] == ["One,", "two,"]


@pytest.mark.parametrize("draft", ["", "   ", "<think>secret plan</think>"])
def test_a_stop_without_visible_text_adds_nothing(draft):
    messages = _for_model(ChatMessage("user", "Go"), _stopped(draft), ChatMessage("user", RESUME))
    assert messages[1]["content"] == NOTICE


def test_a_finished_answer_is_never_labelled_as_a_draft():
    answer = ChatMessage("assistant", "Done.", metadata={"model": "m"})
    assert _for_model(ChatMessage("user", "Go"), answer, ChatMessage("user", RESUME))[1]["content"] == "Done."


@pytest.mark.parametrize("sources,private_after_outside", [
    (None, False),
    ("tool result: web_fetch", False),
    ("tool result: web_fetch; tool result: manage_notes", True),
    ("prior tool results", True),
])
def test_the_next_turn_keeps_only_the_restrictions_of_what_was_read(sources, private_after_outside):
    trust = {"trusted": False, "tool_gate_untrusted": True, "source": sources} if sources else {}
    for request in ("Something else", RESUME):
        gate = _gate(_for_model(ChatMessage("user", "Go"), _stopped(**trust), ChatMessage("user", request)))
        assert gate.private_read_after_outside is private_after_outside
        assert gate.external_origin_seen is bool(sources)


def test_a_client_cannot_store_a_draft():
    assert DRAFT_KEY not in (sanitize_client_message_metadata({DRAFT_KEY: "forged", "stopped": True}) or {})


@pytest.mark.parametrize("chunks,draft,source", [
    ([{"delta": "Half an ans"}], "Half an ans", None),
    ([{"type": "tool_start", "tool": "web_fetch"}], None, "tool result: web_fetch"),
    ([{"delta": "Look: "}, {"type": "tool_start", "tool": "web_fetch"}, {"type": "tool_output", "tool": "web_fetch"}],
     "Look: ", "tool result: web_fetch"),
    ([], None, None),
])
async def test_a_stop_is_stored_once_with_what_the_turn_did(monkeypatch, chunks, draft, source):
    state = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", state, capture_completion=True,
        agent_chunks=[*(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks), asyncio.CancelledError()])
    stream = (await endpoint(_RouteRequest("agent"))).body_iterator
    with pytest.raises(asyncio.CancelledError):
        async for _ in stream:
            pass
    saved = [m for m in state.get("added_messages", ()) if m.role == "assistant"]
    assert not state.get("saved") and not state.get("post_processed")
    if not chunks:
        assert saved == []
        return
    record, = saved
    assert record.content == NOTICE and record.metadata.get(DRAFT_KEY) == draft
    assert record.metadata.get("source") == source and ("trusted" in record.metadata) is bool(source)


async def test_a_completed_answer_is_not_a_draft(monkeypatch):
    state = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", state, capture_completion=True)
    async for _ in (await endpoint(_RouteRequest("agent"))).body_iterator:
        pass
    assert len(state["saved"]) == 1
    assert not [m for m in state.get("added_messages", ()) if m.role == "assistant"]


@pytest.mark.parametrize("stored", [True, False])
def test_only_the_answer_that_was_stopped_is_marked(routes, stored):  # noqa: F811
    """The page reports a Stop at once. The stream may still have to store that answer."""
    _add(routes.manager, ChatMessage("user", "One"), ChatMessage("assistant", "Done."), ChatMessage("user", "Two"),
         *([ChatMessage("assistant", "Half")] if stored else []))
    routes.call("/api/session/{session_id}/mark-stopped", {})
    with routes.sessions() as db:
        rows = db.query(database.ChatMessage).filter_by(role="assistant").all()
        saved = [row.content for row in rows if json.loads(row.meta_data or "{}").get("stopped")]
    kept = [m.content for m in routes.manager.get_session(SID).history if (m.metadata or {}).get("stopped")]
    assert saved == kept == (["Half"] if stored else [])


def _add(manager, *messages):
    for message in messages:
        manager.add_message(SID, message)


def test_merging_a_finished_resume_keeps_the_notice_and_the_draft(routes):  # noqa: F811
    _add(routes.manager, ChatMessage("user", "Go"), _stopped("Half "), ChatMessage("user", RESUME),
         ChatMessage("assistant", "and half.", metadata={"model": "m"}))
    assert routes.call("/api/session/{session_id}/merge-last-assistant", {"separator": ""})["merged"]
    merged = routes.manager.get_session(SID).history[-1]
    assert merged.content.startswith(NOTICE) and "Half" not in merged.content
    shown, = shown_messages([merged.to_dict()])
    assert shown["content"] == "Half and half." and DRAFT_KEY not in shown["metadata"]


def test_a_resume_that_was_stopped_again_is_not_merged(routes):  # noqa: F811
    _add(routes.manager, ChatMessage("user", "Go"), _stopped("One,"), ChatMessage("user", RESUME), _stopped("two,"))
    result = routes.call("/api/session/{session_id}/merge-last-assistant", {"separator": ""})
    assert result == {"status": "ok", "merged": False, "reason": "stopped"}
    assert len(routes.manager.get_session(SID).history) == 4


def test_an_edit_replaces_the_draft(routes):  # noqa: F811
    _add(routes.manager, ChatMessage("user", "Go"), _stopped())
    message_id = routes.manager.get_session(SID).history[-1].metadata["_db_id"]
    routes.call("/api/session/{session_id}/edit-message", {"msg_id": message_id, "content": "My own words"})
    record = routes.manager.get_session(SID).history[-1]
    assert record.content == "My own words" and DRAFT_KEY not in record.metadata


def _rewrite(routes, monkeypatch, text):  # noqa: F811
    """What the Shorter and Simpler buttons do, with a model that answers *text*."""
    from routes import chat_routes
    from src import model_policy

    async def model(*_args, **_kwargs):
        yield f"data: {json.dumps({'delta': text})}\n\n"
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_routes, "stream_llm", model)
    monkeypatch.setattr(chat_routes, "SessionLocal", routes.sessions)
    monkeypatch.setattr(chat_routes, "_verify_session_owner", lambda *_args: None)
    monkeypatch.setattr(chat_routes, "effective_user", lambda _request: "u")
    monkeypatch.setattr(model_policy, "require_model_allowed_for_owner", lambda *_args, **_kwargs: None)
    router = chat_routes.setup_chat_routes(routes.manager, *[None] * 5)
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/rewrite")

    async def body():
        return {"session_id": SID, "original_text": "as shown", "instruction": "shorter"}

    async def run():
        request = SimpleNamespace(json=body, app=SimpleNamespace(state=SimpleNamespace()))
        async for _ in (await endpoint(request)).body_iterator:
            pass

    asyncio.run(run())
    with routes.sessions() as db:
        row = (db.query(database.ChatMessage).filter_by(role="assistant")
               .order_by(database.ChatMessage.timestamp.desc()).first())
        return row.content, json.loads(row.meta_data or "{}")


@pytest.mark.parametrize("merged", [False, True])
def test_a_rewritten_draft_is_still_unchecked(routes, monkeypatch, merged):  # noqa: F811
    _add(routes.manager, ChatMessage("user", "Go"), _stopped("The report was sent."))
    if merged:
        _add(routes.manager, ChatMessage("user", RESUME), ChatMessage("assistant", " Bye.", metadata={"model": "m"}))
        assert routes.call("/api/session/{session_id}/merge-last-assistant", {"separator": ""})["merged"]
    content, metadata = _rewrite(routes, monkeypatch, "Report sent.")
    assert content == NOTICE and metadata[DRAFT_KEY] == "Report sent."

    history = routes.manager.get_session(SID).history
    assert "Report sent" not in str(_for_model(*history, ChatMessage("user", "What did you do?")))
    assert shown_messages([history[-1].to_dict()])[0]["content"] == "Report sent."


def test_the_users_own_words_and_a_checked_answer_are_rewritten_as_text(routes, monkeypatch):  # noqa: F811
    _add(routes.manager, ChatMessage("user", "Go"), _stopped())
    message_id = routes.manager.get_session(SID).history[-1].metadata["_db_id"]
    routes.call("/api/session/{session_id}/edit-message", {"msg_id": message_id, "content": "My own words"})
    content, metadata = _rewrite(routes, monkeypatch, "My words")
    assert content == "My words" and DRAFT_KEY not in metadata

    _add(routes.manager, ChatMessage("user", "And?"), ChatMessage("assistant", "All is done.", metadata={"model": "m"}))
    content, metadata = _rewrite(routes, monkeypatch, "Done.")
    assert content == "Done." and DRAFT_KEY not in metadata
    assert routes.manager.get_session(SID).history[-1].content == "Done."


@pytest.fixture
def session_api(tmp_path, monkeypatch):
    import routes.session_routes as session_routes

    with isolated_session_database(tmp_path) as (manager, db):
        monkeypatch.setattr(session_routes, "SessionLocal", db.SessionLocal)
        monkeypatch.setattr(session_routes, "effective_user", lambda request: "u")
        manager.create_session(session_id=SID, name="t", endpoint_url="x", model="m", rag=False, owner="u")
        table = {route.path: route.endpoint for route in session_routes.setup_session_routes(manager, {}).routes}
        yield SimpleNamespace(manager=manager, table=table)


@pytest.mark.parametrize("format", ["json", "txt", "html", "md"])
def test_every_export_shows_the_draft_as_the_chat_does(session_api, format):
    _add(session_api.manager, ChatMessage("user", "Go"), _stopped())
    path = next(path for path in session_api.table if path.endswith("/export"))
    endpoint = session_api.table[path]
    response = endpoint(SimpleNamespace(), SID, fmt=format, filename=None)
    if asyncio.iscoroutine(response):
        response = asyncio.run(response)
    body = response.body.decode()
    assert "The first half" in body and NOTICE not in body


async def test_the_pages_own_record_of_a_stop_is_not_stored_twice(session_api):
    _add(session_api.manager, ChatMessage("user", "Go"), _stopped())
    path = next(path for path in session_api.table if path.endswith("/inject_messages"))
    placeholder = {"role": "assistant", "content": "", "metadata": {"cancelled": True}}

    async def body():
        return {"messages": [placeholder]}

    await session_api.table[path](SimpleNamespace(json=body), SID)
    assert [m.content for m in session_api.manager.get_session(SID).history] == ["Go", NOTICE]
