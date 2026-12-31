"""Cost completeness across billable rounds (audit B3 finding 2).

``cost_usd``/``endpoint_cost_tracked`` describe a whole run. They are a known
total only if every entered provider round reported a valid cost. Otherwise the
existing unknown representation is used (``cost_usd`` None, tracked False) and a
separately labeled subtotal of the rounds that did report is exposed. Known zero
is a cost; absent, invalid or unaccepted usage is unknown, never zero.
"""
import json

import pytest

from src.agent_runtime.canonical_engine import event
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import (  # noqa: F401  (candidate is an autouse fixture)
    DONE, call, candidate, frames, request, run, script,
)


def usage(cost='absent', **extra):
    data = {'input_tokens': 2, 'output_tokens': 1, **extra}
    if cost != 'absent':
        data['cost_usd'] = cost
    return event({'type': 'usage', 'data': data})


async def two_rounds(monkeypatch, security_admin, first, second):
    """Round 1 reads a file; round 2 answers. ``first``/``second``: usage frames."""
    source = security_admin / 'input.txt'
    source.write_text('inert evidence')
    script(monkeypatch, [
        [*first, *frames(call(arguments={'path': str(source)}))],
        [*second, *frames(answer='Evidence read.')],
    ])
    chunks, events = await run(request(security_admin, 'main'))
    assert DONE in chunks
    return next(e['data'] for e in events if e.get('type') == 'metrics')


def assert_unknown(metrics, *, subtotal, unknown_rounds):
    assert metrics['cost_usd'] is None
    assert metrics['endpoint_cost_tracked'] is False
    assert metrics['cost_usd_known_subtotal'] == subtotal
    assert metrics['cost_unknown_rounds'] == unknown_rounds


async def test_all_costs_known_is_a_tracked_total(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage(0.001)], [usage(0.002)])
    assert m['rounds'] == 2 and m['input_tokens'] == 4
    assert m['cost_usd'] == pytest.approx(0.003) and m['endpoint_cost_tracked'] is True
    assert 'cost_usd_known_subtotal' not in m and 'cost_unknown_rounds' not in m


async def test_first_known_second_unknown_is_not_a_complete_total(monkeypatch, security_admin):
    """The audit reproduction: the first round's subtotal was reported as the run cost."""
    m = await two_rounds(monkeypatch, security_admin, [usage(0.001)], [usage()])
    assert m['rounds'] == 2 and m['input_tokens'] == 4  # usage of both rounds still counted
    assert_unknown(m, subtotal=0.001, unknown_rounds=1)


async def test_first_unknown_second_known_is_not_a_complete_total(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage()], [usage(0.002)])
    assert_unknown(m, subtotal=0.002, unknown_rounds=1)


async def test_all_unknown_has_no_subtotal(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage()], [usage()])
    assert_unknown(m, subtotal=None, unknown_rounds=2)
    assert m['usage_source'] == 'real' and m['input_tokens'] == 4


async def test_known_zero_is_a_cost_not_unknown(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage(0)], [usage(0.0)])
    assert m['cost_usd'] == 0.0 and m['endpoint_cost_tracked'] is True
    assert 'cost_usd_known_subtotal' not in m


async def test_known_zero_with_unknown_is_distinct_from_no_subtotal(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage(0)], [usage()])
    assert_unknown(m, subtotal=0.0, unknown_rounds=1)  # 0.0 known, not None


async def test_round_without_any_usage_event_is_unknown(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage(0.004)], [])
    assert_unknown(m, subtotal=0.004, unknown_rounds=1)
    assert m['input_tokens'] == 2 and m['usage_source'] == 'real'


@pytest.mark.parametrize('bad', [-0.5, True, False, 'abc', 'nan', [], {}])
async def test_invalid_cost_is_unknown_and_excluded_from_the_subtotal(monkeypatch, security_admin, bad):
    m = await two_rounds(monkeypatch, security_admin, [usage(0.001)], [usage(bad)])
    assert_unknown(m, subtotal=0.001, unknown_rounds=1)


async def test_numeric_string_cost_keeps_existing_acceptance(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage('0.001')], [usage(0.002)])
    assert m['cost_usd'] == pytest.approx(0.003) and m['endpoint_cost_tracked'] is True


async def test_two_observations_in_a_round_all_need_a_cost(monkeypatch, security_admin):
    m = await two_rounds(monkeypatch, security_admin, [usage(0.001), usage()], [usage(0.002)])
    assert m['input_tokens'] == 6  # every accepted observation is still counted
    assert_unknown(m, subtotal=0.003, unknown_rounds=1)


async def test_malformed_usage_observation_is_not_a_known_cost(monkeypatch, security_admin):
    malformed = event({'type': 'usage', 'data': {'input_tokens': 'x', 'output_tokens': 1, 'cost_usd': 0.5}})
    m = await two_rounds(monkeypatch, security_admin, [usage(0.001)], [malformed])
    assert_unknown(m, subtotal=0.001, unknown_rounds=1)
    assert m['input_tokens'] == 2  # the rejected observation's counts are not invented


async def test_failed_round_with_partial_observation_keeps_known_cost(monkeypatch, security_admin):
    """Existing behavior preserved: a failed round that reported a cost counts."""
    script(monkeypatch, [[usage(0.002), 'data: []\n\n']])
    chunks, events = await run(request(security_admin, 'main'))
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert (terminal['input_tokens'], terminal['output_tokens'], terminal['cost_usd']) == (2, 1, 0.002)
    assert terminal['endpoint_cost_tracked'] is True and DONE not in chunks


async def test_failed_second_round_without_usage_is_incomplete_but_keeps_first_round(monkeypatch, security_admin):
    source = security_admin / 'input.txt'
    source.write_text('inert evidence')
    script(monkeypatch, [
        [usage(0.001), *frames(call(arguments={'path': str(source)}))],
        [event({'delta': 'partial'}), 'data: []\n\n'],  # fails before reporting usage
    ])
    chunks, events = await run(request(security_admin, 'main'))
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert terminal['rounds'] == 2 and terminal['input_tokens'] == 2 and terminal['output_tokens'] == 1
    assert_unknown(terminal, subtotal=0.001, unknown_rounds=1)
    assert DONE not in chunks


async def test_failed_second_round_with_partial_cost_completes_the_total(monkeypatch, security_admin):
    source = security_admin / 'input.txt'
    source.write_text('inert evidence')
    script(monkeypatch, [
        [usage(0.001), *frames(call(arguments={'path': str(source)}))],
        [usage(0.002), 'data: []\n\n'],
    ])
    chunks, events = await run(request(security_admin, 'main'))
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert terminal['cost_usd'] == pytest.approx(0.003) and terminal['endpoint_cost_tracked'] is True
    assert terminal['input_tokens'] == 4


async def test_no_provider_round_is_unknown_not_zero(monkeypatch, security_admin):
    """A rejected cohort never reaches a provider: nothing was billed or known."""
    script(monkeypatch, [])
    options = request(security_admin, 'main', active_document={'id': 'doc'})
    chunks, events = await run(options)
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert terminal['cost_usd'] is None and terminal['endpoint_cost_tracked'] is False
    assert 'cost_usd_known_subtotal' not in terminal and terminal['rounds'] == 0


def test_payload_is_json_serializable_with_all_labels():
    from src.agent_runtime.canonical_engine import ExecutionState, terminal_cost_and_cleanup_details
    from src.agent_runtime.canonical_provider import CandidateRound

    state = ExecutionState()
    state.observe_round(CandidateRound(usage=[{'data': {'input_tokens': 1, 'output_tokens': 1, 'cost_usd': 0.01}}]),
                       model='fixture', route={}, messages=[])
    state.usage.begin_round()
    state.observe_round(CandidateRound(), model='fixture', route={}, messages=[])
    details = terminal_cost_and_cleanup_details(state)
    assert details == {'cost_usd_known_subtotal': 0.01, 'cost_unknown_rounds': 1}
    json.dumps(details)
