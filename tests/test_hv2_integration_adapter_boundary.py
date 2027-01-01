"""Executable boundary probes, not a durable runtime adapter.

Real B2 admission/attachment cannot make the current real B3 engine durable.
Owner interfaces R-A1/R-B1/R-B2 must be supplied before positive wiring.
"""
from contextlib import aclosing

import pytest

from src.agent_runtime.canonical_engine import stream_execution
from src.agent_runtime.canonical_profiles import MAIN_PROFILE, WRAPPED_COMPACT_PROFILE
from src.agent_runtime.canonical_selection import candidate_enrollment
from src.agent_runtime.durability.contracts import Conflict, OutcomeUnknown, PreparedRequestV1
from src.agent_runtime.durability.store import ExecutionStore
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation
from src.agent_runtime.journal import ActionJournal
from tests.test_hv2_lane_a_session_save import context  # noqa: F401


def _events(database, execution_id):
    raw = database.engine.raw_connection()
    try:
        return [row[0] for row in raw.execute(
            'SELECT kind FROM b2_events WHERE logical_execution_id=? ORDER BY seq',
            (execution_id,))]
    finally:
        raw.close()


@pytest.mark.parametrize('profile', [MAIN_PROFILE, WRAPPED_COMPACT_PROFILE],
                         ids=lambda profile: profile.name)
async def test_real_attachment_is_still_refused_by_real_engine(context, monkeypatch, profile):
    from src import llm_core, tool_execution
    _, database, store, _, _, authority = context
    admitted = store.admit(authority, 'unsupported-b3', PreparedRequestV1('prepared-b3', '0' * 64, 'main'))
    journal = ActionJournal(effects=EffectLog('c' * 32, directory=store.evidence.directory))
    invocation = ExecutionInvocation(journal, authority)
    cursor, attachment = store.attach_attempt(admitted.cursor, admitted.ticket, invocation)
    cursor, permit = store.grant_invocation_start(cursor, admitted.ticket, attachment)
    entered = []

    async def provider(**kwargs):
        entered.append('provider')
        pytest.fail('unsupported durable cohort entered provider')
        yield ''

    async def dispatch(*args, **kwargs):
        entered.append('tool')
        pytest.fail('unsupported durable cohort entered dispatcher')

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    monkeypatch.setattr(tool_execution, 'execute_tool_block', dispatch)
    options = {'endpoint_url': 'http://invalid.test', 'model': 'synthetic',
               'messages': [{'role': 'user', 'content': 'probe'}], 'owner': 'owner',
               'session_id': 's1', 'durable_attachment': attachment}
    # Exercise the real one-use permit with the real engine refusal. This test
    # does not install production wiring or replace B3's cohort check.
    with bind_invocation(invocation), candidate_enrollment(), store.enter(permit):
        async with aclosing(stream_execution(options, profile)) as stream:
            chunks = [chunk async for chunk in stream]
        with pytest.raises(Conflict, match='active body'):
            store.milestone(cursor, admitted.ticket, 'cleanup_settled', reference='not-settled')
    assert entered == []
    assert any('B2 durable attachment' in chunk for chunk in chunks)
    assert 'data: [DONE]\n\n' not in chunks
    assert _events(database, cursor.logical_execution_id) == [
        'execution_admitted', 'attempt_allocated', 'invocation_attached', 'invocation_start_granted']
    with pytest.raises(Conflict):
        with store.enter(permit):
            pytest.fail('permit replay entered body')


@pytest.mark.parametrize('failure', [None, 'before_commit', 'after_commit'])
def test_duplicate_or_ambiguous_admission_has_no_body_capability(context, failure):
    _, database, store, _, _, authority = context
    request = PreparedRequestV1('prepared-duplicate', '0' * 64, 'main')
    if failure is None:
        first = store.admit(authority, 'duplicate-probe', request)
        assert first.ticket is not None
    else:
        def fail(stage):
            if stage == failure:
                raise OSError('admission acknowledgment unavailable')
        store.failpoint = fail
        with pytest.raises((OSError, OutcomeUnknown)):
            store.admit(authority, 'duplicate-probe', request)
    # Same-key lookup through a new real writer demonstrates the store contract.
    # A real ingress lookup-only response is blocked on the owner interfaces.
    fresh = ExecutionStore(store.factory, settings=store.settings, ownership=store.ownership,
                           session_binding=store.session_binding, evidence=store.evidence, enabled=True)
    observed = fresh.admit(authority, 'duplicate-probe', request)
    assert observed.created is (failure == 'before_commit')
    if failure != 'before_commit':
        assert observed.ticket is None
        with pytest.raises(Conflict):
            fresh.attach_attempt(observed.cursor, observed.ticket, ExecutionInvocation(ActionJournal(), authority))
    assert _events(database, observed.cursor.logical_execution_id) == ['execution_admitted', 'attempt_allocated']
    raw = database.engine.raw_connection()
    try:
        assert raw.execute('SELECT COUNT(*) FROM b2_journals WHERE logical_execution_id=?',
                           (observed.cursor.logical_execution_id,)).fetchone() == (0,)
    finally:
        raw.close()
