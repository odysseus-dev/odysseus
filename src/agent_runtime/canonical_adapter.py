"""Disabled cohort selection and compatibility adapters for existing APIs."""
from __future__ import annotations

from contextlib import ExitStack, aclosing
from dataclasses import replace
from inspect import signature
import json

from src.ajax_model import is_ajax_model
from src.teacher_escalation import with_teacher_takeover
from src.tool_security import delegated_credential_blocked_tools
from src.turn_contract import with_turn_contract

from .authority import MISSING_AUTHORITY, active_request_authority, with_request_authority

from .canonical_engine import stream_execution
from .canonical_errors import RunValidationError
from .canonical_profiles import MAIN_PROFILE, WRAPPED_COMPACT_PROFILE
from .completion import with_completion_gate
from .runtime_selection import is_compact_preview_contract
from .canonical_selection import (
    enroll_application_producer, enroll_teacher_producer,
)


async def stream_main_candidate(options):
    # An approved action is checked and run once by the canonical engine, for every model.
    if options.get('exact_approval') is None and is_ajax_model(options.get('model')) and is_compact_preview_contract(options.get('turn_contract')):
        # Ajax was trained and measured on its own engine; other models use the canonical one.
        from src.ajax_loop import NotAnAjaxTurn, stream_ajax_turn
        accepted = signature(stream_ajax_turn).parameters
        try:
            async with aclosing(stream_ajax_turn(
                    **{name: value for name, value in options.items() if name in accepted})) as stream:
                async for chunk in stream:
                    yield chunk
            return
        except NotAnAjaxTurn:
            pass
    opts = dict(options)
    descriptors = opts.pop('route_descriptors', None)
    if descriptors is not None:
        candidate_count = 1 + len(opts.get('fallbacks') or ())
        if (not isinstance(descriptors, (list, tuple))
                or (descriptors and len(descriptors) != candidate_count)):
            raise ValueError('Canonical route descriptors must match the candidate list')
        routes = []
        for route in descriptors:
            if not isinstance(route, dict) or set(route) - {
                    'endpoint_id', 'endpoint_label', 'endpoint_cost_tracked'}:
                raise ValueError('Unsupported canonical route descriptor')
            endpoint_id = route.get('endpoint_id')
            label = route.get('endpoint_label')
            cost_tracked = route.get('endpoint_cost_tracked')
            if (endpoint_id is not None and (not isinstance(endpoint_id, str) or not endpoint_id)
                    or label is not None and not isinstance(label, str)
                    or cost_tracked is not None and type(cost_tracked) is not bool):
                raise ValueError('Unsupported canonical route descriptor')
            routes.append(dict(route))
        if routes:
            opts['primary_route_descriptor'] = routes[0]
            opts['candidate_route_descriptors'] = routes
    if opts.get('turn_contract') and opts.get('forced_tools') == set(opts['turn_contract'].offered):
        opts.pop('forced_tools', None)
    profile = WRAPPED_COMPACT_PROFILE if is_compact_preview_contract(
        opts.get('turn_contract')) else MAIN_PROFILE
    async with aclosing(stream_execution(opts, profile)) as stream:
        async for chunk in stream:
            yield chunk


@with_request_authority
@with_turn_contract
@with_teacher_takeover
@with_completion_gate
async def _stream_application_turn(
    endpoint_url, model, messages, *,
    max_tokens, max_rounds, max_tool_calls, context_length,
    headers=None, owner=None, session_id=None, workspace=None, history_session=None,
    active_document=None, turn_contract=None, tool_policy=None, disabled_tools=None,
    exact_approval=None, request_authority=MISSING_AUTHORITY, client_runtime_context=None,
    delegated_credential=False, plan_mode=False, workload='foreground',
    _is_teacher_run=False, _parent_run_id=None, **options,
):
    """Adapt an enrolled application turn on the request-owned producer task."""
    request_options = {**options, **locals()}
    request_options.pop('options')
    disabled = set(disabled_tools or ())
    if delegated_credential:
        disabled.update(delegated_credential_blocked_tools())
        if tool_policy is not None:
            tool_policy = replace(
                tool_policy, disabled_tools=frozenset(tool_policy.disabled_tools | disabled),
            )
    request_options.update(disabled_tools=disabled, tool_policy=tool_policy)

    async with aclosing(stream_main_candidate(request_options)) as stream:
        async for chunk in stream:
            yield chunk


async def stream_application_turn(endpoint_url, model, messages, *,
                                  request_authority=MISSING_AUTHORITY, **options):
    """Enter the canonical engine in the original application producer task."""
    if request_authority is MISSING_AUTHORITY:
        request_authority = active_request_authority()
    binding = {name: options.get(name) for name in ('owner', 'session_id', 'workspace')}
    with ExitStack() as stack:
        try:
            if options.get('_is_teacher_run') is True:
                enrollment = enroll_teacher_producer(
                    request_authority, parent_run_id=options.get('_parent_run_id'), **binding,
                )
            else:
                if options.get('_parent_run_id') is not None:
                    raise RunValidationError('A parent invocation requires an admitted Teacher producer')
                enrollment = enroll_application_producer(request_authority, **binding)
            stack.enter_context(enrollment)
        except ValueError as exc:
            message = str(exc) if isinstance(exc, RunValidationError) else 'Invalid application enrollment'
            body = json.dumps({'error': message, 'status': 400,
                               'phase': 'admission', 'fallback_eligible': False})
            yield f'event: error\ndata: {body}\n\n'
            return
        async with aclosing(_stream_application_turn(
            endpoint_url, model, messages, request_authority=request_authority, **options,
        )) as stream:
            async for chunk in stream:
                yield chunk
