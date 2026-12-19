"""Production producer enrollment with deterministic provider frames."""
from asyncio import create_task
from contextlib import aclosing
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from services.skills.agent_runner import run_audit_arm
from src import bg_monitor
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.canonical_adapter import stream_application_turn
from src.agent_runtime.canonical_selection import candidate_enrollment
from tests.test_canonical_execution_candidate import frames, script


@pytest.mark.asyncio
async def test_background_real_canonical_turn(monkeypatch):
    sess = SimpleNamespace(endpoint_url="http://inert", model="fixture", id="background", owner="alice")
    requests = script(monkeypatch, [frames(answer="The background job has finished.")])
    authority = RequestAuthority.empty(owner=sess.owner, session_id=sess.id)
    result = await bg_monitor._drain_agent(
        sess, [{"role": "user", "content": "Summarize the finished job."}], authority,
    )
    assert result.safe_to_complete
    assert "background job has finished" in result.answer
    assert len(requests) == 1
    assert requests[0][3].is_policy_restriction_of(replace(authority, inherited=True))


@pytest.mark.asyncio
async def test_skill_audit_traverses_canonical_turn(monkeypatch):
    requests = script(monkeypatch, [frames(answer="Synthetic audit response.")])
    transcript, _, approval = await run_audit_arm(
        [{"role": "user", "content": "Summarize this fixture."}],
        "http://inert", "fixture", {}, "alice",
    )
    assert transcript == "\n--- round 1 ---\nSynthetic audit response."
    assert approval is None
    assert len(requests) == 1
    assert requests[0][3].bound_to(owner="alice", session_id=None, workspace=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["missing", "different_owner", "copied_enrollment"])
async def test_root_admission_rejects_unbound_authority(monkeypatch, reason):
    requests = script(monkeypatch, [])
    options = dict(owner="alice", session_id="background", max_tokens=0,
                   max_rounds=1, max_tool_calls=0, context_length=0)
    if reason != "missing":
        options["request_authority"] = RequestAuthority.empty(
            owner="bob" if reason == "different_owner" else "alice", session_id="background",
        )

    async def consume():
        async with aclosing(stream_application_turn(
            "http://inert", "fixture", [{"role": "user", "content": "Fixture."}], **options,
        )) as stream:
            return [chunk async for chunk in stream]

    if reason == "copied_enrollment":
        with candidate_enrollment():
            chunks = await create_task(consume())
        _assert_admission_error(chunks, "belongs to another task")
    else:
        _assert_admission_error(await consume(), "sealed root authority")
    assert not requests


def _assert_admission_error(chunks, message):
    chunk, = chunks
    prefix = "event: error\ndata: "
    assert chunk.startswith(prefix)
    payload = json.loads(chunk[len(prefix):])
    assert payload["status"] == 400
    assert payload["phase"] == "admission"
    assert payload["fallback_eligible"] is False
    assert message in payload["error"]


@pytest.mark.asyncio
async def test_teacher_canonical_invocation_requires_the_bound_parent_log(monkeypatch):
    from src.agent_runtime.completion import bind_takeover_effects
    from src.agent_runtime.effect_log import EffectLog

    authority = RequestAuthority.empty(owner="alice", session_id="teacher-fixture")
    parent_id = "a" * 32
    effects = EffectLog(parent_id, durable=False)
    requests = script(monkeypatch, [frames(answer="The teacher processed the fixture.")])

    async def consume():
        async with aclosing(stream_application_turn(
            "http://inert", "fixture", [{"role": "user", "content": "Fixture."}],
            owner="alice", session_id="teacher-fixture", request_authority=authority,
            max_tokens=1024, max_rounds=1, max_tool_calls=0, context_length=0,
            _is_teacher_run=True, _parent_run_id=parent_id,
        )) as stream:
            return [chunk async for chunk in stream]

    _assert_admission_error(await consume(), "sealed deferred parent")
    assert not requests
    with bind_takeover_effects(parent_id, effects):
        assert "data: [DONE]\n\n" in await consume()
    invocation = requests[0][1]
    assert invocation.parent_journal_invocation_id == parent_id
    assert invocation.journal.effects is effects
    assert invocation.authority.is_policy_restriction_of(authority)
