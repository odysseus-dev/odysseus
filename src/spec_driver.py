"""Compatibility refusal for the disabled standalone Spec driver."""

from __future__ import annotations

from src.agent_runtime.authority import MISSING_AUTHORITY, with_request_authority
from src.agent_runtime.canonical_engine import event


@with_request_authority
async def stream_spec_turn(*, endpoint_url, model, messages, headers, session_id, owner,
                           disabled_tools, tool_policy, workspace=None, active_document=None,
                           client_runtime_context=None, external_untrusted_context_seen=False,
                           max_tokens=768, max_rounds=8, temperature=0.0,
                           request_authority=MISSING_AUTHORITY, **ignored):
    # This experimental runtime lacks the normal turn and completion gates.
    # Refuse direct callers too, before contacting a router or executor.
    yield event({'delta': 'Spec driver mode is unavailable because its authority and completion checks are not supported. No action was performed.'})
    yield 'data: [DONE]\n\n'
    return
