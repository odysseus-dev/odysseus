"""Offline measurements and deterministic regressions for the current store.

No runtime acceptance: B2 barriers and B3 provider bodies are measured as
separate components until source-owner hooks exist. Use -s to retain JSON.
"""
import asyncio
from contextlib import aclosing
import json
from pathlib import Path
import sqlite3
import time

from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import QueuePool

from scripts.hv2_sqlite_contention import (
    contend, distribution, environment, evidence_scaling, lag_during,
    make_store, pragma_values,
)
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.contracts import PreparedRequestV1
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from tests.helpers.database import isolated_session_database


def _session(database, key='s1'):
    with database.SessionLocal() as session:
        session.add(database.Session(id=key, owner='owner', name='synthetic',
                                     endpoint_url='inert', model='inert'))
        session.commit()


def _clone(store, *, factory=None, timeout=100):
    return ExecutionStore(factory or store.factory, settings=StorageSettings('WAL', 'FULL', timeout),
                          ownership=store.ownership, session_binding=store.session_binding,
                          evidence=store.evidence, enabled=True)


async def test_measured_contention_matrix(tmp_path, monkeypatch):
    from core.models import ChatMessage
    report = {'environment': environment(tmp_path)}
    with isolated_session_database(tmp_path) as (manager, database):
        _session(database)
        path = Path(database.engine.url.database).resolve()
        store, timings = make_store(path, path.parent / 'effects')
        authority = RequestAuthority.empty(owner='owner', session_id='s1')
        raw = store.factory()
        try:
            store.settings.configure(raw)
            report['effective_b2_pragmas'] = pragma_values(raw)
        finally:
            raw.close()

        legacy_lower, legacy_save = [], []

        def after_sql(conn, cursor, statement, parameters, context, many):
            if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
                conn.info.setdefault('hv2_first_dml', time.perf_counter())

        def before_commit(conn):
            start = conn.info.pop('hv2_first_dml', None)
            if start is not None:
                legacy_lower.append(time.perf_counter() - start)

        event.listen(database.engine, 'after_cursor_execute', after_sql)
        event.listen(database.engine, 'commit', before_commit)
        try:
            for i in range(30):
                start = time.perf_counter()
                message = ChatMessage('assistant', 'synthetic answer ' + str(i))
                manager._persist_message('s1', message)
                assert message.metadata.get('_db_id')
                legacy_save.append(time.perf_counter() - start)
        finally:
            event.remove(database.engine, 'after_cursor_execute', after_sql)
            event.remove(database.engine, 'commit', before_commit)
        report['legacy_real_message_save'] = {
            'dml_completed_to_commit_requested_lower_bound': distribution(legacy_lower),
            'whole_save_upper_bound': distribution(legacy_save),
            'note': 'uncontended synchronous real SessionManager writes, no await in save'}

        for i in range(30):
            store.admit(authority, f'idle-{i}', PreparedRequestV1('idle', '0' * 64, 'main'))
        report['contention_short_writer'] = await contend(store, database, authority, 'short', hold_ms=10)
        assert report['contention_short_writer']['admitted']
        assert not store.poisoned
        failure_store = _clone(store, timeout=25)
        report['contention_timeout'] = await contend(failure_store, database, authority, 'timeout')
        timeout = report['contention_timeout']
        assert timeout['outcome_unknown'] and not timeout['admitted'] and not timeout.get('ticket')
        assert not failure_store.poisoned
        # A BEGIN lock timeout issues no ticket and does not fence independent submissions.
        assert failure_store.admit(
            authority, 'after-release', PreparedRequestV1('idle', '0' * 64, 'main')
        ).created

        # Demonstrate connection-local PRAGMA leakage using a persistent app pool.
        pool = create_engine(f'sqlite:///{path}', poolclass=QueuePool,
                             pool_size=1, max_overflow=0,
                             connect_args={'check_same_thread': False})
        try:
            raw = pool.raw_connection()
            raw.execute('PRAGMA synchronous=NORMAL')
            raw.execute('PRAGMA busy_timeout=777')
            raw.execute('PRAGMA foreign_keys=OFF')
            before = pragma_values(raw)
            raw.close()
            _clone(store, factory=pool.raw_connection).initialize()
            raw = pool.raw_connection()
            shared = pragma_values(raw)
            raw.execute('PRAGMA synchronous=NORMAL')
            raw.execute('PRAGMA busy_timeout=777')
            raw.execute('PRAGMA foreign_keys=OFF')
            raw.close()
            _clone(store).initialize()  # separate disposable DBAPI connections
            raw = pool.raw_connection()
            dedicated = pragma_values(raw)
            raw.close()
            report['pool_pragmas'] = {'before': before, 'after_shared_b2': shared,
                                      'after_dedicated_b2': dedicated}
            assert shared != before and shared['busy_timeout'] == 100
            assert dedicated == before
        finally:
            pool.dispose()

        # A controlled await inside a write transaction, contrasted with committing
        # first. This is a counterfactual ORM pattern, not an identified app defect.
        shortening = []
        for commit_first in (False, True):
            current = _clone(store)
            with database.SessionLocal() as session:
                session.execute(text("UPDATE sessions SET name='await-experiment' WHERE id='s1'"))
                start = time.perf_counter()
                if commit_first:
                    session.commit()
                competing = asyncio.create_task(asyncio.to_thread(
                    current.admit, authority, f'shorten-{commit_first}',
                    PreparedRequestV1('shorten', '0' * 64, 'main')))
                await asyncio.sleep(.030)
                if not commit_first:
                    session.commit()
                admission = await competing
                assert admission.created
                shortening.append({'commit_before_await': commit_first,
                                   'begin_wait': distribution(timings['begin_wait'][-1:]),
                                   'total_ms': (time.perf_counter() - start) * 1000})
        report['controlled_transaction_shortening'] = shortening

        report['evidence_scaling'] = evidence_scaling(store, authority)
        report['b2_transactions'] = {k: distribution(v) for k, v in timings.items()}

        # Same-file versus separate-file write locks, using bare SQLite to avoid
        # pretending a cross-database durable save adapter already exists.
        other = path.parent / 'independent-control-probe.db'
        with sqlite3.connect(other) as raw:
            raw.execute('CREATE TABLE probe(value INTEGER)')
        with database.SessionLocal() as session:
            session.execute(text("UPDATE sessions SET name='separation-probe' WHERE id='s1'"))
            raw = sqlite3.connect(other, isolation_level=None)
            start = time.perf_counter()
            raw.execute('BEGIN IMMEDIATE')
            raw.execute('INSERT INTO probe VALUES(1)')
            raw.execute('COMMIT')
            report['separate_file_write_while_app_locked_ms'] = (time.perf_counter() - start) * 1000
            raw.close()
            session.rollback()

        report['fake_provider_concurrency'] = await _fake_sessions(monkeypatch, store, database)
    print('HV2_CONTENTION_JSON=' + json.dumps(report, sort_keys=True))


async def _fake_sessions(monkeypatch, store, database):
    from src import llm_core
    from src.agent_runtime.canonical_engine import event as frame, stream_execution
    from src.agent_runtime.canonical_profiles import MAIN_PROFILE
    from src.agent_runtime.canonical_selection import candidate_enrollment
    from src.agent_runtime.effect_log import EffectLog
    from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation
    from src.agent_runtime.journal import ActionJournal
    active = peak = entered = 0
    results = []
    slot = asyncio.Semaphore(1)

    async def provider(**kwargs):
        nonlocal active, peak, entered
        entered += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(.010)
            yield frame({'delta': 'synthetic answer'})
            yield 'data: [DONE]\n\n'
        finally:
            active -= 1

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    for local in (False, True):
        for adjunct_barriers in (False, True):
            for n in (1, 4, 12):
                entered = peak = 0
                session_ids = [f'bench-{local}-{adjunct_barriers}-{n}-{i}' for i in range(n)]
                for session_id in session_ids:
                    _session(database, session_id)

                async def one(i):
                    session_id = session_ids[i]
                    authority = RequestAuthority.empty(owner='owner', session_id=session_id)
                    # Adjunct admission measures B2 cost beside fake cloud work.
                    # It does NOT enroll this B3 body into durable execution.
                    if adjunct_barriers:
                        store.admit(authority, f'cloud-{local}-{n}-{i}',
                                    PreparedRequestV1('cloud', '0' * 64, 'main'))
                    journal = ActionJournal(effects=EffectLog(
                        f'{int(local) + 10:08x}{int(adjunct_barriers):08x}{n:08x}{i:08x}',
                        directory=store.evidence.directory))
                    invocation = ExecutionInvocation(journal, authority)

                    async def body():
                        with bind_invocation(invocation), candidate_enrollment():
                            async with aclosing(stream_execution({
                                'endpoint_url': 'http://invalid.test', 'model': 'synthetic',
                                'messages': [{'role': 'user', 'content': 'benchmark'}],
                                'owner': 'owner', 'session_id': session_id, 'max_rounds': 1,
                                'relevant_tools': [],
                            }, MAIN_PROFILE)) as stream:
                                chunks = [chunk async for chunk in stream]
                        assert chunks[-1] == 'data: [DONE]\n\n'
                    if local:
                        async with slot:
                            await body()
                    else:
                        await body()

                async def work():
                    await asyncio.gather(*(one(i) for i in range(n)))

                start = time.perf_counter()
                _, lag = await lag_during(work)
                assert entered == n and active == 0
                results.append({'sessions': n, 'mode': 'single_slot_fake_local' if local else 'fake_cloud',
                                'adjunct_b2_admission': adjunct_barriers,
                                'provider_entries': entered, 'peak_provider_bodies': peak,
                                'wall_ms': (time.perf_counter() - start) * 1000, 'loop_lag': lag,
                                'scope': 'real B3 body, not durable runtime acceptance'})
                if not local and not adjunct_barriers and n == 1:
                    cold = results.pop()
                    start = time.perf_counter()
                    entered = peak = 0
                    _, lag = await lag_during(work)
                    results.append({'sessions': n, 'mode': 'fake_cloud',
                                    'adjunct_b2_admission': False, 'provider_entries': entered,
                                    'peak_provider_bodies': peak,
                                    'wall_ms': (time.perf_counter() - start) * 1000,
                                    'loop_lag': lag, 'cold_first_body': cold,
                                    'scope': 'real B3 body, not durable runtime acceptance'})
    return results
