"""Legacy browser compatibility cannot bypass runtime resource and approval gates."""
from unittest.mock import AsyncMock

import pytest

from routes import chat_routes
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_types import ToolBlock
from src import tool_execution


def test_empty_legacy_browser_flag_does_not_enable_compatibility(monkeypatch):
    monkeypatch.setenv('ODYSSEUS_PRIVATE_BROWSER_LEGACY', '')
    assert not tool_execution._legacy_private_browser_enabled()
    assert not chat_routes._private_browser_service_available()


def test_unset_legacy_browser_flag_matches_between_chat_and_execution(monkeypatch):
    monkeypatch.delenv('ODYSSEUS_PRIVATE_BROWSER_LEGACY', raising=False)
    monkeypatch.setenv('AGENT_BROWSER_BIN', '/usr/local/bin/agent-browser')
    assert not tool_execution._legacy_private_browser_enabled()
    assert not chat_routes._private_browser_service_available()


@pytest.mark.asyncio
async def test_unset_legacy_browser_refuses_open_consistently(monkeypatch):
    monkeypatch.delenv('ODYSSEUS_PRIVATE_BROWSER_LEGACY', raising=False)
    monkeypatch.setenv('AGENT_BROWSER_BIN', '/usr/local/bin/agent-browser')
    assert not chat_routes._private_browser_service_available()
    authority = RequestAuthority('request', 'admin', 'thread', '', (OperationGrant('private_browser'),))
    _, result = await tool_execution.execute_tool_block(
        ToolBlock('private_browser', '{"action":"open","url":"https://example.com"}'),
        owner='admin', session_id='thread', request_authority=authority,
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=False))
    assert result.get('exit_code') == 1
    assert result.get('failure_kind') == 'browser_page_authority_unavailable'


@pytest.mark.asyncio
@pytest.mark.parametrize('untrusted', [False, True])
async def test_legacy_browser_never_bypasses_untrusted_context_gate(monkeypatch, untrusted):
    monkeypatch.setenv('ODYSSEUS_PRIVATE_BROWSER_LEGACY', '1')
    legacy = AsyncMock(return_value=('executed', {'exit_code': 0}))
    monkeypatch.setattr(tool_execution, '_legacy_private_browser', legacy)
    authority = RequestAuthority('request', 'alice', 'thread', '', (OperationGrant('private_browser'),))
    _, result = await tool_execution.execute_tool_block(
        ToolBlock('private_browser', '{"action":"click","selector":"#submit"}'),
        owner='alice', session_id='thread', request_authority=authority,
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=untrusted))
    assert result.get('exit_code') != 0
    legacy.assert_not_awaited()
