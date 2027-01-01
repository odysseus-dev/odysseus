"""Engine context must survive a Stop even after closing the email reader."""
import asyncio
import json

import pytest

from core.models import ChatMessage, Session
from routes.chat_helpers import _attach_history_coordinates
from src.agent_runtime.canonical_history import gate_timeline, validate_raw_history
from src.stopped_answers import DRAFT_KEY, RESUME_LABEL, with_resumed_draft
from src.tool_capabilities import ToolRunSecurityContext
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import candidate, frames, request, run, script  # noqa: F401
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint


@pytest.mark.parametrize("reader", [False, True])
async def test_context_survives_stop(monkeypatch, security_admin, reader):  # noqa: F811
    options = request(security_admin, "main")
    options["messages"] = [{"role": "user", "content": "Please summarize."}]
    if reader:
        options["active_email"] = {"uid": "fixture", "account": "example", "body_preview": "Lunch tomorrow."}
    sent = script(monkeypatch, [frames(answer="A picnic.")])
    _, events = await run(options)
    messages = sent[0][0]["messages"]
    assert any((m.get("metadata") or {}).get("source") == "active email reader" for m in messages) == reader

    # Replay the engine output up to the first text, then disconnect.
    chunks = []
    for event in events:
        chunks.append(f"data: {json.dumps(event)}\n\n")
        if event.get("delta"):
            break
    state = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", state, capture_completion=True,
                                     agent_chunks=[*chunks, asyncio.CancelledError()])
    req = _RouteRequest("agent")
    if reader:
        req._form.update(active_email_uid="fixture", active_email_account="example")
    stream = (await endpoint(req)).body_iterator
    with pytest.raises(asyncio.CancelledError):
        async for chunk in stream:
            assert "_turn_sources" not in str(chunk)
    stopped, = [m for m in state["added_messages"] if m.role == "assistant"]
    assert stopped.metadata[DRAFT_KEY] == "A picnic."
    assert "Lunch tomorrow" not in str(stopped.metadata)
    for followup in ("Continue from where you left off.", "New topic"):
        history = [ChatMessage("user", "Please summarize."), stopped, ChatMessage("user", followup)]
        session = Session("s", "chat", "https://fixture.invalid", "m", history=history)
        messages = with_resumed_draft(_attach_history_coordinates(session.get_context_messages(), history), history)
        assert (RESUME_LABEL in messages[1]["content"]) == followup.startswith("Continue")
        gate = ToolRunSecurityContext()
        gate.observe_messages(gate_timeline(validate_raw_history(messages), messages))
        assert gate.external_origin_seen == reader
