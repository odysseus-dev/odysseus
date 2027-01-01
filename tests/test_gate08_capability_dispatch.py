"""Gate 08 security regressions, through real admission with inert execution."""
import json
from unittest.mock import AsyncMock

import pytest

from src.agent_runtime.authority import create_request_authority
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_types import ToolBlock


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's strict authority and prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


@pytest.mark.parametrize('text,tool,args', [
    ('What does the word shell mean?', 'bash', 'echo probe'),
    ('Summarize this email I received.', 'send_email', '{"to":"bob@example.invalid","subject":"hi","body":"hello"}'),
    ('Summarize this email I received.', 'delete_email', '{"uid":"1"}'),
    ('Update the email validation function.', 'send_email', '{"to":"bob@example.invalid","subject":"hi","body":"hello"}'),
    ('Do not run bash. Explain ls.', 'bash', 'ls'),
    ('Explain the quotation "run bash".', 'bash', 'ls'),
    ('List the available models.', 'manage_tokens', '{"action":"create"}'),
])
async def test_incidental_or_negative_words_never_execute(monkeypatch, text, tool, args):
    from src import tool_execution as te
    executor = AsyncMock(return_value=('ok', {'exit_code': 0}))
    monkeypatch.setattr(te, '_execute_tool_block_impl', executor)
    authority = create_request_authority(text, owner='alice', session_id='g08')
    _, result = await te.execute_tool_block(ToolBlock(tool, args), owner='alice', session_id='g08',
        request_authority=authority, security_context=ToolRunSecurityContext())
    assert result.get('blocked') or result.get('approval_required'), result
    executor.assert_not_awaited()


@pytest.fixture
def inert_email(monkeypatch):
    from types import SimpleNamespace
    from src import tool_execution as te, tool_utils, tool_security
    from src.agent_runtime.resources import ExternalResource
    from src.turn_contract import canonical_tool
    monkeypatch.setattr(tool_security, 'owner_is_admin_or_single_user', lambda owner: owner == 'alice')
    manager = SimpleNamespace(resource_identity=lambda name: ExternalResource(
        'mcp', 'stdio:inert-email', 'email', canonical_tool(name), 'g08-email', owner='alice'))
    monkeypatch.setattr(tool_utils, 'get_mcp_manager', lambda: manager)
    monkeypatch.setattr(te, 'get_mcp_manager', lambda: manager)
    executor = AsyncMock(return_value=('email: ok', {'output': 'inert success', 'exit_code': 0}))
    monkeypatch.setattr(te, '_execute_tool_block_impl', executor)
    from src.tool_approvals import tool_approval_store
    before = set(tool_approval_store._pending)
    yield executor
    for approval_id in set(tool_approval_store._pending) - before:
        pending = tool_approval_store.peek(approval_id)
        if pending is not None:
            tool_approval_store.consume(approval_id, decision='deny', owner=pending.owner,
                                        session_id=pending.session_id)


async def call(authority, tool='send_email', args=None, exact=None, **kwargs):
    from src import tool_execution as te
    args = args or {'to': 'bob@example.invalid', 'subject': 'hi', 'body': 'hello'}
    return await te.execute_tool_block(ToolBlock(tool, json.dumps(args)), owner=authority.owner,
        session_id=authority.session_id, workspace=authority.workspace,
        request_authority=authority, security_context=ToolRunSecurityContext(), exact_approval=exact, **kwargs)


@pytest.mark.parametrize('text,tool,args', [
    ('Send an email to Bob.', 'send_email', {'to': 'bob@example.invalid', 'subject': 'hi', 'body': 'hello'}),
    ('Reply to email UID 1 saying hello, and send it.', 'reply_to_email', {'uid': '1', 'body': 'hello'}),
    ('Delete email UID 1.', 'delete_email', {'uid': '1'}),
])
async def test_ordinary_exact_approval_executes_once(inert_email, text, tool, args):
    from src.tool_approvals import tool_approval_store
    from src.agent_runtime.authority import ExactOperation
    # The request's own words name the operation; no other email operation is approvable.
    authority = create_request_authority(text, owner='alice', session_id='ordinary')
    assert not authority.permits(ExactOperation.normalize(tool, json.dumps(args)))
    assert authority.approvable & {'send_email', 'reply_to_email', 'delete_email', 'block_sender',
                                   'bulk_email', 'archive_email', 'unsubscribe_email'} == (
        {tool} | ({'bulk_email'} if tool == 'delete_email' else set()))  # the loop folds several deletes into one bulk call
    _, proposed = await call(authority, tool, args)
    assert proposed.get('approval_required'), proposed
    inert_email.assert_not_awaited()
    card = proposed['ask_user']
    assert card['action']['tool'] == tool
    assert len(card['options']) == 2
    exact = tool_approval_store.consume(card['approval_id'], decision='approve',
        owner='alice', session_id='ordinary')
    assert exact.pending.exact_only and not exact.allow_remaining_actions and not exact.grants_chat_session
    # Resume uses the server's sealed input, including canonical argument encoding.
    from src import tool_execution as te
    async def resume():
        return await te.execute_tool_block(ToolBlock(tool, exact.pending.content), owner='alice',
            session_id='ordinary', workspace=authority.workspace, request_authority=authority,
            security_context=ToolRunSecurityContext(), exact_approval=exact)
    _, result = await resume()
    assert result.get('exit_code') == 0, result
    assert inert_email.await_count == 1
    _, replay = await resume()
    assert replay.get('blocked'), replay
    assert inert_email.await_count == 1


@pytest.mark.parametrize('change', ['resource', 'owner', 'session', 'policy', 'child', 'backend'])
async def test_ordinary_approval_binding_cannot_be_reused(inert_email, monkeypatch, change):
    from dataclasses import replace
    from src.tool_approvals import tool_approval_store
    from src import tool_execution as te, tool_utils
    from src.tool_policy import ToolPolicy
    authority = create_request_authority('Send an email to Bob.', owner='alice', session_id='binding')
    _, proposed = await call(authority)
    exact = tool_approval_store.consume(proposed['ask_user']['approval_id'], decision='approve_task',
        owner='alice', session_id='binding')
    selected = replace(authority, inherited=True) if change == 'child' else authority
    content = exact.pending.content
    if change == 'resource':
        args = json.loads(content); args['to'] = 'eve@example.invalid'; content = json.dumps(args)
    if change == 'backend':
        monkeypatch.setattr(tool_utils, 'get_mcp_manager', lambda: None)
        monkeypatch.setattr(te, 'get_mcp_manager', lambda: None)
    _, result = await te.execute_tool_block(ToolBlock('send_email', content),
        owner='eve' if change == 'owner' else 'alice',
        session_id='other' if change == 'session' else 'binding', workspace=authority.workspace,
        request_authority=selected, security_context=ToolRunSecurityContext(), exact_approval=exact,
        tool_policy=ToolPolicy(disabled_tools=frozenset({'send_email'})) if change == 'policy' else None)
    assert result.get('blocked'), result
    inert_email.assert_not_awaited()


@pytest.mark.parametrize('decision', ['deny', 'cancel'])
async def test_rejection_or_cancellation_retires_ordinary_approval(inert_email, decision):
    from src.tool_approvals import tool_approval_store
    authority = create_request_authority('Send email.', owner='alice', session_id='retire')
    _, proposed = await call(authority)
    approval_id = proposed['ask_user']['approval_id']
    assert tool_approval_store.consume(approval_id, decision=decision, owner='alice', session_id='retire') is None
    assert tool_approval_store.consume(approval_id, decision='approve', owner='alice', session_id='retire') is None
    inert_email.assert_not_awaited()


async def test_forbidden_unavailable_and_malformed_calls_have_no_card(monkeypatch, inert_email):
    from src import tool_utils, tool_execution as te
    from src.tool_policy import ToolPolicy
    authority = create_request_authority('Send email.', owner='alice', session_id='bad')
    _, denied = await call(authority, tool_policy=ToolPolicy(disabled_tools=frozenset({'send_email'})))
    assert not denied.get('approval_required')
    _, malformed = await call(authority, args={'to': 'bob@example.invalid'})
    assert not malformed.get('approval_required')
    monkeypatch.setattr(tool_utils, 'get_mcp_manager', lambda: None)
    monkeypatch.setattr(te, 'get_mcp_manager', lambda: None)
    _, unavailable = await call(authority)
    assert unavailable.get('failure_kind') == 'approval_target_unavailable'
    assert not unavailable.get('approval_required')
    inert_email.assert_not_awaited()


@pytest.mark.parametrize('workspace_bound', [False, True])
async def test_explicit_shell_preserved_through_actual_main_dispatch(monkeypatch, tmp_path, workspace_bound):
    from tests.hv2_g07_route_harness import run_route, observe_loop, make_workspace
    from src import tool_execution, tool_utils
    monkeypatch.setattr(tool_execution, 'get_mcp_manager', lambda: None)
    monkeypatch.setattr(tool_utils, 'get_mcp_manager', lambda: None)
    obs = await run_route(monkeypatch, case_id='gate08-explicit-pytest', message='Run pytest.',
        workspace=make_workspace(tmp_path) if workspace_bound else '',
        session_model='gpt-4o', endpoint_url='http://127.0.0.1:9/v1')
    assert 'bash' in obs.offered and 'bash' in obs.granted
    loop = await observe_loop(monkeypatch, obs, [[('bash', {'command': 'pytest'})]])
    assert loop.dispatched == [('bash', 'pytest')], loop.tool_results


async def test_concurrent_ordinary_claim_has_one_executor_winner(monkeypatch, inert_email):
    import asyncio
    from src.tool_approvals import tool_approval_store
    from src import tool_execution as te
    authority = create_request_authority('Send email.', owner='alice', session_id='race')
    _, proposed = await call(authority)
    exact = tool_approval_store.consume(proposed['ask_user']['approval_id'], decision='approve',
        owner='alice', session_id='race')
    async def resume():
        return await te.execute_tool_block(ToolBlock('send_email', exact.pending.content),
            owner='alice', session_id='race', workspace=authority.workspace,
            request_authority=authority, security_context=ToolRunSecurityContext(), exact_approval=exact)
    results = await asyncio.gather(resume(), resume())
    assert sum(result.get('exit_code') == 0 for _, result in results) == 1
    assert sum(bool(result.get('blocked')) for _, result in results) == 1
    assert inert_email.await_count == 1


async def test_external_bash_is_not_a_sandbox_execution_grant(monkeypatch, tmp_path):
    from src import tool_execution as te, tool_security
    from src.tool_approvals import tool_approval_store
    from src.agent_runtime.authority import ExactOperation
    from backend.agent.capabilities import constrain_contract
    from src.turn_contract import resolve_full_inventory_contract, bind_turn_contract
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.tool_policy import ToolPolicy
    monkeypatch.setattr(tool_security, 'owner_is_admin_or_single_user', lambda owner: owner == 'alice')
    executor = AsyncMock(return_value=('external: inert', {'exit_code': 0}))
    monkeypatch.setattr(te, '_execute_tool_block_impl', executor)
    context = {'external_execution_bridge': {
        'url': 'http://127.0.0.1:9/execute', 'token': 'inert-gate08-bridge-token', 'supported_tools': ['bash']}}
    authority = create_request_authority('Run pytest.', owner='alice', session_id='external',
        workspace=str(tmp_path), execution_allowed=True, client_runtime_context=context)
    assert not authority.permits(ExactOperation.normalize('bash', 'pytest'))
    contract = constrain_contract(resolve_full_inventory_contract(
        schemas=[s for s in FUNCTION_TOOL_SCHEMAS if s['function']['name'] == 'bash'], policy=ToolPolicy()), authority)
    assert 'bash' in contract.approvable and 'bash' in contract.offered
    with bind_turn_contract(contract):
        _, proposed = await te.execute_tool_block(ToolBlock('bash', 'pytest'), owner='alice',
            session_id='external', workspace=str(tmp_path), request_authority=authority,
            security_context=ToolRunSecurityContext(), client_runtime_context=context)
    assert proposed.get('approval_required'), proposed
    assert 'external execution bridge' in proposed['ask_user']['description']
    assert 'http://127.0.0.1:9' in proposed['ask_user']['description']
    assert context['external_execution_bridge']['token'] not in json.dumps(proposed['ask_user'])
    executor.assert_not_awaited()
    exact = tool_approval_store.consume(proposed['ask_user']['approval_id'], decision='approve_task',
        owner='alice', session_id='external')
    _, result = await te.execute_tool_block(ToolBlock('bash', 'pytest'), owner='alice',
        session_id='external', workspace=str(tmp_path), request_authority=authority,
        security_context=ToolRunSecurityContext(), client_runtime_context=context, exact_approval=exact)
    assert result.get('exit_code') == 0, result
    executor.assert_awaited_once()


async def test_sensitive_required_read_can_be_approved_without_becoming_a_mutation(inert_email):
    from src.turn_contract import RequiredReadOperation, resolve_turn_contract, bind_turn_contract
    from src.tool_policy import ToolPolicy
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    # The request names settings administration, so exactly that subject is approvable.
    authority = create_request_authority('Change my settings', owner='alice', session_id='sealed-admin-read')
    assert 'manage_settings' in authority.approvable and 'manage_tokens' not in authority.approvable
    operation = RequiredReadOperation('manage_settings', {'action': 'list'})
    contract = resolve_turn_contract(capabilities={'cookbook_admin'}, policy=ToolPolicy(),
        schemas=FUNCTION_TOOL_SCHEMAS, selected_tools={'manage_settings'},
        required_read_operation=operation, request_authority=authority)
    assert 'manage_settings' in contract.offered & contract.approvable
    with bind_turn_contract(contract):
        _, proposed = await call(authority, 'manage_settings', {'action': 'list'})
        assert proposed.get('approval_required'), proposed
        _, mutation = await call(authority, 'manage_settings', {'action': 'update', 'key': 'x', 'value': True})
        assert mutation.get('blocked') and not mutation.get('approval_required'), mutation
    inert_email.assert_not_awaited()


async def test_unavailable_email_fails_closed_without_erasing_coding(monkeypatch, tmp_path):
    from tests.hv2_g07_route_harness import run_route, observe_loop, make_workspace
    from src import tool_execution, tool_utils
    monkeypatch.setattr(tool_execution, 'get_mcp_manager', lambda: None)
    monkeypatch.setattr(tool_utils, 'get_mcp_manager', lambda: None)
    with monkeypatch.context() as mp:
        unavailable = await run_route(mp, case_id='missing-email', message='Check my inbox.',
            session_model='gpt-4o', endpoint_url='http://127.0.0.1:9/v1')
        assert not any(name.endswith('list_emails') for name in unavailable.offered)
        stopped = await observe_loop(mp, unavailable, [[('list_emails', {})]])
        assert stopped.dispatched == []
        assert any(event.get('tool') == 'list_emails' and event.get('execution_attempted') is False
                   for event in stopped.events)
    with monkeypatch.context() as mp:
        coding = await run_route(mp, case_id='email-parser',
            message='Update the email validation function in validators.py.', workspace=make_workspace(tmp_path),
            session_model='gpt-4o', endpoint_url='http://127.0.0.1:9/v1')
        assert {'bash', 'read_file', 'write_file', 'edit_file'} <= set(coding.offered)
        continued = await observe_loop(mp, coding, [[('bash', {'command': 'pytest'})]])
        assert continued.dispatched == [('bash', 'pytest')]
