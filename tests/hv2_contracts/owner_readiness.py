"""Explicit R-A1/R-B1/R-B2 probes for the held CP023 canonical cohort."""
from contextlib import aclosing

import pytest

from src.agent_runtime.canonical_engine import stream_execution, ExecutionState
from src.agent_runtime.canonical_profiles import MAIN_PROFILE
from src.agent_runtime.canonical_provider import owned_provider_round
from src.agent_runtime.canonical_selection import candidate_enrollment
from src.agent_runtime.invocation import bind_invocation
from tests.test_hv2_integration_canonical_runtime import (
    candidate_mode, consume, native_document_turn, test_env,  # noqa: F401
)
from tests.test_hv2_integration_readiness import body
from tests.test_hv2_lane_a_session_save import context  # noqa: F401


async def test_r_a1_readiness_reservation_precedes_claim(test_env, monkeypatch):
    from src.agent_runtime import document_creation

    _, _, store, _, _ = test_env
    holder, prompt, _ = native_document_turn(test_env, monkeypatch)
    trace = []

    def observe(target, name, label):
        original = getattr(target, name)

        def call(*args, **kwargs):
            result = original(*args, **kwargs)
            trace.append(label)
            return result

        monkeypatch.setattr(target, name, call)

    observe(store, 'prepare_operation', 'reservation_acknowledged')
    observe(holder.invocation.journal.effects, 'claim', 'claim')
    observe(store, 'grant_dispatch', 'grant_acknowledged')
    observe(document_creation, 'commit_document_creation', 'commit_witness')
    observe(store, 'link_evidence', 'settlement_acknowledged')

    await consume(holder, messages=prompt)
    assert trace == ['reservation_acknowledged', 'claim', 'grant_acknowledged',
                     'commit_witness', 'settlement_acknowledged']
    assert holder.completion_decision.can_complete
    assert len(holder.round_receipts) == 2
    assert all(receipt.cleanup_disposition == 'CLEAN' for receipt in holder.round_receipts)


async def test_r_b1_options_attachment_is_not_a_trusted_binding(context, monkeypatch):
    store, _, _, attachment, invocation, permit = body(context)
    from src import llm_core
    started = []
    async def provider(**kwargs):
        started.append('provider')
        yield 'data: [DONE]\n\n'
    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    with bind_invocation(invocation), candidate_enrollment(), store.enter(permit):
        async with aclosing(stream_execution({
            'endpoint_url': 'http://invalid.test', 'model': 'synthetic',
            'messages': [{'role': 'user', 'content': 'readiness'}],
            'durable_attachment': attachment,
        }, MAIN_PROFILE)) as stream:
            chunks = [chunk async for chunk in stream]
    assert started == [] and any('B2 durable attachment' in c for c in chunks)


async def test_r_b2_readiness_delivered_failure_cannot_be_inferred_clean(context, monkeypatch):
    from src import llm_core
    store, _, _, _, invocation, permit = body(context)
    async def provider(**kwargs):
        try:
            yield 'data: [DONE]\n\n'
        finally:
            raise RuntimeError('synthetic delivered cleanup failure')
    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    handle = owned_provider_round(url='http://invalid.test', model='synthetic', messages=[])
    with bind_invocation(invocation), store.enter(permit):
        with pytest.raises(RuntimeError, match='delivered cleanup failure'):
            async with handle as reader:
                while await reader.next_progress() is not None:
                    pass
                await reader.result()
    assert handle.cleanup_error is None
    state = ExecutionState()
    state.observe_provider_cleanup(handle)
    assert state.cleanup_failures == ['provider_transport_cleanup_failed']
