"""Spec router menu: stay under the router's option limit, and keep
"answer directly" turns on a short list instead of the whole inventory."""
import contextvars

from src.agent_loop import FUNCTION_TOOL_SCHEMAS, _apply_spec_decision_to_contract
from src.tool_policy import ToolPolicy
from src.turn_contract import resolve_full_inventory_contract


def test_router_menu_is_shortlisted_to_the_option_limit(monkeypatch):
    from src import spec_router

    monkeypatch.setenv('ODYSSEUS_SPEC_ROUTER_MAX_OPTIONS', '6')
    schemas = [{'function': {'name': f'tool_{i}'}} for i in range(10)]
    kept = spec_router.fit_router_schemas(schemas, {'tool_1', 'tool_3'})
    assert [s['function']['name'] for s in kept] == ['tool_1', 'tool_3']
    assert spec_router._cap_router_names([f't{i}' for i in range(10)]) == ['t0', 't1', 't2', 't3']
    monkeypatch.setenv('ODYSSEUS_SPEC_ROUTER_MAX_OPTIONS', '93')
    assert spec_router.fit_router_schemas(schemas, {'tool_1'}) == schemas


def test_answer_directly_offers_the_router_top_candidates(monkeypatch):
    from src import spec_router

    monkeypatch.setenv('ODYSSEUS_SPEC_MODE', 'strict')
    monkeypatch.setattr(spec_router, 'latest_decision', lambda: {
        'choice': 'answer_directly',
        'top': [('manage_notes', 0.1), ('manage_calendar', 0.05)],
    }, raising=False)
    policy = ToolPolicy()
    schemas = [s for s in FUNCTION_TOOL_SCHEMAS
               if s['function']['name'] in {'manage_notes', 'manage_calendar', 'manage_tasks'}]
    contract = resolve_full_inventory_contract(schemas=schemas, policy=policy)
    assert len(contract.offered) == 3
    # Run in a copied context: applying a decision binds the active contract.
    narrowed = contextvars.copy_context().run(
        _apply_spec_decision_to_contract, contract, set(), True, set(), policy, [])
    assert set(narrowed.offered) == {'manage_notes', 'manage_calendar'}
