"""Canonical student and Teacher execute under one effect lineage."""
from contextlib import aclosing
from unittest.mock import AsyncMock
import json

import pytest

from src.agent_runtime.canonical_adapter import stream_application_turn
from src.agent_runtime.invocation import current_invocation
from src.agent_runtime.journal import current_journal
from src import settings, teacher_escalation
from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import DONE, frames, request, script


@pytest.mark.asyncio
@pytest.mark.parametrize('workload,degraded', [('foreground', False), ('background', False), ('foreground', True)])
async def test_canonical_teacher_handoff(monkeypatch, security_admin, workload, degraded):
    allowed = {'teacher_enabled': True, 'teacher_model': 'teacher-model'}
    get_setting = settings.get_setting

    def setting(key, default=None):
        return allowed[key] if key in allowed else get_setting(key, default)

    monkeypatch.setattr(settings, 'get_setting', setting)
    monkeypatch.setattr(
        'src.ai_interaction._resolve_model',
        lambda spec, owner: ('http://teacher.invalid/v1', spec, {}),
    )

    def evaluate(_events, answer):
        return ('failure', 'synthetic student failure') if answer == 'student failed' else ('ok', '')

    monkeypatch.setattr(teacher_escalation, 'evaluate_turn_regex', evaluate)
    distill = AsyncMock(return_value='NO_SKILL')
    monkeypatch.setattr(teacher_escalation, '_call_teacher', distill)
    expected_takeover = workload == 'foreground' and not degraded
    if degraded:
        from src.agent_runtime.effect_log import EffectLog

        def assessments(log):
            log.degraded = True
            return ()

        monkeypatch.setattr(EffectLog, 'assessments', assessments)

    output = [frames(answer='student failed')]
    if expected_takeover:
        output.append(frames(answer='teacher answered'))
    calls = script(monkeypatch, output)

    options = request(security_admin, 'main', max_tokens=1024, max_tool_calls=0, context_length=4096,
                      active_email={'uid': 'fixture-email', 'body_preview': 'Scoped preview fixture.'})
    async with aclosing(stream_application_turn(**options, workload=workload)) as stream:
        chunks = [chunk async for chunk in stream]

    assert chunks.count(DONE) == 1
    assert not any(chunk.startswith('event: error') for chunk in chunks)
    assert current_invocation() is current_journal() is None
    events = [json.loads(chunk[6:]) for chunk in chunks if chunk.startswith('data: ') and chunk != DONE]
    takeovers = [event for event in events if event.get('type') == 'teacher_takeover']
    if not expected_takeover:
        assert len(calls) == 1
        assert not takeovers
        distill.assert_not_awaited()
        return
    assert len(calls) == 2 and len(takeovers) == 1
    parent, child = (record[1] for record in calls)
    assert child.parent_journal_invocation_id == parent.journal_invocation_id == takeovers[0]['parent_run_id']
    assert child.journal.effects is parent.journal.effects
    assert child.authority.is_policy_restriction_of(parent.authority)
    assert not any(grant.tool == "apply_patch" for grant in child.authority.grants)
    for request_options, *_ in calls:
        preview = next(message for message in request_options['messages']
                       if 'Scoped preview fixture.' in message['content'])
        assert preview['role'] == 'user' and preview['metadata']['trusted'] is False
        assert not {'send_email', 'apply_patch'} & {schema['function']['name'] for schema in request_options['tools']}
    decisions = [event for event in events if event.get('type') == 'completion_decision']
    assert len(decisions) == 2 and decisions[1]['teacher']
