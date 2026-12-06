"""Full access: a narrowed menu is advice, not permission.

A trusted owner with Settings > full access may call any tool in the
policy-filtered inventory even when this turn showed a narrower (or empty)
menu. Without full access, or for a tool disabled by policy, the call is
still rejected.
"""
import json

import pytest

from src.agent_loop import FUNCTION_TOOL_SCHEMAS
from src.clean_agent_preview import stream_preview
from src.tool_policy import ToolPolicy
from src.turn_contract import resolve_full_inventory_contract

FULL_ACCESS_TESTS = True


async def _run(monkeypatch, *, full_access, policy=None, tool='manage_notes',
               router_narrow=False, message='hi'):
    import src.clean_agent_preview as module

    responses = iter([
        {'choices': [{'delta': {'tool_calls': [{
            'index': 0, 'id': 'call-1', 'type': 'function',
            'function': {'name': tool, 'arguments': json.dumps({'action': 'list'})},
        }]}}]},
        {'choices': [{'delta': {'content': 'Done.'}}]},
        {'choices': [{'delta': {'content': 'Done.'}}]},
        {'choices': [{'delta': {'content': 'Done.'}}]},
    ])
    requests, executed = [], []

    class Response:
        def __init__(self, payload): self.payload = payload
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def raise_for_status(self): pass
        async def aiter_lines(self):
            yield 'data: ' + json.dumps(self.payload)
            yield 'data: [DONE]'

    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def stream(self, *args, **kwargs):
            requests.append(kwargs['json'])
            return Response(next(responses))

    async def execute(block, **kwargs):
        executed.append(block.tool_type)
        return block.tool_type, {'output': 'No notes found.', 'exit_code': 0}

    monkeypatch.setattr(module.httpx, 'AsyncClient', Client)
    monkeypatch.setattr(module, 'execute_tool_block', execute)
    monkeypatch.setattr(module, 'preview_admin_full_access_enabled', lambda owner: full_access)
    policy = policy or ToolPolicy()
    schemas = [s for s in FUNCTION_TOOL_SCHEMAS
               if s['function']['name'] in {'manage_notes', 'manage_calendar'}]
    contract = resolve_full_inventory_contract(
        schemas=schemas, policy=policy, unrestricted=True)
    if router_narrow:
        # The Spec router showed only manage_calendar this turn.
        from dataclasses import replace
        from src.turn_contract import _PRE_ROUTER_CONTRACT
        monkeypatch.setattr(module, 'standalone_social_turn', lambda text: False)
        _PRE_ROUTER_CONTRACT.set(contract if full_access else None)
        shown = [s for s in contract.schemas()
                 if s['function']['name'] == 'manage_calendar']
        contract = replace(
            contract, offered=frozenset({'manage_calendar'}),
            schema_json=tuple(json.dumps(s, ensure_ascii=False, sort_keys=True) for s in shown),
            routing_experiment='spec-router')
    raw = [chunk async for chunk in stream_preview(
        endpoint_url='http://test', model='test',
        # A standalone social turn is sent with an empty menu.
        messages=[{'role': 'user', 'content': message}],
        headers={}, turn_contract=contract, session_id='test', owner='test',
        disabled_tools=set(policy.all_disabled_names()), tool_policy=policy, max_rounds=4,
    )]
    return requests, executed, raw


async def test_full_access_admits_call_outside_the_shown_menu(monkeypatch):
    requests, executed, _raw = await _run(monkeypatch, full_access=True)
    assert not requests[0].get('tools')          # the menu really was empty
    assert executed == ['manage_notes']          # ...and the call still ran


async def test_without_full_access_off_menu_call_stays_rejected(monkeypatch):
    _requests, executed, _raw = await _run(monkeypatch, full_access=False)
    assert executed == []


async def test_full_access_never_overrides_a_tool_disabled_in_settings(monkeypatch):
    policy = ToolPolicy(disabled_tools=frozenset({'manage_notes'}))
    _requests, executed, _raw = await _run(monkeypatch, full_access=True, policy=policy)
    assert executed == []


async def test_router_narrows_what_is_shown_but_full_access_still_admits(monkeypatch):
    requests, executed, _raw = await _run(
        monkeypatch, full_access=True, router_narrow=True, message='list my notes')
    shown = [t['function']['name'] for t in requests[0].get('tools') or []]
    assert shown == ['manage_calendar']          # the router's menu is what the model sees
    assert executed == ['manage_notes']          # an off-menu call still runs


async def test_router_narrowing_stays_a_block_without_full_access(monkeypatch):
    _requests, executed, _raw = await _run(
        monkeypatch, full_access=False, router_narrow=True, message='list my notes')
    assert executed == []
