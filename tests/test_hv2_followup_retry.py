"""Follow-up retries preserve the exact producer linkage and execution barrier."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from src import bg_jobs, bg_monitor
from src.agent_runtime.outcome import read_outcome
from tests.test_background_resource_identity import store, seed
from tests.test_wave3_background_followup import monitor_session
from tests.test_hv2_outcome_integrity import ERROR, event, decision


@pytest.mark.parametrize('trace', [
    [event({'type': 'tool_start', 'tool': 'bash'}), ERROR],
    [event({'type': 'metrics', 'data': {'effect_assessments': [{'impact': 'unknown', 'execution': 'interrupted'}]}}), ERROR],
    [event({'type': 'metrics', 'data': {'action_receipts': [{'execution_id': 'dispatched'}]}}), ERROR],
    [event({'delta': 'partial answer'})],
])
async def test_uncertain_effects_never_retried_or_delivered(store, monitor_session, monkeypatch, trace):
    _, rec = seed(store, status='done')
    drain = AsyncMock(return_value=read_outcome(trace))
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE
    assert not monitor_session
    assert not bg_jobs.pending_followups()
    assert not bg_jobs.peek('job').get('followed_up')
    drain.assert_awaited_once()


async def test_transient_provider_error_retries_with_backoff_and_bound(store, monitor_session, monkeypatch):
    _, rec = seed(store, status='done')
    now = [1000.]
    monkeypatch.setattr(bg_monitor, 'time', SimpleNamespace(time=lambda: now[0]))
    drain = AsyncMock(return_value=read_outcome([ERROR]))
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    for attempt in range(1, 4):
        result = await bg_monitor._process_followup(rec)
        assert bg_jobs.peek('job')['followup_attempts'] == attempt
        assert drain.await_count == attempt
        assert not monitor_session
        if attempt < 3:
            assert result is bg_monitor.FollowupResult.RETRYABLE_LATER
            assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.RETRYABLE_LATER
            assert drain.await_count == attempt
            now[0] += 100
        else:
            assert result is bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE
    assert not bg_jobs.pending_followups()


async def test_safe_retry_can_finish_with_same_answer(store, monitor_session, monkeypatch):
    _, rec = seed(store, status='done')
    now = [1000.]
    monkeypatch.setattr(bg_monitor, 'time', SimpleNamespace(time=lambda: now[0]))
    drain = AsyncMock(side_effect=[read_outcome([ERROR]), read_outcome([decision('satisfied'), event({'delta': 'Useful answer.'})])])
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.RETRYABLE_LATER
    now[0] += 100
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.COMPLETED
    assert len(monitor_session) == 1
    assert monitor_session[0][1].content == 'Useful answer.'
    assert bg_jobs.peek('job')['followed_up']


@pytest.mark.parametrize('failure', [RuntimeError('lost stream'), __import__('asyncio').CancelledError()])
async def test_exception_barrier_survives_next_tick(store, monitor_session, monkeypatch, failure):
    _, rec = seed(store, status='done')
    drain = AsyncMock(side_effect=failure)
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    with pytest.raises(type(failure)):
        await bg_monitor._process_followup(rec)
    # Emulate a fresh monitor reading the persisted job after restart.
    rec = bg_jobs.peek('job')
    assert rec['followup_retry_safe'] is False
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE
    drain.assert_awaited_once()
    assert not monitor_session


async def test_background_approval_card_is_delivered_once(store, monitor_session, monkeypatch):
    _, rec = seed(store, status='done')
    approval = {'kind': 'tool_approval', 'approval_id': 'sealed'}
    drain = AsyncMock(return_value=read_outcome([event({'type': 'tool_output', 'tool': 'bash', 'ask_user': approval})]))
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.COMPLETED
    assert monitor_session[0][1].metadata['tool_events'][0]['ask_user'] == approval
    assert monitor_session[0][1].metadata['run_outcome'] == 'awaiting_user'
    assert not bg_jobs.pending_followups()


def test_stale_attempt_cannot_update_replacement_generation(store):
    _, old = seed(store, status='done')
    seed(store, status='done')
    assert not bg_monitor._followup_attempt(old)
    assert 'followup_attempts' not in bg_jobs.peek('job')
    assert not bg_monitor._followup_attempt(old, outcome=read_outcome([ERROR]))
    assert 'followup_retry_safe' not in bg_jobs.peek('job')


async def test_legacy_prose_tuple_cannot_claim_success(store, monitor_session, monkeypatch):
    _, rec = seed(store, status='done')
    monkeypatch.setattr(bg_monitor, '_drain_agent', AsyncMock(return_value=('untrusted success claim', [])))
    with pytest.raises(TypeError, match='RunOutcome'):
        await bg_monitor._process_followup(rec)
    assert not monitor_session
    assert bg_jobs.peek('job')['followup_retry_safe'] is False
    assert not bg_jobs.peek('job').get('followed_up')
