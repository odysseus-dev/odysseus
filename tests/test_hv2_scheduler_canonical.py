"""Directed scheduled admission and failover under synthetic provider transport."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.agent_runtime.authority import seal_task_authority
from src.agent_runtime.invocation import current_invocation
from src.endpoint_resolver import build_chat_url
from src.task_scheduler import TaskScheduler


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected", [(503, True), (403, False)])
async def test_scheduler_uses_one_admitted_invocation_for_provider_failover(monkeypatch, failure, expected):
    primary = "http://127.0.0.1:49151/v1"
    alternate = "http://127.0.0.1:49152/v1"
    owner, session_id = "alice", "fixture-session"
    monkeypatch.setattr("core.database.SessionLocal", lambda: SimpleNamespace(close=lambda: None))

    def resolve(db, selected, requested_owner):
        assert selected == primary and requested_owner == owner
        return SimpleNamespace()

    monkeypatch.setattr("src.endpoint_resolver.resolve_owner_registered_endpoint", resolve)
    monkeypatch.setattr("src.endpoint_resolver.resolve_endpoint_runtime", lambda ep, owner: (primary, ""))
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", AsyncMock())
    monkeypatch.setattr("src.task_endpoint.resolve_task_candidates", lambda **kwargs: [
        (kwargs["fallback_url"], kwargs["fallback_model"], kwargs["fallback_headers"]),
        (build_chat_url(alternate), "alternate", {}),
    ])
    monkeypatch.setattr("src.llm_core.get_context_length", lambda *args: 128_000)
    calls = []

    async def stream(url, model, messages, **kwargs):
        invocation = current_invocation()
        assert invocation.authority.bound_to(owner=owner, session_id=session_id, workspace=None)
        calls.append((model, invocation, messages))
        if model == "primary":
            yield 'event: error\ndata: {"status":%d,"error":"synthetic rejection"}\n\n' % failure
        else:
            yield 'data: {"delta":"The task completed."}\n\n'
            yield 'data: [DONE]\n\n'

    monkeypatch.setattr("src.llm_core.stream_llm", stream)
    task = SimpleNamespace(
        owner=owner, name="Synthetic task", max_steps=2, prompt="Summarize this fixture.",
        task_type="llm", action=None,
    )
    task.request_authority_json = seal_task_authority(task.prompt, task.task_type, task.action, owner=owner)
    result = await TaskScheduler(session_manager=None)._run_agent_loop(primary, "primary", task, session_id)
    assert [call[0] for call in calls] == (["primary", "alternate"] if expected else ["primary"])
    assert result.outcome.safe_to_complete is expected, result.outcome
    if expected:
        assert calls[0][1] is calls[1][1]
        assert result == "The task completed."
        assert result.outcome.actual_model == "alternate"
