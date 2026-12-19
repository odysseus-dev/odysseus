"""Offline checks for producer boundaries with absent inherited authority."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.agent_runtime.authority import RequestAuthority
from src.bg_monitor import _drain_agent
from src.task_scheduler import TaskScheduler
from services.skills.agent_runner import run_audit_arm
from tests.test_canonical_execution_candidate import call, frames, script


@pytest.mark.asyncio
async def test_background_with_empty_snapshot_offers_no_tools_and_records_denial(monkeypatch):
    sess = SimpleNamespace(endpoint_url="http://fixture.invalid/v1", model="model", id="session", owner="alice")
    requests = script(monkeypatch, [frames(call("read_file", arguments={"path": "target.txt"})),
                                    frames(answer="The file could not be read.")])
    result = await _drain_agent(sess, [{"role": "user", "content": "Read the file"}],
                                request_authority=RequestAuthority.empty(owner=sess.owner, session_id=sess.id))
    assert requests
    for provider, _, _, authority in requests:
        assert authority.inherited
        assert not provider.get("tools")
    action, = requests[0][2].actions
    assert action.outcome["blocked"]
    assert not action.execution_attempted
    assert not action.outcome["approval_pending"]
    assert result.refusals == [{"tool": "read_file", "round": None}]


@pytest.mark.asyncio
async def test_scheduler_missing_snapshot_offers_no_tools(monkeypatch):
    endpoint = "http://127.0.0.1:49151/v1"
    monkeypatch.setattr("core.database.SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("src.endpoint_resolver.resolve_owner_registered_endpoint", lambda *_: SimpleNamespace())
    monkeypatch.setattr("src.endpoint_resolver.resolve_endpoint_runtime", lambda *_, **_options: (endpoint, ""))
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", AsyncMock())
    monkeypatch.setattr("src.task_endpoint.resolve_task_candidates", lambda **_: [])
    requests = script(monkeypatch, [frames(answer="A summary.")])
    task = SimpleNamespace(owner="alice", name="fixture", max_steps=2, prompt="Give a summary.",
                           task_type="llm", action=None, request_authority_json=None)
    await TaskScheduler(session_manager=None)._run_agent_loop(endpoint, "model", task, "session")
    provider, _, _, authority = requests[0]
    assert authority.inherited
    assert not provider.get("tools")


@pytest.mark.asyncio
async def test_skill_audit_without_ambient_authority_offers_no_tools(monkeypatch):
    requests = script(monkeypatch, [frames(answer="Audit summary.")])
    answer, _, approval = await run_audit_arm([{"role": "user", "content": "Audit fixture"}],
                                                "http://fixture.invalid/v1", "model", {}, "alice")
    provider, _, _, authority = requests[0]
    assert authority.inherited
    assert not provider.get("tools")
    assert answer.endswith("Audit summary.") and approval is None
