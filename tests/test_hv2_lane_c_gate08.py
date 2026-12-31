"""Existing Gate08 owns exact approvals even when catalog generations change."""
from dataclasses import replace

import pytest

from src.agent_runtime.authority import create_request_authority
from src.agent_runtime.capability_registry import CapabilityRegistry
from tests.test_gate08_capability_dispatch import inert_email, call  # noqa: F401


@pytest.fixture(autouse=True)
def _strict_authority_safeguard_enabled(monkeypatch):
    """Keep dev's strict per-request authority assertions under safeguard-on mode."""
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)


@pytest.mark.parametrize('change', ['none', 'owner', 'child', 'backend'])
async def test_catalog_cannot_expand_or_reuse_existing_exact_approval(inert_email, monkeypatch, change):
    from src import tool_execution, tool_utils
    from src.tool_approvals import tool_approval_store
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_types import ToolBlock
    r = CapabilityRegistry()
    authority = create_request_authority('Send an email to Bob.', owner='alice', session_id='catalog-exact')
    before = authority.to_dict()
    _, proposed = await call(authority)
    assert proposed.get('approval_required')
    inert_email.assert_not_awaited()
    exact = tool_approval_store.consume(proposed['ask_user']['approval_id'], decision='approve',
                                        owner='alice', session_id='catalog-exact')
    assert exact is not None
    p = r.register_plugin('email', manifest={'producer.py': 'a' * 64}, owner='alice')
    r.register_tool(p.handle, 'send_email', {})
    r.initialize(p.handle)
    r.revoke('plugin', 'email')
    r.refresh()  # metadata changes cannot issue or refresh an approval
    assert authority.to_dict() == before
    if change == 'backend':
        monkeypatch.setattr(tool_utils, 'get_mcp_manager', lambda: None)
        monkeypatch.setattr(tool_execution, 'get_mcp_manager', lambda: None)
    selected = replace(authority, inherited=True) if change == 'child' else authority
    options = dict(owner='bob' if change == 'owner' else 'alice', session_id='catalog-exact',
                   workspace=authority.workspace, request_authority=selected, exact_approval=exact,
                   security_context=ToolRunSecurityContext())
    _, result = await tool_execution.execute_tool_block(ToolBlock('send_email', exact.pending.content), **options)
    if change == 'none':
        assert result.get('exit_code') == 0
        assert inert_email.await_count == 1
        _, replay = await tool_execution.execute_tool_block(ToolBlock('send_email', exact.pending.content), **options)
        assert replay.get('blocked')
        assert inert_email.await_count == 1
    else:
        assert result.get('blocked')
        inert_email.assert_not_awaited()
