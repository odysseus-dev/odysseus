"""Chat: a turn against the stub provider comes back rendered and saved.

The buffered and the streamed path are both checked because the UI uses
the streamed one and the agent's own loop uses the buffered one, and a
decomposition can break either alone.
"""
from __future__ import annotations

import json

import pytest

from tests.smoke.stub_provider import MODEL_PRIMARY, reply_for

CHAT_PATH = "/api/chat"
CHAT_STREAM_PATH = "/api/chat_stream"
HISTORY_PATH = "/api/history"

PROMPT = "Smoke check: reply with anything."


def test_buffered_turn_returns_the_provider_reply(client, chat_session, stub_provider):
    response = client.post(CHAT_PATH, json={"message": PROMPT, "session": chat_session})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body.get("response") == reply_for(MODEL_PRIMARY), body
    assert body.get("model") == MODEL_PRIMARY, body
    # The app prefaces the turn with its own date/time context block, so
    # the prompt is contained in what the provider saw rather than equal
    # to it.
    assert any(PROMPT in seen for seen in stub_provider.recorder.prompts()), (
        "the prompt never reached the provider, so the reply came from "
        "somewhere other than the model path"
    )


def test_streamed_turn_emits_the_reply_and_saves_the_message(client, chat_session):
    deltas, saved = [], []
    with client.stream("POST", CHAT_STREAM_PATH,
                       json={"message": PROMPT, "session": chat_session}) as response:
        assert response.status_code == 200
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[len("data: "):].strip()
            if payload == "[DONE]":
                break
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            if "delta" in event:
                deltas.append(str(event["delta"]))
            if event.get("type") == "message_saved":
                saved.append(event.get("id"))

    assert "".join(deltas) == reply_for(MODEL_PRIMARY), deltas
    assert saved and saved[0], "the stream never reported the assistant turn as saved"


def test_the_turn_is_in_the_session_history(client, chat_session):
    client.post(CHAT_PATH, json={"message": PROMPT, "session": chat_session})
    response = client.get(f"{HISTORY_PATH}/{chat_session}")
    assert response.status_code == 200, response.text
    messages = response.json().get("history") or []
    rendered = [str(m.get("content") or "") for m in messages]
    assert any(PROMPT in text for text in rendered), rendered
    assert any(reply_for(MODEL_PRIMARY) in text for text in rendered), rendered


@pytest.mark.parametrize(("model", "followup", "literal"), [
    (MODEL_PRIMARY, "Repeat the ticket.", False),
    ("Ajax", "What ticket did I give you?", False),
    ("Ajax", "Repeat the ticket.", True),
])
def test_incognito_agent_reuses_only_temporary_history(client, stub_endpoint, stub_provider, model, followup, literal):
    response = client.post("/api/session", data={
        "name": "temporary", "model": model, "endpoint_id": stub_endpoint,
        "incognito": "true", "skip_validation": "true",
    })
    assert response.status_code == 200, response.text
    session = response.json()["id"]
    try:
        response = client.post(CHAT_PATH, json={"session": session, "message": "Skip this"})
        assert response.status_code == 400
        for turn, prompt in enumerate(("The ticket is CYAN-18. Reply only OK.", followup)):
            stub_provider.recorder.clear()
            response = client.post(CHAT_STREAM_PATH, data={
                "session": session, "message": prompt, "mode": "agent",
                "selected_model": model, "selected_endpoint_id": stub_endpoint,
                "allow_bash": "false", "allow_web_search": "false", "workspace_off": "true",
            })
            assert response.status_code == 200
            if turn and literal:
                events = [json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: {")]
                assert "".join(e.get("delta", "") for e in events) == "CYAN-18"
                assert not stub_provider.recorder.calls
            else:
                assert any("CYAN-18" in seen for seen in stub_provider.recorder.prompts())
            if turn and not literal:
                assert any(
                    item.get("role") == "assistant" and reply_for(model) in str(item.get("content"))
                    for call in stub_provider.recorder.calls for item in call.get("messages", [])
                )
            assert not client.get(f"/api/session/{session}/export?fmt=json").json()["messages"]
    finally:
        client.delete(f"/api/session/{session}")


def test_ajax_greeting_omits_tool_schemas(client, stub_endpoint, stub_provider):
    response = client.post("/api/session", data={
        "name": "greeting", "model": "Ajax", "endpoint_id": stub_endpoint, "skip_validation": "true",
    })
    assert response.status_code == 200, response.text
    session = response.json()["id"]
    try:
        stub_provider.recorder.clear()
        response = client.post(CHAT_STREAM_PATH, data={
            "session": session, "message": "Hi!", "mode": "agent",
            "selected_model": "Ajax", "selected_endpoint_id": stub_endpoint, "workspace_off": "true",
        })
        assert response.status_code == 200
        calls = [call for call in stub_provider.recorder.calls if call.get("stream")]
        assert calls and not calls[0].get("tools")
    finally:
        client.delete(f"/api/session/{session}")
