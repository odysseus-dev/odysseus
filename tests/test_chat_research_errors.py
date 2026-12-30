"""Chat reloads saved history when the research stream announces completion."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers.database import isolated_session_database


@pytest.mark.parametrize("outcome, expected", [
    ("timeout", "Research timed out after 0.02s. The model may be too slow for deep research."),
    ("probe", "Cannot reach model 'fixture-model' — connection refused"),
    ("done", "Completed research report"),
])
def test_chat_research_history(tmp_path, monkeypatch, outcome, expected):
    from routes import chat_helpers, chat_routes, session_routes
    from src import research_handler

    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr(research_handler, "RESEARCH_DATA_DIR", tmp_path)
    handler = research_handler.ResearchHandler()
    question = "Compare two cars"
    monkeypatch.setattr(handler, "synthesize_query", AsyncMock(return_value=question))
    if outcome == "timeout":
        async def stall(*args, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(handler, "call_research_service", stall)
        monkeypatch.setattr(handler, "start_research", partial(handler.start_research, hard_timeout=0.02))
    elif outcome == "probe":
        monkeypatch.setattr("src.llm_core.llm_call_async", AsyncMock(side_effect=ConnectionError("connection refused")))
    else:
        monkeypatch.setattr(handler, "call_research_service", AsyncMock(return_value=expected))

    context = chat_helpers.ChatContext(
        preface=[], rag_sources=[], web_sources=[], used_memories=[],
        messages=[{"role": "user", "content": question}],
        context_length=4096, was_compacted=False, user=None, uprefs={},
        preset=chat_helpers.PresetInfo(0.2, 128, None, None),
        preprocessed=chat_helpers.PreprocessedMessage("", "", "", [], []),
    )
    monkeypatch.setattr(chat_routes, "build_chat_context", AsyncMock(return_value=context))
    with isolated_session_database(tmp_path) as (manager, database):
        for module in (chat_routes, chat_helpers, session_routes):
            monkeypatch.setattr(module, "SessionLocal", database.SessionLocal)
        with database.SessionLocal() as db:
            db.add(database.Session(id="research-chat", name="Research",
                                    endpoint_url="http://model.invalid/v1", model="fixture-model"))
            db.add(database.ModelEndpoint(id="fixture", name="Fixture", base_url="http://model.invalid/v1"))
            db.commit()
        app = FastAPI()
        app.include_router(chat_routes.setup_chat_routes(
            manager, SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), handler, SimpleNamespace(),
        ))
        with TestClient(app) as client:
            # Compare mode bypasses the initial clarification turn.
            response = client.post("/api/chat_stream", data={
                "message": question, "session": "research-chat", "use_research": "true",
                "compare_mode": "true", "no_memory": "true", "use_rag": "false",
            })
        assert response.status_code == 200, response.text
        assert '"research_done"' in response.text
        with database.SessionLocal() as db:
            reply = db.query(database.ChatMessage).filter_by(session_id="research-chat", role="assistant").one()
            assert reply.content == expected
            metadata = json.loads(reply.meta_data)
            if outcome == "done":
                assert metadata["research"] is True
                assert not metadata.get("failed")
            else:
                assert metadata["failed"] is True
                assert metadata["failure"] == {"status": 500, "message": expected}
                assert not metadata.get("research")
