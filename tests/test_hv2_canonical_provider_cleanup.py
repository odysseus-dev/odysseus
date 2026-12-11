"""Provider cleanup observability for the canonical candidate (audit B3 finding 1).

A provider round must never exit successfully while its failed cleanup went
unobserved. Higher-precedence exceptions (body error, cancellation including
repeated cancellation, GeneratorExit) keep precedence and stay untouched; the
failure is then recorded synchronously on the round handle. Inert synthetic
readers only: no network, no provider, no tools.
"""
import asyncio
import logging

import pytest

from src import llm_core
from src.agent_runtime.canonical_provider import (
    OwnedProviderRound, ProviderCleanupError, owned_provider_round,
)
from tests.test_canonical_execution_candidate import (  # noqa: F401  (candidate is an autouse fixture)
    DONE, candidate, request, run,
)
from tests.approval_security_helpers import security_admin  # noqa: F401

CHUNK = 'data: {"delta":"inert"}\n\n'
REQUEST = dict(url='http://127.0.0.1:1/v1', model='inert', messages=[])


def blocking_reader(log, *, fail=True, release=None):
    """Yields one chunk then waits forever: only cancellation unwinds it."""
    async def reader(**kwargs):
        try:
            yield CHUNK
            await asyncio.Event().wait()
        finally:
            if release is not None:
                await release.wait()  # models slow transport cleanup
            log.append('cleanup')
            if fail:
                raise RuntimeError('inert cleanup failure')
    return reader


def eager_reader(log, *, fail=True, terminate=False):
    """Never awaits, so the pump can finish (and fail) before its consumer leaves."""
    async def reader(**kwargs):
        try:
            yield CHUNK
            yield CHUNK
            if terminate:
                yield DONE
        finally:
            log.append('cleanup')
            if fail:
                raise RuntimeError('inert cleanup failure')
    return reader


READERS = {'blocking': blocking_reader, 'eager': eager_reader}


def pending_tasks():
    """Unfinished provider pump tasks (ToolTask._run); unrelated loop tasks are ignored."""
    return [t for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done() and '_run' in repr(t.get_coro())]


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


# ------------------------------------------------------------ normal completion


async def test_normal_completion_is_acknowledged_and_silent(monkeypatch):
    log = []
    monkeypatch.setattr(llm_core, 'stream_llm', eager_reader(log, fail=False, terminate=True))
    handle = owned_provider_round(**REQUEST)
    async with handle as provider:
        chunks = []
        while (payload := await provider.next_progress()) is not None:
            chunks.append(payload['chunk'])
        await provider.result()
    assert chunks == [CHUNK, CHUNK, DONE]
    assert log == ['cleanup'] and handle.cleanup_error is None and not pending_tasks()


async def test_failure_delivered_through_result_is_not_reported_twice(monkeypatch):
    """The consumer saw the failure via result(): precedence is the consumer's."""
    log = []
    monkeypatch.setattr(llm_core, 'stream_llm', eager_reader(log, terminate=True))
    handle = owned_provider_round(**REQUEST)
    with pytest.raises(RuntimeError, match='inert cleanup failure') as raised:
        async with handle as provider:
            while await provider.next_progress() is not None:
                pass
            await provider.result()
    assert type(raised.value) is RuntimeError and handle.cleanup_error is None and log == ['cleanup']


async def test_provider_failure_then_cleanup_failure_are_both_in_the_chain(monkeypatch):
    async def reader(**kwargs):
        try:
            yield CHUNK
            raise ValueError('stream failed')
        finally:
            raise RuntimeError('cleanup failed after stream failure')
    monkeypatch.setattr(llm_core, 'stream_llm', reader)
    handle = owned_provider_round(**REQUEST)
    with pytest.raises(RuntimeError, match='cleanup failed') as raised:
        async with handle as provider:
            while await provider.next_progress() is not None:
                pass
            await provider.result()
    assert isinstance(raised.value.__context__, ValueError)
    assert 'stream failed' in str(raised.value.__context__)
    assert handle.cleanup_error is None  # delivered, not hidden


# ------------------------------------------------------------ early closure


@pytest.mark.parametrize('shape', READERS)
async def test_early_close_with_cleanup_failure_is_not_a_successful_exit(monkeypatch, shape):
    log = []
    monkeypatch.setattr(llm_core, 'stream_llm', READERS[shape](log))
    handle = owned_provider_round(**REQUEST)
    with pytest.raises(ProviderCleanupError) as raised:
        async with handle as provider:
            assert await provider.next_progress() is not None
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert 'inert cleanup failure' in str(raised.value.__cause__)
    assert handle.cleanup_error is raised.value.__cause__
    assert log == ['cleanup'] and not pending_tasks()


@pytest.mark.parametrize('shape', READERS)
async def test_early_close_with_clean_cleanup_exits_cleanly(monkeypatch, shape):
    log = []
    monkeypatch.setattr(llm_core, 'stream_llm', READERS[shape](log, fail=False))
    handle = owned_provider_round(**REQUEST)
    async with handle as provider:
        assert await provider.next_progress() is not None
    assert log == ['cleanup'] and handle.cleanup_error is None and not pending_tasks()


@pytest.mark.parametrize('shape', READERS)
async def test_body_exception_keeps_precedence_and_cleanup_failure_is_recorded(monkeypatch, shape, caplog):
    log = []
    monkeypatch.setattr(llm_core, 'stream_llm', READERS[shape](log))
    handle = owned_provider_round(**REQUEST)
    with caplog.at_level(logging.ERROR, logger='src.agent_runtime.canonical_provider'):
        with pytest.raises(ValueError, match='body failed') as raised:
            async with handle as provider:
                assert await provider.next_progress() is not None
                raise ValueError('body failed')
    assert type(raised.value) is ValueError and not getattr(raised.value, '__notes__', [])
    assert isinstance(handle.cleanup_error, RuntimeError)
    assert any('not delivered' in r.getMessage() for r in caplog.records)
    assert log == ['cleanup'] and not pending_tasks()


@pytest.mark.parametrize('shape', READERS)
async def test_parent_cancellation_keeps_precedence_and_records_cleanup_failure(monkeypatch, shape):
    log, handles, entered = [], [], asyncio.Event()
    monkeypatch.setattr(llm_core, 'stream_llm', READERS[shape](log))

    async def consumer():
        handle = owned_provider_round(**REQUEST)
        handles.append(handle)
        async with handle as provider:
            assert await provider.next_progress() is not None
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(consumer())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert isinstance(handles[0].cleanup_error, RuntimeError)
    assert log == ['cleanup'] and not pending_tasks()


@pytest.mark.parametrize('shape', READERS)
async def test_generator_exit_keeps_precedence_and_records_cleanup_failure(monkeypatch, shape):
    log, handles = [], []
    monkeypatch.setattr(llm_core, 'stream_llm', READERS[shape](log))

    async def consumer():
        handle = owned_provider_round(**REQUEST)
        handles.append(handle)
        async with handle as provider:
            assert await provider.next_progress() is not None
            yield 'first'
            await asyncio.Event().wait()

    generator = consumer()
    assert await generator.__anext__() == 'first'
    await generator.aclose()  # must close cleanly: GeneratorExit is not replaced
    assert isinstance(handles[0].cleanup_error, RuntimeError)
    assert log == ['cleanup'] and not pending_tasks()


async def test_repeated_cancellation_does_not_cut_cleanup_short_and_stays_cancelled(monkeypatch):
    log, handles, entered, release = [], [], asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(llm_core, 'stream_llm', blocking_reader(log, release=release))

    async def consumer():
        handle = owned_provider_round(**REQUEST)
        handles.append(handle)
        async with handle as provider:
            assert await provider.next_progress() is not None
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(consumer())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await settle()
    task.cancel()  # second cancellation while transport cleanup is still in progress
    await settle()
    assert log == [] and not task.done(), 'consumer must keep waiting for the unwind'
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log == ['cleanup']
    assert isinstance(handles[0].cleanup_error, RuntimeError)
    assert not pending_tasks()


async def test_cancel_during_result_wait_never_leaves_the_failure_silent(monkeypatch):
    """Awaiting the task forwards cancellation into it. Whatever the consumer
    then observes, exactly one channel reports the failed cleanup: the exception
    raised by result() (delivered), or, if only a cancellation reached the
    consumer, the handle's recorded cleanup_error."""
    log, handles, waiting, release = [], [], asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(llm_core, 'stream_llm', blocking_reader(log, release=release))

    async def consumer():
        handle = owned_provider_round(**REQUEST)
        handles.append(handle)
        async with handle as provider:
            assert await provider.next_progress() is not None
            waiting.set()
            await provider.result()

    task = asyncio.create_task(consumer())
    await asyncio.wait_for(waiting.wait(), 2)
    task.cancel()
    await settle()
    release.set()
    observed = None
    try:
        await task
    except asyncio.CancelledError:
        pass
    except RuntimeError as error:
        observed = error
    handle = handles[0]
    assert (observed is not None) != (handle.cleanup_error is not None)
    assert log == ['cleanup'] and not pending_tasks()


# ------------------------------------------------------------ engine level


def _terminal(events):
    return next(e['data'] for e in events if e.get('type') in {'agent_terminal', 'metrics'})


async def test_engine_reports_cleanup_failure_next_to_the_primary_error(monkeypatch, security_admin):
    from src.agent_runtime.canonical_engine import event
    log = []

    async def reader(**kwargs):
        try:
            yield event({'delta': 'partial'})
            yield 'data: []\n\n'  # malformed provider event: body fails, round closes early
            await asyncio.Event().wait()
        finally:
            log.append('cleanup')
            raise RuntimeError('inert cleanup failure')
    monkeypatch.setattr(llm_core, 'stream_llm', reader)
    chunks, events = await run(request(security_admin, 'main'))
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert any('Malformed provider event' in c for c in chunks if c.startswith('event: error'))
    assert terminal['provider_cleanup_failures'] == ['provider_round_failure_unobserved']
    assert DONE not in chunks and log == ['cleanup'] and not pending_tasks()


async def test_engine_without_cleanup_failure_keeps_the_existing_payload_shape(monkeypatch, security_admin):
    from src.agent_runtime.canonical_engine import event

    async def reader(**kwargs):
        yield event({'delta': 'answer'})
        yield DONE
    monkeypatch.setattr(llm_core, 'stream_llm', reader)
    chunks, events = await run(request(security_admin, 'main'))
    assert 'provider_cleanup_failures' not in _terminal(events)
    assert DONE in chunks


async def test_engine_cancellation_keeps_precedence_and_logs_cleanup_failure(monkeypatch, security_admin, caplog):
    """Cancelling the consumer while the provider round is open: cancellation
    propagates, no terminal event is fabricated, the failed cleanup is logged."""
    from src.agent_loop import stream_agent_loop
    log, started, chunks = [], asyncio.Event(), []

    async def reader(**kwargs):
        try:
            started.set()
            await asyncio.Event().wait()
            yield CHUNK
        finally:
            log.append('cleanup')
            raise RuntimeError('inert cleanup failure')
    monkeypatch.setattr(llm_core, 'stream_llm', reader)

    async def consume():
        from src.agent_runtime.canonical_selection import candidate_enrollment
        with candidate_enrollment():
            async for chunk in stream_agent_loop(**request(security_admin, 'main')):
                chunks.append(chunk)

    with caplog.at_level(logging.ERROR, logger='src.agent_runtime.canonical_provider'):
        task = asyncio.create_task(consume())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert log == ['cleanup'] and not pending_tasks()
    assert not any('agent_terminal' in c or DONE == c for c in chunks)
    assert any('not delivered' in r.getMessage() for r in caplog.records)
