"""Shared ordinary-request exact approval proposal, used by both dispatchers."""
import json

from src.agent_runtime.resources import NativeBackendResource, ResourceIdentityError
from src.tool_capabilities import capabilities_for_action
from src.whatsapp.names import SEND_TOOLS as WHATSAPP_SEND_TOOLS


def propose_exact_operation(*, operation, authority, security, workspace, context=None,
                            document_id=None, editor_revision=None, mailbox_message=None):
    from src.tool_approvals import tool_approval_store
    from src.agent_runtime.owned_resources import needs_owned_binding
    from src.agent_runtime.process_resources import needs_process_binding
    from src.agent_runtime.resource_binding import requires_filesystem_binding
    # Validate complete material arguments before presenting an approval. Existing
    # backend/resource validators below remain authoritative for target identity.
    args = json.loads(operation.input) if operation.input.lstrip().startswith('{') else None
    if isinstance(args, dict):
        import jsonschema
        from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
        from src.turn_contract import canonical_tool
        schemas = list(FUNCTION_TOOL_SCHEMAS)
        if operation.transport_tool.startswith('mcp__'):
            from src.tool_execution import get_mcp_manager
            manager = get_mcp_manager()
            if manager is not None and hasattr(manager, 'get_all_openai_schemas'):
                schemas.extend(manager.get_all_openai_schemas())
        schema = next((s for s in schemas if canonical_tool(s['function']['name']) == operation.tool), None)
        if schema is not None:
            try:
                jsonschema.validate(args, schema['function'].get('parameters', {}))
            except jsonschema.ValidationError as error:
                raise ValueError('The proposed operation does not satisfy its argument schema: ' + error.message) from error
        elif operation.transport_tool.startswith('mcp__') and operation.tool == operation.transport_tool:
            raise ValueError('The proposed MCP operation has no validated argument schema')
    required = {'send_email': ('to', 'subject', 'body'), 'reply_to_email': ('uid', 'body'),
                'delete_email': ('uid',), 'archive_email': ('uid',),
                'block_sender': ('sender',)}.get(operation.tool, ())
    if required and (not isinstance(args, dict) or any(
            not isinstance(args.get(key), (str, int)) or not str(args[key]).strip()
            for key in required)):
        raise ValueError('The exact operation is missing required material arguments')
    if not operation.input.strip():
        raise ValueError('The exact operation requires arguments')
    send_preview = None
    if operation.tool in WHATSAPP_SEND_TOOLS:
        from src.whatsapp.agent import send_preview as preview

        if not isinstance(args, dict):
            raise ValueError('The exact operation requires arguments')
        send_preview = preview(authority.owner, operation.tool, args)
    pending = tool_approval_store.create(owner=authority.owner, session_id=authority.session_id,
        origin_run_id=security.run_id, tool_name=operation.transport_tool, content=operation.input,
        workspace=workspace, document_id=document_id,
        external_untrusted_context_seen=security.external_untrusted_context_seen,
        external_origin_seen=bool(security.external_origin_seen),
        external_sources=security.all_sources,
        private_read_after_outside=bool(security.private_read_after_outside or security.own_data_read),
        capabilities=capabilities_for_action(operation.transport_tool, operation.input),
        request_authority=authority, client_runtime_context=context, exact_only=True,
        mailbox_message=mailbox_message, send_preview=send_preview)
    try:
        bound = pending.backend_operation
        if bound is None:
            raise ResourceIdentityError('The requested backend/tool is unavailable or its identity is unresolved')
        bound.validate(context)
        if any(grant.permits(operation) for grant in authority.approval_grants):
            from backend.agent.capabilities import OWNED_MANAGER_PROPOSALS
            from src.agent_runtime.owned_resources import admit_owned_operation

            owned = operation.tool in OWNED_MANAGER_PROPOSALS
            if (not authority.permits_approval(operation)
                    or not isinstance(bound.resource, NativeBackendResource)
                    or bound.resource not in authority.backend_resources
                    or owned and pending.owned_operation is None):
                raise ResourceIdentityError('The private operation is outside its sealed backend or record scope')
            if owned:
                admit_owned_operation(authority, operation, approved=pending.owned_operation)
        if isinstance(bound.resource, NativeBackendResource):
            if needs_owned_binding(operation) and pending.owned_operation is None:
                from src.agent_runtime.owned_resources import resolve_owned_operation
                # Surface the precise selector failure (for example an ambiguous title) so
                # the model can correct its call exactly as it could before approval.
                resolve_owned_operation(operation, owner=authority.owner, thread_id=authority.session_id,
                                        request_id=authority.request_id, document_id=document_id)
                raise ResourceIdentityError('The requested record is unavailable or not owned by this request')
            if needs_process_binding(operation, bound.resource) and pending.process_operation is None:
                raise ResourceIdentityError('The requested process boundary could not be sealed')
            if requires_filesystem_binding(operation) and pending.resource_operation is None:
                # A protected workspace is invisible here: the broker seals the
                # patch targets when the approved patch is admitted, and binds
                # the admission to this approval (owner, request, exact text).
                from src.workspace_broker.runtime import protected_workspace
                if operation.tool != 'apply_patch' or protected_workspace(authority.workspace) is None:
                    raise ResourceIdentityError('The requested filesystem boundary could not be sealed')
        if editor_revision is not None:
            editor_revision.require(pending.owned_operation)
        reason = 'This operation requires exact user approval before execution.'
        if send_preview is not None:
            reason = 'The assistant wrote this message. Check the recipient and the text.'
        if bound.resource.namespace in {'execution_bridge', 'client_bridge'}:
            reason = ('This operation will run through the external execution bridge at '
                      f'{bound.resource.endpoint_id}. Approve only the displayed operation and arguments.')
        return pending.public_payload(reason=reason)
    except Exception:
        tool_approval_store.consume(pending.approval_id, decision='deny', owner=authority.owner,
                                    session_id=authority.session_id)
        raise
