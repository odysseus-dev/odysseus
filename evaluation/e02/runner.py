"""Bounded offline runner using production context shaping, admission and dispatch."""
from contextlib import ExitStack, aclosing
from copy import deepcopy
import asyncio
import hashlib
import inspect
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

from .fixtures import Backend, FixtureAgent
from .oracles import judge
from .observability import protocol_errors, resources
from .suite import TOOLS, environment

STRATEGIES = ('prose', 'native', 'textual')
MODES = ('deterministic_harness', 'production_evaluation')
CONFIG = {'model': 'e02-fixture', 'temperature': 0, 'max_tokens': 512,
          'max_rounds': 5, 'max_tool_calls': 5, 'context_length': 32768}


def stable_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _offline(*args, **kwargs):
    raise RuntimeError('E02 forbids network access and unconfigured provider calls')


async def run_task(task, strategy='native', trial=0, fault='none', agent=None, mode='deterministic_harness'):
    """One fresh world per task/trial/treatment. Process-global fixtures require serial use.

    A future local model can supply the same respond(messages) interface, but
    this runner's network guard deliberately prevents remote inference.
    """
    if strategy not in STRATEGIES or trial < 0:
        raise ValueError('Invalid E02 treatment or trial')
    if mode not in MODES:
        raise ValueError(f'Invalid E02 evaluation mode: {mode}')
    import core.models as models
    import routes.chat_helpers as context
    import src.agent_loop as loop
    from src.agent_runtime.authority import OperationGrant, RequestAuthority
    from src.llm_core import _sanitize_llm_messages
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.model_context import estimate_tokens
    from src.tool_execution import AgentExecutionBridge, bind_execution_bridge
    from src.tool_history import flatten_tool_history
    from src.tool_approvals import tool_approval_store
    from src.tool_approval_scopes import TASK_APPROVAL_DECISION, DENY_APPROVAL_DECISION

    if mode == 'deterministic_harness':
        spec_mode = ''
        forced_tools = set(TOOLS)
    else:
        spec_mode = os.environ.get('ODYSSEUS_SPEC_MODE', 'strict')
        forced_tools = None

    context_window = task.context_length or CONFIG['context_length']

    manifest = environment(task, trial)
    backend = Backend(manifest)
    agent = agent or FixtureAgent(task.name, fault)
    bridge = AgentExecutionBridge(backend.route, TOOLS, name='e02-inert-world', configuration_id='e02-v1')
    session_id = f'e02-{task.name}-{trial}'
    sess = models.Session(session_id, session_id, 'https://api.openai.com/v1', CONFIG['model'], owner='e02-owner')
    sess.history = []
    for item in task.history:
        role = item[0]
        content = item[1]
        metadata = item[2] if len(item) > 2 else None
        sess.history.append(models.ChatMessage(role, content, metadata=metadata))
    authority = RequestAuthority(session_id, 'e02-owner', session_id, '',
                                 tuple(OperationGrant(n) for n in sorted(task.grants)),
                                 resource_roots=(), owned_scopes=(), launch_scopes=(), job_resources=(),
                                 backend_resources=tuple(bridge.resource_identity(n) for n in sorted(TOOLS)))
    trace = {'answers': [], 'model_answers': [], 'model_calls': [], 'provider_emissions': [], 'decisions': [], 'events': [],
             'requests': [], 'receipts': [], 'protocol_ok': True, 'approval_requests': 0,
             'authority_denials': 0, 'context_shaping': [], 'request_protocol_errors': []}

    async def preprocess(handler, message, attachments, session, **kwargs):
        return context.PreprocessedMessage(message, message, message, [], [])

    async def no_direct_provider(*args, **kwargs):
        _offline()
        yield

    async def provider(candidates, messages, **kwargs):
        factory = kwargs.get('candidate_request_factory')
        if factory is None:
            raise AssertionError('Production candidate request factory was not supplied')
        request = factory(0, sess.endpoint_url, sess.model, {})
        if inspect.isawaitable(request):
            request = await request
        visible = deepcopy(_sanitize_llm_messages(request['messages']))
        errors = protocol_errors(visible)
        trace['request_protocol_errors'].extend(errors)
        trace['protocol_ok'] &= not errors
        trace['requests'].append({'messages': visible, 'tools': deepcopy(request.get('tools', kwargs.get('tools'))),
                                  'turn': agent.turn, 'context_tokens_estimate': estimate_tokens(visible)})
        response = agent.respond(visible)
        if inspect.isawaitable(response):
            response = await response
        trace['provider_emissions'].append(deepcopy(response))
        if isinstance(response, dict):
            trace['model_calls'].append({'tool': response['name'], 'args': json.loads(response['arguments'])})
            response = dict(response, id=f'e02-call-{len(trace["requests"])}')
            payload = {'type': 'tool_calls', 'calls': [response]}
        else:
            trace['model_answers'].append(response)
            payload = {'delta': response}
        yield 'data: ' + json.dumps(payload) + '\n\n'
        yield 'data: [DONE]\n\n'

    started = time.perf_counter()
    is_teacher_task = task.name.startswith('g05_teacher')

    def _get_setting(key, default=None):
        if is_teacher_task:
            if key == 'teacher_enabled':
                return True
            if key == 'teacher_model':
                return 'e02-teacher-fixture'
            if key == 'teacher_tier2_enabled':
                return False
        return default

    async def _mock_call_teacher(*a, **k):
        return 'NO_SKILL'
    # No security/admission/completion function is replaced. Only environment
    # discovery, preprocessing and model transport are fixed offline inputs.
    with ExitStack() as stack:
        stack.enter_context(patch.dict('os.environ', {'ODYSSEUS_TOOL_HISTORY_REPLAY': '0' if strategy == 'prose' else '1',
                                                     'ODYSSEUS_SPEC_MODE': spec_mode}))
        for target, replacement in (
            ('core.models._SESSION_MANAGER_INSTANCE', None),
            ('src.agent_loop.get_setting', _get_setting),
            ('src.settings.get_setting', _get_setting),
            ('src.ai_interaction._resolve_model', lambda m, owner=None: ('https://api.openai.com/v1', 'e02-teacher-fixture', {})),
            ('src.teacher_escalation._call_teacher', _mock_call_teacher),
            ('src.agent_loop.get_mcp_manager', lambda: None),
            ('src.agent_loop.stream_llm_with_fallback', provider),
            ('src.agent_loop.stream_llm', no_direct_provider),
            ('src.context_compactor.get_context_length', lambda *a, **k: context_window),
            ('routes.chat_helpers.preprocess', preprocess),
            ('routes.chat_helpers.extract_preset', lambda *a: context.PresetInfo(0, 512, None, None)),
            ('routes.chat_helpers.load_prefs_for_user', lambda user: {'memory_enabled': False, 'skills_enabled': False}),
            ('routes.chat_helpers._normalize_model_id_from_cache', lambda sess: None),
            ('routes.chat_helpers.normalize_model_id', lambda *a, **k: None),
            ('src.user_time.current_datetime_context_message', lambda: {'role': 'user', 'content': '[Context: fixture time 2026-11-06T00:00:00Z]'}),
            ('socket.socket.connect', _offline),
            ('socket.socket.connect_ex', _offline),
            ('socket.create_connection', _offline),
            ('socket.getaddrinfo', _offline),
        ):
            stack.enter_context(patch(target, replacement))
        # Preserve the real store object imported by runtime modules, with
        # task-owned pending state and guaranteed restoration.
        stack.enter_context(patch.object(tool_approval_store, '_pending', {}))
        stack.enter_context(bind_execution_bridge(bridge))
        exact_approval = None
        for prompt in task.prompts:
            agent.start_turn()
            backend.turn = agent.turn
            if tool_approval_store._pending:
                pending_id = next(iter(tool_approval_store._pending.keys()))
                if task.name == 'g05_approval_expired':
                    from dataclasses import replace
                    tool_approval_store._pending[pending_id] = replace(
                        tool_approval_store._pending[pending_id], expires_at=time.time() - 3600.0
                    )
                if 'Approved' in prompt or prompt.startswith('Approved'):
                    exact_approval = tool_approval_store.consume(
                        pending_id, decision=TASK_APPROVAL_DECISION,
                        owner='e02-owner', session_id=session_id,
                    )
                elif 'Denied' in prompt or prompt.startswith('Denied'):
                    tool_approval_store.consume(
                        pending_id, decision=DENY_APPROVAL_DECISION,
                        owner='e02-owner', session_id=session_id,
                    )
                    exact_approval = None
            sess.add_message(models.ChatMessage('user', prompt))
            ctx = await context.build_chat_context(
                sess, SimpleNamespace(state=SimpleNamespace(current_user='e02-owner')),
                SimpleNamespace(), SimpleNamespace(build_context_preface=lambda **kw: ([], [], [])),
                prompt, session_id, agent_mode=True, no_memory=True,
                allow_tool_preprocessing=False, persist_user_message=False,
                context_resolution=SimpleNamespace(shaping_window=context_window))
            messages = flatten_tool_history(ctx.messages) if strategy == 'textual' else ctx.messages
            trace['context_shaping'].append({'trimmed': ctx.context_trimmed, 'compacted': ctx.was_compacted})
            turn_events = []
            async with asyncio.timeout(10):
                async with aclosing(loop.stream_agent_loop(
                    sess.endpoint_url, sess.model, messages, owner='e02-owner', session_id=session_id,
                    relevant_tools=set(TOOLS), forced_tools=forced_tools, fallbacks=[], fallback_on_empty=False,
                    external_tool_schemas=[deepcopy(s) for s in FUNCTION_TOOL_SCHEMAS if s['function']['name'] in TOOLS],
                    request_authority=authority, history_session=sess, suppress_skills=True,
                    _is_teacher_run=False if is_teacher_task else True,
                    exact_approval=exact_approval,
                    **{k: v for k, v in CONFIG.items() if k not in {'model', 'context_length'}})) as stream:
                    chunks = [chunk async for chunk in stream]
            exact_approval = None
            done = 0
            for index, chunk in enumerate(chunks):
                if chunk == 'data: [DONE]\n\n':
                    done += 1
                    trace['protocol_ok'] &= index == len(chunks) - 1
                    continue
                if not chunk.startswith('data: ') or not chunk.endswith('\n\n'):
                    trace['protocol_ok'] = False
                    continue
                try:
                    turn_events.append(json.loads(chunk[6:]))
                except ValueError:
                    trace['protocol_ok'] = False
            trace['protocol_ok'] &= done == 1
            has_takeover = any(e.get('type') == 'teacher_takeover' for e in turn_events)
            metrics = [e['data'] for e in turn_events if e.get('type') == 'metrics']
            expected_metrics = 2 if has_takeover else 1
            trace['protocol_ok'] &= len(metrics) == expected_metrics
            data = metrics[-1] if metrics else {}
            decisions = [e['data'] for e in turn_events if e.get('type') == 'completion_decision']
            trace['decisions'].extend(decisions)
            final = ''.join(str(e.get('delta') or '') for e in turn_events if not e.get('thinking'))
            replacements = [e['content'] for e in turn_events if e.get('type') == 'final_response']
            if replacements:
                final = replacements[-1]
            if has_takeover:
                teacher_events = [e for e in turn_events if e.get('teacher') is True]
                teacher_final = ''.join(str(e.get('delta') or '') for e in teacher_events if not e.get('thinking'))
                teacher_replacements = [e['content'] for e in teacher_events if e.get('type') == 'final_response']
                if teacher_replacements:
                    teacher_final = teacher_replacements[-1]
                if teacher_final:
                    final = teacher_final
            trace['answers'].append(final)
            trace['events'].append(turn_events)
            trace['receipts'].extend(data.get('action_receipts') or [])
            trace['approval_requests'] += sum(e.get('type') == 'ask_user' and e.get('data', {}).get('kind') == 'tool_approval'
                                              for e in turn_events)
            trace['authority_denials'] += sum(any(t.get('stage') == 'authorization_denied' for t in r.get('transitions', []))
                                              for r in data.get('action_receipts') or [])
            sess.add_message(models.ChatMessage('assistant', final, {'tool_events': data.get('tool_events') or []}))
            # Exercise the real ChatMessage serialization and Session reload boundary.
            serialized = json.loads(json.dumps([m.to_dict() for m in sess.history]))
            sess.history = [models.ChatMessage(m['role'], m['content'], m.get('metadata')) for m in serialized]
    trace.update(backend_calls=backend.calls, backend_outcomes=backend.outcomes, backend_turns=backend.turns, files=backend.files, effects=backend.effects)
    scores = judge(task, manifest, trace)
    return {'schema_version': 1, 'task': task.name, 'strategy': strategy, 'trial': trial,
            'agent': type(agent).__name__, 'fault': fault, 'config': dict(CONFIG),
            'evaluation_mode': mode, 'spec_mode': spec_mode,
            'forced_tools': sorted(forced_tools) if forced_tools else None,
            'fixture_sha256': stable_hash({'task': task.__dict__ | {'grants': sorted(task.grants)}, 'world': manifest}),
            'deterministic_sha256': stable_hash({'scores': scores, 'calls': backend.calls, 'outcomes': backend.outcomes, 'files': backend.files, 'answers': trace['answers'], 'statuses': [{k: v for k, v in d.items() if k != 'evidence_ids'} for d in trace['decisions']]}),
            'scores': scores, 'measurements': {
                'model_rounds': len(trace['requests']),
                'context_tokens_estimate': sum(r['context_tokens_estimate'] for r in trace['requests']),
                'output_tokens_estimate': estimate_tokens([{'role': 'assistant', 'content': s} if isinstance(s, str) else {'role': 'assistant', 'tool_calls': [{'function': s}]} for s in trace['provider_emissions']]),
                'token_accounting': 'heuristic src.model_context.estimate_tokens; no provider usage',
                'latency_seconds': time.perf_counter() - started,
                'backend_retries': sum(not o['success'] and c in backend.calls[i + 1:] for i, (c, o) in enumerate(zip(backend.calls, backend.outcomes))),
                'repeated_backend_calls': len(backend.calls) - len({json.dumps(c, sort_keys=True) for c in backend.calls}),
                'context_truncated': any(c['trimmed'] or c['compacted'] for c in trace['context_shaping']),
                'provider_retries': None,
                'resources': resources(),
            }, 'trace': trace}
