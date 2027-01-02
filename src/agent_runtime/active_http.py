"""Authenticated direct agent turns served by the native worker lifecycle."""
from __future__ import annotations

from contextlib import aclosing
from dataclasses import asdict
from hashlib import sha256
import json
import logging
from uuid import uuid4

logger = logging.getLogger(__name__)


def native_http_turn(lifecycle, manager, *, owner, session_id, identity, message,
                     endpoint_url, model, authority, disabled_tools=(),
                     tool_policy=None, auth_manager=None,
                     max_tokens=4096, max_rounds=20, context_length=0,
                     temperature=None):
    """Capture only sealed ingress values; all execution state lives on the worker."""
    async def turn(binding):
        from core.models import ChatMessage
        from src.model_profiles import tool_schema_profile
        from src.settings import held_native_authority_enabled
        from src.tool_policy import build_effective_tool_policy
        from src.tool_security import blocked_tools_for_owner
        from .canonical_adapter import stream_main_candidate
        from .canonical_selection import enroll_native_application_invocation
        from .completion import with_completion_gate
        from .durability.contracts import Conflict, PreparedRequestV1
        from .effect_log import EffectLog
        from .invocation import ExecutionInvocation, InvocationBudget
        from .invocation_holder import ExecutionInvocationHolder
        from .journal import ActionJournal
        from .project_authority import session_project_id, verify_project_membership
        from .tool_policy_authority import list_disabled_tools_in_db

        if auth_manager is not None:
            privs = auth_manager.get_privileges(owner) or {}
            if not privs.get('can_use_agent', True):
                raise Conflict('Agent privilege revoked before native admission')
        else:
            privs = {}
        store = binding.store
        effective_disabled = set(disabled_tools or ()) | set(blocked_tools_for_owner(owner))
        if privs and not privs.get('can_use_documents', True):
            effective_disabled.update({
                'manage_documents', 'create_document', 'edit_document',
                'update_document', 'suggest_document',
            })
        with store.inspect_snapshot() as connection:
            row = connection.execute(
                "SELECT owner,incarnation,endpoint_url,model FROM main.sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            if row is None or tuple(row) != (owner, identity[1], endpoint_url, model):
                raise Conflict('Session or selected provider changed before native admission')
            project_id = session_project_id(connection, session_id)
            if project_id != authority.project_id:
                raise Conflict('Session project binding changed before native admission')
            if project_id is not None:
                try:
                    verify_project_membership(connection, owner, project_id, session_id)
                except Exception as error:
                    raise Conflict('Project membership revoked before native admission') from error
            if held_native_authority_enabled():
                effective_disabled.update(list_disabled_tools_in_db(connection))
        session = manager.get_session(session_id)
        if (session.owner != owner or session.endpoint_url != endpoint_url
                or session.model != model):
            raise Conflict('Cached session changed before native admission')
        effective_policy = build_effective_tool_policy(
            disabled_tools=effective_disabled, last_user_message=message,
        )
        effective_authority = authority.restrict(effective_policy)
        user = ChatMessage('user', message, metadata={'interaction_mode': 'agent'})
        source = manager.add_d13_user_message(session, user, identity, effective_authority, store)
        binding_data = {'source': asdict(source), 'endpoint': endpoint_url, 'model': model}
        prepared = PreparedRequestV1(
            source.message_id,
            sha256(json.dumps(binding_data, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            'main', model=model, max_tokens=max_tokens, max_rounds=max_rounds,
        )
        admission = store.admit(effective_authority, source.message_incarnation, prepared)
        journal = ActionJournal(effects=EffectLog(uuid4().hex, directory=store.evidence.directory))
        invocation = ExecutionInvocation(
            journal, effective_authority, endpoint_url=endpoint_url, model=model,
            schema_profile=tool_schema_profile(model), workload='foreground',
            budget=InvocationBudget(
                max_tokens=max_tokens,
                max_rounds=max_rounds,
                context_length=context_length or None,
            ),
        )
        holder = ExecutionInvocationHolder(store, admission, invocation,
                                           document_source=source, _native_arbitration=binding)

        async def canonical(*, endpoint_url, model, messages, owner, session_id,
                            max_tokens, max_rounds, workspace, request_authority,
                            disabled_tools=None, tool_policy=None,
                            context_length=0, temperature=None,
                            history_session=None, project_id=None):
            options = dict(endpoint_url=endpoint_url, model=model, messages=messages,
                           owner=owner, session_id=session_id, max_tokens=max_tokens,
                           max_rounds=max_rounds, workspace=workspace,
                           request_authority=request_authority,
                           disabled_tools=disabled_tools, tool_policy=tool_policy,
                           context_length=context_length,
                           history_session=history_session)
            if project_id is not None:
                options['project_id'] = project_id
            if temperature is not None:
                options['temperature'] = temperature
            async with aclosing(stream_main_candidate(options)) as stream:
                async for chunk in stream:
                    yield chunk

        events = []
        answer = ''
        with enroll_native_application_invocation(holder, binding):
            gated = with_completion_gate(canonical, holder=holder)
            async with aclosing(gated(
                endpoint_url=endpoint_url, model=model,
                messages=[{
                    'role': 'user',
                    'content': message,
                    'metadata': {'_db_id': source.message_id},
                }],
                history_session=session,
                project_id=effective_authority.project_id,
                owner=owner,
                session_id=session_id, max_tokens=max_tokens, max_rounds=max_rounds,
                workspace=effective_authority.workspace or None,
                request_authority=effective_authority,
                disabled_tools=frozenset(effective_policy.all_disabled_names()),
                tool_policy=effective_policy,
                context_length=context_length,
                temperature=temperature,
            )) as stream:
                async for chunk in stream:
                    if chunk == 'data: [DONE]\n\n':
                        continue
                    events.append(chunk)
                    if chunk.startswith('data: {'):
                        try:
                            payload = json.loads(chunk[6:])
                        except ValueError:
                            continue
                        if payload.get('type') == 'final_response':
                            answer = str(payload.get('content') or '')
                        elif isinstance(payload.get('delta'), str) and not payload.get('thinking'):
                            answer += payload['delta']
        decision = holder.completion_decision
        if decision is None or not decision.can_complete or not answer.strip():
            logger.warning('Native completion refused: decision=%s hazards=%s answer=%s',
                           getattr(decision, 'can_complete', None), holder.hazards, bool(answer.strip()))
            raise Conflict('Native application completion was not accepted')
        await holder.complete_and_finalize(
            decision=decision, decision_ref='native_http_completion',
            session_manager=manager, message=ChatMessage('assistant', answer),
            result_key=uuid4().hex,
        )
        for chunk in events:
            yield chunk
        yield 'data: [DONE]\n\n'

    async def tracked_turn(binding):
        from src import agent_runs

        with agent_runs.track_hv2_turn(session_id):
            async with aclosing(turn(binding)) as stream:
                async for chunk in stream:
                    yield chunk

    return lifecycle.stream(tracked_turn)
