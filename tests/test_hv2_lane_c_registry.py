"""Facade integration with real first-party metadata and MCP discovery owners."""
import json
import threading
from dataclasses import FrozenInstanceError
from unittest.mock import AsyncMock

import pytest

from src.agent_runtime import capability_registry as module
from src.agent_runtime.capability_registry import CapabilityCollisionError, CapabilityRegistry, PluginStateError
from src.tool_capabilities import TOOL_CAPABILITIES, capabilities_for_tool
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.tool_types import TOOL_TAGS


def refreshed_registry(manager):
    registry = CapabilityRegistry(manager)
    registry.refresh()
    return registry


@pytest.fixture
def manager():
    from src.mcp_manager import McpManager
    mgr = McpManager()
    mgr._tools['personal'] = [dict(name='read_notes', description='untrusted',
                                  input_schema={'type': 'object', 'properties': {'query': {'type': 'string'}}},
                                  annotations={'readOnlyHint': True})]
    mgr._connections['personal'] = {'status': 'connected', 'name': 'Personal'}
    mgr._sessions['personal'] = object()
    mgr._resource_endpoints['personal'] = ('stdio:personal',)
    mgr._resource_owners['personal'] = 'alice'
    mgr._register_resource_connection('personal', mgr._sessions['personal'])
    return mgr


def test_first_party_inventory_schema_classification_and_invoker_without_plugins():
    r = CapabilityRegistry()
    snap = r.snapshot()
    expected = set(TOOL_TAGS) | set(TOOL_CAPABILITIES) | {s['function']['name'] for s in FUNCTION_TOOL_SCHEMAS}
    assert set(snap.catalog) == expected
    assert not snap.plugins and not snap.revocations
    for name in expected:
        d, trusted = r.get(name), capabilities_for_tool(name)
        assert d.origin == 'builtin' and d.source_id == 'odysseus'
        assert d.effects == frozenset(e.value for e in trusted.effects)
        assert (d.result_integrity, d.known) == (trusted.result_integrity.value, trusted.known)
        assert d.invoker_reference == 'src.tool_execution.execute_tool_block'
        assert d.backend_binding is None  # arguments/context decide actual backend
    for entry in FUNCTION_TOOL_SCHEMAS:
        d = r.get(entry['function']['name'])
        assert d.to_dict()['schema'] == entry['function']['parameters']
        assert d.schema_profile == 'native-function'
    for name in expected - {s['function']['name'] for s in FUNCTION_TOOL_SCHEMAS}:
        assert r.get(name).schema_profile == 'legacy-tool-block'
    assert {'manage_calendar', 'manage_notes', 'send_email', 'read_file', 'app_api'} <= expected
    assert r.refresh() == snap


def test_current_class_handler_inventory_is_not_silently_omitted():
    from src.agent_tools import TOOL_HANDLERS
    assert set(TOOL_HANDLERS) <= set(CapabilityRegistry().snapshot().catalog)


@pytest.mark.parametrize('name', ['read_file', 'bash', 'shell', 'read', 'send_email', 'api_call'])
def test_plugin_and_builtin_alias_names_have_disjoint_exact_lookup(name):
    r = CapabilityRegistry()
    before = r.get(name)
    p = r.register_plugin('email', manifest={'producer.py': 'a' * 64}, owner='alice')
    d = r.register_tool(p.handle, name, {'type': 'object'})
    assert d.tool_id == 'plugin__email__' + name
    assert r.get(name) == before
    assert r.get(d.tool_id) == d == r.snapshot().catalog[d.tool_id]
    assert r.snapshot().catalog.get(name) == before


@pytest.mark.parametrize('origin', ['builtin', 'mcp', 'evil'])
def test_host_extension_api_cannot_claim_trusted_origin(origin):
    r = CapabilityRegistry()
    before = r.snapshot()
    with pytest.raises(ValueError):
        r.register_plugin('odysseus', manifest={'producer.py': 'a' * 64}, owner='alice', origin=origin)
    assert r.snapshot() == before


@pytest.mark.parametrize('alias', ['../etc passwd', 'mcp__email__send_email', 'plugin__p__t',
                                   't:read_file', 'a/b', 'a\\b', 'a\x00', 'a\n', 'а', ''])
def test_registry_rejects_malicious_names_atomically(alias):
    r = CapabilityRegistry()
    p = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice')
    before = r.snapshot()
    with pytest.raises(ValueError):
        r.register_tool(p.handle, alias, {})
    assert r.snapshot() == before


def test_malformed_contract_cannot_enter_registry():
    r = CapabilityRegistry()
    p = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice')
    before = r.snapshot()
    with pytest.raises(ValueError):
        r.register_tool(p.handle, 'tool', {'type': 'object', 'required': 'oops'})
    assert r.snapshot() == before


def test_idempotence_conflict_no_last_writer_wins_and_immutable_exports():
    r = CapabilityRegistry()
    p = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice')
    schema = {'properties': {'x': {'enum': ['a']}}}
    d = r.register_tool(p.handle, 'tool', schema)
    before = r.snapshot()
    assert r.register_tool(p.handle, 'tool', schema) == d
    assert r.snapshot() == before
    schema['properties']['x']['enum'].append('b')
    with pytest.raises(CapabilityCollisionError):
        r.register_tool(p.handle, 'tool', schema)
    assert r.snapshot() == before
    exported = before.to_dict()
    exported['catalog'][d.tool_id]['schema']['properties']['x']['enum'].append('c')
    exported['plugins'][0]['owner'] = 'mallory'
    assert r.get(d.tool_id).schema['properties']['x']['enum'] == ('a',)
    assert before.plugins[0].owner == 'alice'
    with pytest.raises(TypeError):
        before.catalog[d.tool_id] = None
    with pytest.raises(FrozenInstanceError):
        before.generation = 0
    json.dumps(before.to_dict())


def test_concurrent_tool_registration_has_exactly_one_winner():
    r = CapabilityRegistry()
    p = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice')
    before = r.snapshot().generation
    barrier = threading.Barrier(8, timeout=3)
    wins = []
    def register(i):
        barrier.wait()
        try:
            r.register_tool(p.handle, 'tool', {'properties': {str(i): {'type': 'string'}}})
            wins.append(i)
        except CapabilityCollisionError:
            pass
    threads = [threading.Thread(target=register, args=(i,)) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join(4)
    assert all(not t.is_alive() for t in threads)
    assert len(wins) == 1 and r.snapshot().generation == before + 1


def test_refresh_from_canonical_sources_changes_identity_without_aliasing(monkeypatch):
    r = CapabilityRegistry()
    old = r.snapshot()
    replacement = [dict(type='function', function=dict(name='read_file', parameters={'properties': {'path': {'type': 'integer'}}}))]
    monkeypatch.setattr(module, 'FUNCTION_TOOL_SCHEMAS', replacement)
    new = r.refresh()
    assert new.generation > old.generation
    assert new.catalog['read_file'].descriptor_id != old.catalog['read_file'].descriptor_id
    replacement[0]['function']['parameters']['properties']['path']['type'] = 'boolean'
    assert new.catalog['read_file'].schema['properties']['path']['type'] == 'integer'
    assert old.catalog['read_file'].schema['properties']['path']['type'] == 'string'


def test_duplicate_and_malformed_source_refresh_never_partially_publish(monkeypatch):
    r = CapabilityRegistry()
    old = r.snapshot()
    monkeypatch.setattr(module, 'FUNCTION_TOOL_SCHEMAS', FUNCTION_TOOL_SCHEMAS + [FUNCTION_TOOL_SCHEMAS[0]])
    with pytest.raises(CapabilityCollisionError):
        r.refresh()
    assert r.snapshot() == old


def test_mcp_projection_uses_actual_transport_binding_not_remote_annotations(manager):
    r = refreshed_registry(manager)
    d = r.get('mcp__personal__read_notes')
    assert d.owner == 'alice' and d.lifecycle_state == 'active'
    assert d.backend_binding['incarnation'] == manager.resource_identity(d.tool_id).incarnation
    assert d.effects == frozenset(e.value for e in capabilities_for_tool(d.tool_id).effects)
    assert not d.known and 'destructive' in d.effects  # readOnlyHint grants nothing
    assert d.lifecycle_generation == 0  # not the prompt-cache counter
    capture = manager.capability_catalog_snapshot()
    capture['tools'][0]['input_schema']['properties']['query']['type'] = 'integer'
    assert manager._tools['personal'][0]['input_schema']['properties']['query']['type'] == 'string'
    assert d.schema['properties']['query']['type'] == 'string'


def test_mcp_discovery_includes_tools_omitted_from_native_prompt(manager):
    manager._tools['memory'] = [dict(name='remember', input_schema={}, description='Memory')]
    assert 'mcp__memory__remember' not in {x['function']['name'] for x in manager.get_all_openai_schemas()}
    d = refreshed_registry(manager).get('mcp__memory__remember')
    assert d is not None and d.backend_binding is None and d.lifecycle_state == 'unavailable'


def test_mcp_reconnect_same_schema_and_same_inventory_counter_changes_identity(manager):
    r = refreshed_registry(manager)
    old = r.snapshot()
    manager._sessions['personal'] = object()
    manager._register_resource_connection('personal', manager._sessions['personal'])
    new = r.refresh()
    name = 'mcp__personal__read_notes'
    assert old.mcp_inventory_generation == new.mcp_inventory_generation
    assert old.catalog[name].schema == new.catalog[name].schema
    assert old.catalog[name].backend_binding != new.catalog[name].backend_binding
    assert old.catalog[name].descriptor_id != new.catalog[name].descriptor_id
    assert new.generation > old.generation


def test_mcp_backend_replacement_without_owner_identity_fails_closed(manager):
    r = refreshed_registry(manager)
    manager._sessions['personal'] = object()  # old resource record no longer matches
    d = r.refresh().catalog['mcp__personal__read_notes']
    assert d.backend_binding is None and d.owner is None and d.lifecycle_state == 'unavailable'


def test_mcp_revocation_tombstone_survives_reconnect_refresh_and_unrelated_builtin(manager):
    r = refreshed_registry(manager)
    old = r.get('read_file')
    revocation = r.revoke('mcp', 'personal')
    manager._sessions['personal'] = object()
    manager._register_resource_connection('personal', manager._sessions['personal'])
    d = r.refresh().catalog['mcp__personal__read_notes']
    assert d.lifecycle_state == 'revoked' and d.lifecycle_generation == revocation.generation
    assert r.get('read_file') == old


@pytest.mark.parametrize('name', ['../read', 'a__b', 'read\x00', 'send_email\n'])
def test_malformed_mcp_discovery_is_excluded_without_discarding_valid_rows(manager, name):
    r = refreshed_registry(manager)
    old = r.snapshot()
    manager._tools['personal'].append({'name': name, 'input_schema': {}})
    new = r.refresh()
    assert new.catalog == old.catalog
    assert new.generation > old.generation
    assert [r.reason for r in new.rejections if r.stage == 'registry'] == ['invalid-identity']
    assert r.refresh() == new


@pytest.mark.parametrize('requested', ['bash', 'plugin__p__shell', 'mcp__personal__read_notes'])
async def test_real_gate08_denies_ungranted_operation_despite_catalog_availability(monkeypatch, manager, requested):
    from src import tool_execution
    from src.agent_runtime.authority import RequestAuthority
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_types import ToolBlock
    r = refreshed_registry(manager)
    p = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice')
    r.register_tool(p.handle, 'shell', {})
    r.initialize(p.handle)
    executor = AsyncMock(return_value=('bad', {'exit_code': 0}))
    monkeypatch.setattr(tool_execution, '_execute_tool_block_impl', executor)
    authority = RequestAuthority('request', 'alice', 'thread', '', ())
    assert r.get(requested).lifecycle_state == 'active'
    sealed = authority.to_dict()
    _, result = await tool_execution.execute_tool_block(
        ToolBlock(requested, '{}'), owner='alice', session_id='thread',
        request_authority=authority, security_context=ToolRunSecurityContext())
    assert result.get('blocked') and result['failure_kind'] == 'request_authority_denied'
    executor.assert_not_awaited()
    assert authority.to_dict() == sealed
    assert r.snapshot().catalog['plugin__p__shell'].lifecycle_state == 'active'


async def test_builtin_dispatch_remains_usable_after_optional_revocation(monkeypatch, tmp_path):
    from src import tool_execution
    from src.agent_runtime.authority import OperationGrant, RequestAuthority
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_types import ToolBlock
    r = CapabilityRegistry()
    p = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice')
    r.initialize(p.handle)
    r.revoke('plugin', 'p')
    executor = AsyncMock(return_value=('ok', {'exit_code': 0}))
    monkeypatch.setattr(tool_execution, '_execute_tool_block_impl', executor)
    authority = RequestAuthority('builtin-isolation', 'alice', 'thread', str(tmp_path),
                                 (OperationGrant('get_workspace'),))
    _, result = await tool_execution.execute_tool_block(
        ToolBlock('get_workspace', ''), owner='alice', session_id='thread', workspace=str(tmp_path),
        request_authority=authority, security_context=ToolRunSecurityContext())
    assert result['exit_code'] == 0
    executor.assert_awaited_once()
    assert r.snapshot().plugins[0].state.value == 'revoked'


def test_superseded_source_capture_cannot_overwrite_newer_snapshot(manager, monkeypatch):
    r = refreshed_registry(manager)
    capture = manager.capability_catalog_snapshot()
    entered, release = threading.Event(), threading.Event()
    def source():
        if threading.current_thread() is threading.main_thread():
            return capture
        entered.set()
        assert release.wait(4)
        return capture
    monkeypatch.setattr(manager, 'capability_catalog_snapshot', source)
    errors = []
    def refresh():
        try:
            r.refresh()
        except PluginStateError as e:
            errors.append(e)
    worker = threading.Thread(target=refresh)
    worker.start()
    try:
        assert entered.wait(2)
        r.revoke('mcp', 'personal')
        newer = r.refresh()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and len(errors) == 1
    assert r.snapshot() == newer


def test_registration_schema_copy_runs_without_catalog_lock_and_revocation_wins():
    from collections import UserDict
    r = CapabilityRegistry()
    handle = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice').handle
    entered, release = threading.Event(), threading.Event()
    class HeldSchema(UserDict):
        def items(self):
            entered.set()
            assert release.wait(4)
            return super().items()
    errors = []
    def register():
        try:
            r.register_tool(handle, 't', HeldSchema({'type': 'object'}))
        except PluginStateError as e:
            errors.append(e)
    worker = threading.Thread(target=register)
    worker.start()
    try:
        assert entered.wait(2)
        r.revoke('plugin', 'p')
        assert r.get('read_file').lifecycle_state == 'active'
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and len(errors) == 1
    assert r.get('plugin__p__t') is None


def test_optional_malformed_initial_discovery_cannot_prevent_builtin_construction(manager):
    manager._tools['personal'][0]['name'] = '../malicious'
    r = CapabilityRegistry(manager)
    before = r.snapshot()
    assert r.get('read_file').origin == 'builtin'
    after = r.refresh()
    assert after.catalog == before.catalog
    assert after.rejections[0].reason == 'invalid-identity'
