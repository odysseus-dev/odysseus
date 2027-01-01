"""Isolated deterministic app used only by the Harness V2 browser probe."""
from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import MagicMock

sys.modules.setdefault("fastembed", MagicMock())

from fastapi import HTTPException
import app as application
import routes.chat_routes as chat_routes
import src.agent_runtime.canonical_adapter as canonical_adapter
from src import agent_runs, llm_core
from src import tool_execution
from core.database import Document, SessionLocal


app = application.app
auth = app.state.auth_manager
if not auth.is_configured:
    assert auth.setup("alice", "browser-password-1234")

manager = app.state.session_manager
application.chat_processor.skills_manager = None
for sid, name in (("browser-one", "Browser One"), ("browser-two", "Browser Two"),
                  ("browser-three", "Browser Three")):
    if sid not in manager.sessions:
        manager.create_session(sid, name, "http://fixture.invalid", "fixture-model", owner="alice")

chat_routes._clear_orphaned_session_endpoint = lambda *args, **kwargs: False
chat_routes._post_response_extraction_allowed = lambda **kwargs: False
_canonical_starts = []
_original_canonical = canonical_adapter.stream_execution


async def traced_canonical(options, profile):
    _canonical_starts.append((options.get("session_id"), profile.name))
    async for chunk in _original_canonical(options, profile):
        yield chunk


canonical_adapter.stream_execution = traced_canonical

_held = {"one": asyncio.Event(), "two": asyncio.Event(), "three": asyncio.Event()}
_started = set()
_requests = []
_document_rounds = 0
_document_gate = []
_original_tool_execution = tool_execution.execute_tool_block


async def traced_tool_execution(block, *args, **kwargs):
    if block.tool_type == "create_document":
        security = kwargs.get("security_context")
        _document_gate.append({
            "external_untrusted": security.external_untrusted_context_seen,
            "sources": list(security.external_sources),
        })
    return await _original_tool_execution(block, *args, **kwargs)


tool_execution.execute_tool_block = traced_tool_execution


async def fixture_provider(*args, **kwargs):
    global _document_rounds
    messages = kwargs.get("messages") or args[2]
    user = next((m.get("content") for m in reversed(messages)
                 if m.get("role") == "user"), "")
    session = kwargs.get("session_id")
    _requests.append({"user": str(user), "assistant": [
        str(m.get("content")) for m in messages if m.get("role") == "assistant"]})
    if "hold browser one" in user:
        key = "one"
    elif "hold browser two" in user:
        key = "two"
    elif "hold browser three" in user:
        key = "three"
    else:
        key = None
    if "wait without a word" in user:
        _started.add("silent")
        await asyncio.Event().wait()
    if key:
        _started.add(key)
        yield "data: " + json.dumps({"delta": f"Started {key}."}) + "\n\n"
        await _held[key].wait()
        yield "data: " + json.dumps({"delta": f"Finished {key}."}) + "\n\n"
    elif "fixture provider failure" in user:
        raise RuntimeError("fixture provider failure")
    elif "create a fixture document" in user.casefold():
        _document_rounds += 1
        if _document_rounds == 1:
            yield "data: " + json.dumps({"type": "tool_calls", "calls": [{
                "id": "fixture-doc", "name": "create_document",
                "arguments": json.dumps({"title": "Browser fixture document",
                                         "content": "# Browser fixture content", "language": "markdown"}),
            }]}) + "\n\n"
        else:
            yield "data: " + json.dumps({"delta": "Fixture document created."}) + "\n\n"
    else:
        yield "data: " + json.dumps({"delta": f"Fixture answer in {session}: {user}"}) + "\n\n"
    yield "data: [DONE]\n\n"


llm_core.stream_llm = fixture_provider


@app.get("/__hv2_fixture/state")
async def fixture_state():
    with SessionLocal() as db:
        document_count = db.query(Document).filter(Document.title == "Browser fixture document").count()
    runs = {}
    for sid in ("browser-one", "browser-two", "browser-three"):
        run = agent_runs.get_run(sid)
        if run is not None:
            runs[sid] = {"id": run.run_id, "status": run.status, "subscribers": len(run.subscribers)}
    return {"started": sorted(_started), "canonical_starts": list(_canonical_starts), "runs": runs,
            "requests": list(_requests), "document_count": document_count, "document_gate": list(_document_gate)}


@app.post("/__hv2_fixture/release/{key}")
async def fixture_release(key: str):
    if key not in _held:
        raise HTTPException(404)
    _held[key].set()
    return {"released": key}
