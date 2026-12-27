"""Harness-owned candidate tool-schema composition.

Generic policy filtering stays in src.agent_runtime.route_tools. The engine
supplies the live final filter so primary, fallback and recovery candidates
remain subject to the active request authority at the time of construction.
No capability registry or dispatch authority is defined here.
"""
from __future__ import annotations

import logging
import os


async def narrow_spec_contract(contract, messages, *, disabled, policy):
    """Apply a Spec routing decision inside an already admitted tool offer."""
    import json
    from dataclasses import replace

    from src.agent_runtime.route_request import is_direct_conversation_message, message_content_text
    from src.spec_router import clear_decision, latest_decision, spec_route_tools_async

    mode = os.getenv("ODYSSEUS_SPEC_MODE", "strict").strip().lower()
    clear_decision()
    if (mode not in {"strict", "additive"} or contract.unavailable
            or contract.routing_experiment in {"spec-router", "spec-policy-denied"}
            or (policy is not None and policy.block_all_tool_calls)):
        return contract
    user_text = next((message_content_text(message) for message in reversed(messages)
                      if message.get("role") == "user" and is_direct_conversation_message(message)), "")
    # Rank the server's existing offer. Router decisions cannot grant access.
    try:
        picks, decided = await spec_route_tools_async(
            user_text, contract.schemas(), disabled_tools=disabled, messages=messages,
            return_decision=True,
        )
        decision = latest_decision() or {}
    except Exception:
        import logging

        logging.getLogger(__name__).warning("Spec router failed while preparing the admitted offer", exc_info=True)
        return contract
    if mode != "strict" or not decided:
        return contract
    if decision.get("choice") == "ask_user" and decision.get("top"):
        picks = set(picks) | {decision["top"][0][0]}
    picks = set(picks)
    if decision.get("choice") == "answer_directly" and not picks:
        return contract
    blocked = {name for name in picks if name in disabled or (policy is not None and policy.blocks(name))}
    top = decision.get("top") or ()
    primary = top[0][0] if top and str(decision.get("choice")).startswith("t") else None
    if primary in blocked or (picks and picks == blocked):
        unavailable = {primary} if primary in blocked else blocked
        return replace(contract, offered=frozenset(), required=frozenset(), schema_json=(),
                       required_read_operation=None, unavailable=frozenset(unavailable),
                       routing_experiment="spec-policy-denied")
    offered = contract.offered & (picks | {"ask_user", "update_plan"})
    if not offered or not contract.required <= offered:
        return contract
    return replace(
        contract, offered=offered,
        schema_json=tuple(raw for raw in contract.schema_json
                          if json.loads(raw)["function"]["name"] in offered),
        routing_experiment="spec-router",
    )


async def spec_router_thinking_decision_async(endpoint_url, model, owner, headers, direct_user_text):
    """Async env-gated router decision for spec tool-surface turns. Fail open (None)."""
    try:
        from src.spec_router import route_thinking_async, think_router_enabled

        if not think_router_enabled():
            return None
        from src.agent_runtime.model_tool_surface import _configured_model_tool_surface_raw
        if _configured_model_tool_surface_raw(
            endpoint_url, model, owner, headers=headers
        ) != 'spec':
            return None
        return await route_thinking_async(direct_user_text)
    except Exception:
        logging.getLogger(__name__).warning(
            'spec think router decision failed; using rules only', exc_info=True)
        return None


def spec_router_think_reason(round_number, decision, existing_deliberate):
    """Add 'router_think' on round 1 when the router asked for thinking and no
    other rule already selected a deliberate reason."""
    if (round_number == 1 and not existing_deliberate
            and isinstance(decision, dict) and decision.get('think')):
        return 'router_think'
    return ''


def spec_direct_mode():
    """Which direct-answer behaviour to use when the gate is on.

    'tool_choice_none' (default) keeps the tools list but forbids a tool call
    for the round; 'empty_menu' sends no tools at all. Any other value falls
    back to the default.
    """
    mode = str(
        os.getenv('ODYSSEUS_SPEC_DIRECT_MODE', 'tool_choice_none') or ''
    ).strip().lower()
    return 'empty_menu' if mode == 'empty_menu' else 'tool_choice_none'


def spec_direct_no_tools_p(user_message, endpoint_url, model, owner, headers):
    """Env-gated confidence for a spec 'answer_directly' turn.

    Returns the answer_directly probability when the spec router just decided
    to answer directly with enough confidence, else None. Default OFF, so the
    caller behaves exactly as before unless ODYSSEUS_SPEC_DIRECT_NOTOOLS is set.
    """
    if str(os.getenv('ODYSSEUS_SPEC_DIRECT_NOTOOLS', '')).strip().lower() not in (
        '1', 'true', 'yes', 'on'):
        return None
    try:
        from src.agent_runtime.model_tool_surface import _configured_model_tool_surface_raw
        if _configured_model_tool_surface_raw(
            endpoint_url, model, owner, headers=headers
        ) != 'spec':
            return None
        from src.spec_router import latest_decision

        decision = latest_decision()
        if not isinstance(decision, dict):
            return None
        # Guard against a stale decision from a previous turn.
        msg = str(user_message or '')
        decided_msg = str(decision.get('message') or '')
        if not msg or decided_msg != msg[:160]:
            return None
        if decision.get('choice') != 'answer_directly':
            return None
        try:
            p = float(decision.get('answer_directly') or 0.0)
        except (TypeError, ValueError):
            return None
        try:
            min_p = float(os.getenv('ODYSSEUS_SPEC_DIRECT_MIN_P', '0.9') or 0.9)
        except (TypeError, ValueError):
            min_p = 0.9
        return p if 0 <= min_p <= p <= 1 else None
    except Exception:
        logging.getLogger(__name__).warning(
            'spec direct-answer decision failed; using rules only', exc_info=True)
        return None
