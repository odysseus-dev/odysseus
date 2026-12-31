"""Real-component safety infrastructure. Passing is preparation, not M1/M2/M3.

The durable B3 binding is absent. These tests never enroll by dropping an
attachment or replacing the dispatcher/store/provider owner hooks.
"""
import asyncio
import copy
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest

from src.agent_runtime.durability.contracts import (
    Conflict, OperationReservation, OutcomeUnknown, PreparedRequestV1,
)
from src.agent_runtime.durability.inspection import inventory
from src.agent_runtime.durability.store import ExecutionStore
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.journal import ActionJournal
from tests.test_hv2_lane_a_session_save import context  # noqa: F401


def _fresh(store):
    return ExecutionStore(store.factory, settings=store.settings, ownership=store.ownership,
                          session_binding=store.session_binding, evidence=store.evidence, enabled=True)


@pytest.mark.parametrize('barrier', ['body', 'dispatch'])
@pytest.mark.parametrize('stage', ['before_commit', 'after_commit'])
def test_ambiguous_start_never_reissues_execution_permission(context, barrier, stage):
    _, database, store, _, _, authority = context
    key = f'{barrier}-{stage}'
    request = PreparedRequestV1(key, '0' * 64, 'main')
    admitted = store.admit(authority, key, request)
    journal = ActionJournal(effects=EffectLog('d' * 32, directory=store.evidence.directory))
    invocation = ExecutionInvocation(journal, authority)
    cursor, attachment = store.attach_attempt(admitted.cursor, admitted.ticket, invocation)
    if barrier == 'dispatch':
        cursor, body = store.grant_invocation_start(cursor, admitted.ticket, attachment)
        with store.enter(body):
            pass  # no provider execution or cleanup receipt is fabricated
        action_id = journal.run_id + ':action:1'
        reservation = OperationReservation(journal.run_id, action_id, action_id,
                                            '1' * 64, '2' * 64, 'classified_read')
        cursor = store.prepare_operation(cursor, admitted.ticket, attachment, reservation)

    def fail(point):
        if point == stage:
            raise OSError('synthetic acknowledgment loss')

    store.failpoint = fail
    with pytest.raises((OSError, OutcomeUnknown)):
        if barrier == 'body':
            store.grant_invocation_start(cursor, admitted.ticket, attachment)
        else:
            store.grant_dispatch(cursor, admitted.ticket, attachment, reservation, revalidate=lambda _: True)
    raw = database.engine.raw_connection()
    try:
        kinds = [r[0] for r in raw.execute(
            'SELECT kind FROM b2_events WHERE logical_execution_id=? ORDER BY seq',
            (cursor.logical_execution_id,))]
    finally:
        raw.close()
    event = 'invocation_start_granted' if barrier == 'body' else 'dispatch_granted'
    assert (event in kinds) is (stage == 'after_commit')
    # After known rollback the old live owner may still have a capability. A
    # fresh lookup never resurrects it, even when the committed event is visible.
    fresh = _fresh(store)
    observed = fresh.admit(authority, key, request)
    assert not observed.created and observed.ticket is None
    with pytest.raises(Conflict):
        fresh.attach_attempt(observed.cursor, observed.ticket, invocation)


async def test_two_sessions_hold_independent_body_permits(context):
    from src.agent_runtime.authority import RequestAuthority
    _, database, store, _, _, _ = context
    with database.SessionLocal() as session:
        session.add(database.Session(id='s2', owner='owner', name='second',
                                     endpoint_url='inert', model='inert'))
        session.commit()
    both_entered = asyncio.Event()
    entered = set()

    async def one(session_id, index):
        authority = RequestAuthority.empty(owner='owner', session_id=session_id)
        admission = store.admit(authority, session_id, PreparedRequestV1(session_id, '0' * 64, 'main'))
        invocation = ExecutionInvocation(ActionJournal(effects=EffectLog(
            f'{index:032x}', directory=store.evidence.directory)), authority)
        cursor, attachment = store.attach_attempt(admission.cursor, admission.ticket, invocation)
        cursor, permit = store.grant_invocation_start(cursor, admission.ticket, attachment)
        with store.enter(permit):
            entered.add(session_id)
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), 2)
            with pytest.raises(Conflict, match='active body'):
                store.milestone(cursor, admission.ticket, 'cleanup_settled', reference='premature')
        with pytest.raises(Conflict):
            with store.enter(permit):
                pytest.fail('spent permit reentered')
        return attachment

    first, second = await asyncio.gather(one('s1', 111), one('s2', 112))
    assert first.logical_execution_id != second.logical_execution_id
    assert entered == {'s1', 's2'}


def test_owner_supplied_wal_inventory_is_read_only_and_never_resumable(context):
    _, database, store, cursor, ticket, authority = context
    # inventory() already accepts a caller-owned query-only read transaction.
    # This exercises that supported primitive, not the missing bootstrap adapter.
    path = Path(database.engine.url.database).resolve()
    raw = sqlite3.connect(path, isolation_level=None)
    try:
        assert raw.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        raw.execute('PRAGMA query_only=ON')
        raw.execute('BEGIN')
        before = raw.execute('SELECT count(*) FROM b2_events').fetchone()[0]
        result = inventory(raw, authority, store.evidence)
        assert len(result) == 1
        assert result[0].logical_execution_id == cursor.logical_execution_id
        assert result[0].control_state == 'active' and not result[0].resumable
        assert 'unfinished_execution_no_automatic_resume' in result[0].issues
        assert raw.execute('SELECT count(*) FROM b2_events').fetchone()[0] == before
        assert not hasattr(result[0], 'ticket')
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            raw.execute("UPDATE sessions SET name='forbidden'")
    finally:
        raw.close()


def test_raw_multiturn_history_is_supported_and_preserved():
    from src.agent_runtime.canonical_engine import check_supported
    messages = [{'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': 'answer'},
                {'role': 'user', 'content': 'next'}]
    original = copy.deepcopy(messages)
    check_supported({'endpoint_url': 'http://invalid.test', 'model': 'synthetic', 'messages': messages})
    assert messages == original


def test_effective_authority_is_distinct_even_for_noop_restriction(context):
    _, _, _, _, _, authority = context
    effective = authority.restrict(None, ())
    assert effective is not authority and effective == authority
    assert replace(authority) is not authority
