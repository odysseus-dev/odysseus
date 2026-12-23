"""Existing domain projections used by the canonical candidate.

These helpers propose presentation and follow-up guidance. Dispatch receipts
and the outer completion gate remain the authorities for effects and outcomes.
"""
from __future__ import annotations

from backend.agent.tool_results import render_tool_output, tool_output_fields

EXECUTION_PATHS = frozenset({'legacy', 'compatibility', 'native', 'durable_native'})
UNKNOWN_EXECUTION_PATH = 'unknown'


def resolve_canonical_execution_path(action, hook) -> str:
    """Derive authoritative execution_path from server-owned dispatch and settlement."""
    if hook is not None:
        settled_path = getattr(action, 'execution_path', None) if action is not None else None
        if settled_path in {'native', 'durable_native'}:
            return settled_path
        return UNKNOWN_EXECUTION_PATH
    if action is not None and getattr(action, 'outcome', None) is not None:
        return 'compatibility'
    return UNKNOWN_EXECUTION_PATH


def resolve_canonical_execution_attempted(action, hook=None) -> bool:
    """Derive authoritative execution_attempted from server-owned dispatch evidence.

    The server-owned receipt must record entry with the matching dispatch ID.
    Later refusal or failure cannot erase entry.
    """
    if action is None:
        return False
    execution_id = getattr(action, 'execution_id', None)
    if not isinstance(execution_id, str) or not execution_id:
        return False
    transitions = getattr(action, 'transitions', ()) or ()
    return any(
        isinstance(step, dict)
        and step.get('stage') == 'dispatched'
        and step.get('execution_id') == execution_id
        for step in transitions
    )


def operation_outcome_fields(action):
    """Project receipt fields after dispatch and durable settlement."""
    outcome = action.outcome or {}
    return {
        'execution_attempted': action.execution_attempted,
        'operation_succeeded': action.operation_succeeded,
        'subprocess_exit_code': outcome.get('subprocess_exit_code'),
        'durable_effect_verified': outcome.get('durable_effect_verified', False),
    }


def result_projection(block, result, call_id):
    is_document = block.tool_type in {'create_document', 'edit_document', 'update_document'}
    from backend.agent.compact_responses import COMMAND_TOOLS
    from src.tool_utils import clip_middle

    is_command = block.tool_type in COMMAND_TOOLS
    output = render_tool_output(
        block, result, is_doc_tool=is_document,
        _truncate=lambda value: clip_middle(str(value), 8000) if is_command else str(value)[:8000])
    fields = tool_output_fields(block, result, full_command=block.content,
                                tool_call_id=call_id, is_doc_tool=is_document,
                                _pending_ask_user_event=result.get('ask_user'))
    return output, fields


def domain_followup(user_text, records):
    from backend.agent.main_completion import collection_followup_reason

    reason = collection_followup_reason(user_text, records)
    if reason == 'email_locator':
        return ('The preceding result located the requested target. The requested action '
                'is still pending; use only its observed identifiers for the next proposal.')
    if reason in {'web_evidence', 'calendar_evidence'}:
        return 'Synthesize only from the recorded evidence and continue any pending requested actions.'
    return ''


def result_events(block, result):
    from src.tool_capabilities import tool_result_is_successful
    if not tool_result_is_successful(result):
        return []
    if block.tool_type == 'update_plan' and 'plan_update' in result:
        return [{'type': 'plan_update', 'data': result['plan_update']}]
    if block.tool_type == 'web_search' and result.get('web_sources'):
        return [{'type': 'web_sources', 'data': result['web_sources']}]
    if block.tool_type == 'suggest_document' and result.get('reviewed_revision'):
        from backend.agent.compact_editor import document_suggestions_event

        suggestion = document_suggestions_event(result)
        return [suggestion] if suggestion else []
    if result.get('ui_event'):
        return [{'type': 'ui_control', 'data': result}]
    if (block.tool_type in {'create_document', 'update_document', 'edit_document'}
            and result.get('doc_id') and result.get('action') in {'create', 'update', 'edit'}):
        payload = {key: result.get(key) for key in ('doc_id', 'content', 'version', 'title', 'language')}
        return [
            {'type': 'doc_stream_open', 'title': result.get('title', ''),
             'language': result.get('language', '')},
            {'type': 'doc_stream_delta', 'content': result.get('content', '')},
            {'type': 'doc_update', **payload},
        ]
    return []
