"""Browser control is for the owner's own live chat and never skips the outside-content gate."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from routes import chat_routes
from src import tool_execution, tool_security
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.tool_capabilities import ToolGateDecision, ToolRunSecurityContext
from src.tool_types import ToolBlock

OPEN = '{"action":"open","url":"https://example.com"}'


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.delenv('ODYSSEUS_PRIVATE_BROWSER_LEGACY', raising=False)
    monkeypatch.setenv('AGENT_BROWSER_BIN', '/usr/local/bin/agent-browser')
    for module in (tool_execution, tool_security):
        monkeypatch.setattr(module, 'trusted_full_access', lambda owner: owner == 'admin')
    run = AsyncMock(return_value=('private_browser: EXECUTED', {'exit_code': 0}))
    monkeypatch.setattr(tool_execution, '_legacy_private_browser', run)
    return run


async def _run(owner='admin', *, live=True, inherited=False, **context):
    authority = replace(
        RequestAuthority('request', owner, 'thread', '', (OperationGrant('private_browser'),)),
        live_owner_chat=live, inherited=inherited)
    _, result = await tool_execution.execute_tool_block(
        ToolBlock('private_browser', OPEN), owner=owner, session_id='thread',
        request_authority=authority, security_context=ToolRunSecurityContext(**context))
    return result


@pytest.mark.asyncio
async def test_the_owner_can_control_the_browser_without_a_hidden_setting(browser):
    assert chat_routes._private_browser_service_available('admin')
    assert (await _run())['exit_code'] == 0
    browser.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    {'owner': 'alice'}, {'live': False}, {'inherited': True}, {'unattended': True}, {'delegated_credential': True},
])
async def test_nobody_else_can(browser, case):
    assert not chat_routes._private_browser_service_available('alice')
    assert (await _run(**case)).get('exit_code') != 0
    browser.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('value', ['', '0', 'off'])
async def test_it_can_be_turned_off(browser, monkeypatch, value):
    monkeypatch.setenv('ODYSSEUS_PRIVATE_BROWSER_LEGACY', value)
    assert not chat_routes._private_browser_service_available('admin')
    assert (await _run())['failure_kind'] == 'browser_page_authority_unavailable'
    browser.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('decision', [
    ToolGateDecision(False, 'needs approval'), ToolGateDecision(True, isolate_network=True),
])
async def test_the_outside_content_gate_still_decides(browser, monkeypatch, decision):
    monkeypatch.setattr(ToolRunSecurityContext, 'decision_for', lambda *a, **k: decision)
    result = await _run(external_untrusted_context_seen=True)
    assert result['blocked'] and result['policy'] == 'external_untrusted_context'
    browser.assert_not_awaited()
