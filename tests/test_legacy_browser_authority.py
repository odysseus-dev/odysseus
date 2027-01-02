"""Browser control is for the owner's own live chat and never skips the outside-content gate."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from routes import chat_routes
from src import tool_execution, tool_security
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.prompt_security import untrusted_context_message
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


async def _run(owner='admin', *, live=True, inherited=False, workspace=None, **context):
    authority = replace(
        RequestAuthority('request', owner, 'thread', workspace or '', (OperationGrant('private_browser'),)),
        live_owner_chat=live, inherited=inherited)
    _, result = await tool_execution.execute_tool_block(
        ToolBlock('private_browser', OPEN), owner=owner, session_id='thread', workspace=workspace,
        request_authority=authority, security_context=ToolRunSecurityContext(**context))
    return result


@pytest.mark.asyncio
async def test_the_owner_can_control_the_browser_without_a_hidden_setting(browser):
    assert chat_routes._private_browser_service_available('admin')
    assert (await _run())['exit_code'] == 0
    browser.assert_awaited_once()


@pytest.mark.asyncio
async def test_it_opens_a_page_of_the_workspace_and_nothing_outside(browser, tmp_path):
    from src.agent_tools.web_tools_prewave3 import PrivateBrowserTool

    workspace = tmp_path / 'work'
    workspace.mkdir()
    (workspace / 'page.html').write_text('<h1>Hello</h1>')
    (tmp_path / 'outside.html').write_text('private')
    seen = {}

    async def run(*_args, **_kwargs):
        for name in ('/workspace/page.html', 'file:///workspace/page.html', '/workspace/../outside.html'):
            try:
                seen[name] = PrivateBrowserTool._resolve_local_file_url(name)
            except ValueError:
                seen[name] = None
        return 'private_browser: EXECUTED', {'exit_code': 0}

    browser.side_effect = run
    assert (await _run(workspace=str(workspace)))['exit_code'] == 0
    page = (workspace / 'page.html').resolve().as_uri()
    assert list(seen.values()) == [page, page, None]
    assert tool_execution.get_active_workspace() is None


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


@pytest.fixture
def guard(monkeypatch):
    """The real guard, with only the stored setting and the account replaced."""
    from src import settings

    stored = settings.get_setting
    monkeypatch.setattr(tool_security, 'owner_is_admin_or_single_user', lambda owner: owner == 'admin')

    def switch(on):
        monkeypatch.setattr(settings, 'get_setting', lambda key, *default: (
            on if key == 'external_untrusted_context_gate' else stored(key, *default)))
    return switch


async def _act(command, *seen, context=None):
    context = context or ToolRunSecurityContext()
    for tool in seen:
        context.observe_tool_result(tool, {'output': 'outside text', 'exit_code': 0}, '{"action":"open"}')
    authority = replace(
        RequestAuthority('request', 'admin', 'thread', '', (OperationGrant('private_browser'),)),
        live_owner_chat=True)
    _, result = await tool_execution.execute_tool_block(
        ToolBlock('private_browser', command if isinstance(command, str) else json.dumps(command)),
        owner='admin', session_id='thread', request_authority=authority, security_context=context)
    return result


ORDERS = [('web_fetch',), ('private_browser',), ('read_email',), ('read_email', 'web_fetch'),
          ('web_fetch', 'read_email')]
ACTS = [
    {'action': 'open', 'url': 'https://example.com'}, {'action': 'click', 'selector': '@e1'},
    {'action': 'fill', 'selector': '@e1', 'text': 'x'}, {'action': 'type', 'selector': '@e1', 'text': 'x'},
    {'action': 'press', 'key': 'Enter'}, {'action': 'select', 'selector': '@e1', 'value': 'x'},
    {'action': 'evaluate', 'script': '1'},
]
OTHER_ACTS = [
    {'action': 'goto', 'url': 'https://example.com'}, {'action': 'navigate', 'url': 'https://example.com'},
    {'action': 'search', 'query': 'x'}, {'action': 'read', 'url': 'https://example.com'},
    {'action': ' Click ', 'selector': '@e1'}, {'action': 'close'}, {'action': 'scroll', 'direction': 'bottom'},
    {'action': 'scroll', 'target': 'top'}, {'action': 'screenshot', 'path': '/workspace/a.png'},
    {'action': 'wait', 'selector': '--fn=1'}, {'action': 'something_new'}, {'selector': '@e1'},
    'https://example.com', {'action': 'batch'}, {'action': 'batch', 'commands': 'click @e1'},
    *({'action': 'batch', 'commands': [['snapshot'], command]} for command in (
        ['open', 'https://example.com'], ['read', 'https://example.com'], ['read', '/workspace/a.html'],
        ['click', '@e1'], ['fill', '@e1', 'x'], ['type', '@e1', 'x'], ['press', 'Enter'], ['select', '@e1', 'x'],
        ['eval', '1'], ['evaluate', '1'], ['find', 'role', 'button', 'click'], ['wait', '--fn', '1'],
        ['get', 'cdp-url'], ['get', ['text']], ['something_new'], [], 'click @e1', {'action': 'click', 'selector': '@e1'},
        {'action': 'open', 'url': 'https://example.com'}, {'action': 'evaluate', 'script': '1'},
        {'action': 'batch', 'commands': [['click', '@e1']]})),
]
LOOKS = [
    {'action': 'snapshot'}, {'action': 'read'}, {'action': 'read', 'selector': 'h1'},
    {'action': 'find', 'find': 'Total'}, {'action': 'screenshot'}, {'action': 'scroll', 'direction': 'down'},
    {'action': 'wait', 'timeout_ms': 500}, {'action': 'batch', 'commands': []},
    {'action': 'batch', 'commands': [['snapshot', '-i'], ['read', 'h1'], ['find', 'Total'], ['get', 'text', 'body'],
                                     ['wait', None, 500], ['scroll', 'down', 300], ['screenshot'],
                                     {'action': 'read', 'selector': 'h1'}]},
]


@pytest.mark.asyncio
@pytest.mark.parametrize('seen', ORDERS, ids='+'.join)
@pytest.mark.parametrize('command', ACTS, ids=lambda command: command['action'])
async def test_the_guard_refuses_actions_after_outside_text(browser, guard, seen, command):
    guard(True)
    result = await _act(command, *seen)
    assert result['blocked'] and result['policy'] == 'external_untrusted_context'
    browser.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('command', OTHER_ACTS, ids=str)
async def test_every_other_way_to_act_counts_too(browser, guard, command):
    guard(True)
    assert (await _act(command, 'web_fetch'))['policy'] == 'external_untrusted_context'
    browser.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['active email reader', 'active editor document', 'web search results'])
async def test_opened_mail_and_documents_count_as_outside_text(browser, guard, source):
    guard(True)
    context = ToolRunSecurityContext()
    context.observe_messages([untrusted_context_message(source, 'text')])
    assert (await _act(ACTS[1], context=context))['policy'] == 'external_untrusted_context'
    browser.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('command', LOOKS, ids=str)
async def test_looking_at_the_open_page_stays_allowed(browser, guard, command):
    guard(True)
    assert (await _act(command, 'web_fetch'))['exit_code'] == 0
    browser.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('on, seen', [(True, ()), *((False, seen) for seen in ORDERS)], ids=str)
@pytest.mark.parametrize('command', ACTS, ids=lambda command: command['action'])
async def test_nothing_changes_without_outside_text_or_with_the_guard_off(browser, guard, on, seen, command):
    guard(on)
    assert (await _act(command, *seen))['exit_code'] == 0
    browser.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('on', [True, False])
@pytest.mark.parametrize('result', [
    {'output': 'a page', 'exit_code': 0}, {'error': 'text of a page that failed', 'exit_code': 1}], ids=['page', 'error'])
async def test_dispatch_itself_records_that_a_page_was_opened(browser, guard, on, result):
    """Not every engine reports results to the guard, so the dispatcher has to."""
    guard(on)
    browser.return_value = ('private_browser', result)
    context = ToolRunSecurityContext()
    assert await _act(ACTS[0], context=context) == result
    click = await _act(ACTS[1], context=context)
    assert bool(click.get('blocked')) is on
    assert browser.await_count == (1 if on else 2)


def test_an_autonomy_grant_does_not_lift_the_guard(monkeypatch):
    lifted = ToolGateDecision(True)
    monkeypatch.setattr(ToolRunSecurityContext, '_autonomy_lift', lambda *a, **k: lifted)
    context = ToolRunSecurityContext(external_untrusted_context_seen=True)
    assert not context.decision_for('private_browser', OPEN).allowed
    assert context.decision_for('private_browser', '{"action":"snapshot"}').allowed


def test_the_chat_finds_the_program_where_the_tool_does_and_offers_no_token_the_browser(browser, monkeypatch):
    from src import browser_tool

    monkeypatch.setattr(chat_routes.shutil, 'which', lambda name: None)
    monkeypatch.setattr(browser_tool, 'find', lambda: '/home/me/.local/bin/agent-browser')
    assert chat_routes._private_browser_service_available('admin')
    assert not chat_routes._private_browser_service_available('admin', delegated=True)
    monkeypatch.setattr(browser_tool, 'find', lambda: None)
    assert not chat_routes._private_browser_service_available('admin')
