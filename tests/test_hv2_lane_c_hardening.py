"""Overnight C-W1/C-W2/C-W3 regressions; no live producers or enrollment."""
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.agent_runtime.capability_descriptor import PluginIdentity, canonical_json
from src.agent_runtime.capability_registry import CapabilityRegistry, PluginState, PluginStateError

MANIFEST = {'producer.py': 'a' * 64, 'dependencies/lock': 'b' * 64}
OTHER = {'producer.py': 'c' * 64}
CONTROL_DEL_AND_C1_CODEPOINTS = list(range(0x7F, 0xA0))


def register(registry, source='p', origin='plugin', manifest=MANIFEST, **kwargs):
    return registry.register_plugin(source, origin=origin, owner='alice', manifest=manifest, **kwargs)


def test_artifact_identity_is_stable_across_case_origin_and_manifest_order():
    one = PluginIdentity.from_manifest('Plugin', MANIFEST)
    two = PluginIdentity.from_manifest('plugin', dict(reversed(list(MANIFEST.items()))))
    assert one == two and one.source_id == 'plugin'
    expected = json.dumps({'format': 'odysseus-plugin-artifacts-v1', 'artifacts': MANIFEST},
                          sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    assert one.artifact_digest == hashlib.sha256(expected.encode()).hexdigest()
    assert PluginIdentity.from_manifest('plugin', OTHER).artifact_digest != one.artifact_digest
    with pytest.raises(FrozenInstanceError):
        one.source_id = 'alias'


@pytest.mark.parametrize('manifest', [None, {}, {'p.py': 'A' * 64}, {'p.py': 'a' * 63},
    {'p.py': 7}, {'../p.py': 'a' * 64}, {'/p.py': 'a' * 64}, {'a//p.py': 'a' * 64},
    {'a/./p.py': 'a' * 64}, {'a\\p.py': 'a' * 64}, {'p\n.py': 'a' * 64},
    {'p\x7f.py': 'a' * 64}, {'p\x80.py': 'a' * 64}, {'p\x9f.py': 'a' * 64}])
def test_missing_or_malformed_source_manifest_fails_before_mutation(manifest):
    r = CapabilityRegistry()
    before = r.snapshot()
    with pytest.raises(ValueError):
        register(r, manifest=manifest)
    assert r.snapshot() == before


@pytest.mark.parametrize('codepoint', CONTROL_DEL_AND_C1_CODEPOINTS)
def test_del_and_c1_control_characters_rejected_in_manifest_paths(codepoint):
    char = chr(codepoint)
    manifest = {f'pkg/{char}tool.py': 'a' * 64}
    with pytest.raises(ValueError, match="Artifact paths must be exact relative POSIX paths"):
        PluginIdentity.from_manifest('plugin_a', manifest)
    r = CapabilityRegistry()
    before = r.snapshot()
    with pytest.raises(ValueError, match="Artifact paths must be exact relative POSIX paths"):
        register(r, manifest=manifest)
    assert r.snapshot() == before
    assert r.snapshot().generation == before.generation
    assert r.snapshot().plugins == before.plugins


@pytest.mark.parametrize('codepoint', [0x7F, 0x80, 0x85, 0x90, 0x9F])
def test_del_and_c1_control_characters_rejected_in_manifest_digests_and_source(codepoint):
    char = chr(codepoint)
    bad_digest_manifest = {'tool.py': f'{char}' + 'a' * 63}
    with pytest.raises(ValueError, match="Artifact hashes must be exact lowercase SHA256"):
        PluginIdentity.from_manifest('plugin_a', bad_digest_manifest)
    r = CapabilityRegistry()
    before = r.snapshot()
    with pytest.raises(ValueError, match="Artifact hashes must be exact lowercase SHA256"):
        register(r, manifest=bad_digest_manifest)
    assert r.snapshot() == before
    assert r.snapshot().generation == before.generation

    bad_source = f'p{char}plug'
    with pytest.raises(ValueError, match="Expected an exact identifier without namespace delimiters"):
        PluginIdentity.from_manifest(bad_source, MANIFEST)
    with pytest.raises(ValueError, match="Expected an exact identifier without namespace delimiters"):
        register(r, source=bad_source, manifest=MANIFEST)
    assert r.snapshot() == before
    assert r.snapshot().generation == before.generation


@pytest.mark.parametrize('path', [
    'tool.py',
    'pkg/tool.py',
    'pkg/sub_dir/tool.py',
    'pkg dir/file name.py',
    'backup~.py',
    'pkg/\xa0tool.py',
    'src/mod_ä.py',
    'pkg/ツール.py',
])
def test_valid_manifest_boundary_and_relative_paths_preserved(path):
    manifest = {path: 'a' * 64}
    identity = PluginIdentity.from_manifest('Plugin_Valid', manifest)
    assert identity.source_id == 'plugin_valid'
    expected_content = canonical_json({'format': 'odysseus-plugin-artifacts-v1', 'artifacts': manifest})
    assert identity.artifact_digest == hashlib.sha256(expected_content.encode('utf-8')).hexdigest()

    r = CapabilityRegistry()
    before = r.snapshot()
    record = register(r, source='Plugin_Valid', manifest=manifest)
    assert record.handle.source_id == 'plugin_valid'
    assert record.handle.artifact_digest == identity.artifact_digest
    assert r.snapshot().generation == before.generation + 1
    assert len(r.snapshot().plugins) == len(before.plugins) + 1


@pytest.mark.parametrize('origin,source,manifest', [
    ('plugin', 'P', MANIFEST), ('integration', 'p', MANIFEST),
    ('plugin', 'p_', MANIFEST), ('integration', 'p-v2', MANIFEST),
    ('plugin', 'p', OTHER),
])
def test_case_origin_alias_and_changed_artifact_cannot_bypass_local_revocation(origin, source, manifest):
    r = CapabilityRegistry()
    p = register(r)
    d = r.register_tool(p.handle, 't', {})
    r.initialize(p.handle)
    rv = r.revoke('integration', 'P')
    assert r.snapshot().plugins[0].state == PluginState.REVOKED
    assert r.get(d.tool_id).lifecycle_state == 'revoked'
    before = r.snapshot()
    with pytest.raises(PluginStateError):
        r.register_plugin(source, origin=origin, owner='bob', version='2', manifest=manifest)
    assert r.snapshot() == before
    assert r.revoke('plugin', 'p') == rv
    assert rv.artifact_digests == (p.handle.artifact_digest,)
    assert rv.durability == 'process-local'
    assert rv.identity_domain == 'extension'


def test_live_aliases_are_revoked_together_while_unrelated_artifacts_remain_available():
    r = CapabilityRegistry()
    p, alias, other = register(r), register(r, 'alias', 'integration'), register(r, 'other', manifest=OTHER)
    for record in (p, alias, other):
        r.register_tool(record.handle, 't', {})
        r.initialize(record.handle)
    rv = r.revoke('plugin', 'p')
    assert rv.source_ids == ('alias', 'p')
    assert r.get('plugin__p__t').lifecycle_state == 'revoked'
    assert r.get('integration__alias__t').lifecycle_state == 'revoked'
    assert r.get('plugin__other__t').lifecycle_state == 'active'
    assert len(r.snapshot().revocations) == 1
    with pytest.raises(PluginStateError):
        r.initialize(alias.handle, reconnect=True)
    assert r.refresh().catalog['integration__alias__t'].lifecycle_state == 'revoked'


def test_duplicate_canonical_source_across_presentation_origins_is_refused():
    r = CapabilityRegistry()
    p = register(r, 'P')
    assert p.handle.source_id == 'p'
    with pytest.raises(PluginStateError):
        register(r, 'p', 'integration', manifest=OTHER)


def test_artifact_identity_binds_handle_and_descriptor_and_old_generation_fails():
    r = CapabilityRegistry()
    p = register(r)
    d = r.register_tool(p.handle, 't', {})
    assert d.source_artifact_digest == p.handle.artifact_digest
    with pytest.raises(PluginStateError):
        r.initialize(replace(p.handle, artifact_digest='c' * 64))
    with pytest.raises(PluginStateError):
        r.initialize(replace(p.handle, generation=True))
    r.teardown(p.handle)
    q = register(r, manifest=OTHER, version='2')
    replacement = r.register_tool(q.handle, 't', {})
    assert d.descriptor_id != replacement.descriptor_id
    assert q.handle.generation > p.handle.generation
    with pytest.raises(PluginStateError):
        r.initialize(p.handle)


def test_fresh_facade_and_active_lifecycle_never_assert_verified_enrollment_or_durability():
    one, two = CapabilityRegistry(), CapabilityRegistry()
    old = register(one)
    one.revoke('plugin', 'p')
    current = register(two)
    active = two.initialize(current.handle)
    assert active.state == PluginState.ACTIVE  # lifecycle metadata only
    assert active.producer_enrollment == 'disabled-unverified'
    assert two.snapshot().optional_producer_enrollment == 'disabled-unverified'
    assert two.snapshot().to_dict()['plugins'][0]['producer_enrollment'] == 'disabled-unverified'
    assert one.snapshot().to_dict()['revocations'][0]['durability'] == 'process-local'
    with pytest.raises(PluginStateError):
        two.initialize(old.handle)


@pytest.mark.parametrize('failure', [False, True])
def test_alias_revocation_during_blocked_initialization_fences_success_and_failure(failure):
    r = CapabilityRegistry()
    p, alias = register(r), register(r, 'alias', 'integration')
    entered, release = threading.Event(), threading.Event()
    outcomes = []
    def callback():
        entered.set()
        assert release.wait(4)
        if failure:
            raise RuntimeError('controlled')
    def run():
        try:
            r.initialize(alias.handle, callback)
        except PluginStateError as error:
            outcomes.append(error)
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(2)
        r.revoke('plugin', p.handle.source_id)
        before = r.snapshot()
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive() and len(outcomes) == 1
    assert r.snapshot() == before
    assert all(p.state == PluginState.REVOKED for p in before.plugins)


@pytest.fixture
def manager(monkeypatch):
    from src import mcp_manager
    mgr = mcp_manager.McpManager()
    mgr._tools['srv'] = [{'name': 'good', 'input_schema': {'type': 'object'}}]
    mgr._connections['srv'] = {'name': 'Server', 'status': 'connected'}
    mgr._sessions['srv'] = object()
    mgr._resource_endpoints['srv'] = ('stdio:srv',)
    mgr._resource_owners['srv'] = 'alice'
    mgr._register_resource_connection('srv', mgr._sessions['srv'])
    # Default snapshot path uses the real configuration API with an inert DB.
    database = Mock()
    database.query.return_value.all.return_value = []
    monkeypatch.setattr(mcp_manager, 'SessionLocal', lambda: database)
    mgr.test_database = database
    return mgr


@pytest.mark.parametrize('bad', ['get.weather', 'a__b', '../tool', 'p\n', 'а', None, 7])
def test_mixed_mcp_names_are_contained_without_normalization(manager, bad):
    manager._tools['srv'].append({'name': bad, 'input_schema': {}})
    manager._tools['unrelated'] = [{'name': 'valid', 'input_schema': {}}]
    manager._tools['bad.server'] = [{'name': 'valid', 'input_schema': {}}]
    r = CapabilityRegistry(manager)
    snap = r.refresh()
    assert snap.catalog['mcp__srv__good'].lifecycle_state == 'active'
    assert 'mcp__unrelated__valid' in snap.catalog
    assert snap.catalog['read_file'].origin == 'builtin'
    assert len(snap.rejections) >= 2
    assert not any(d.source_id == 'bad.server' for d in snap.descriptors)
    assert not any(d.tool_id == 'mcp__srv__get_weather' for d in snap.descriptors)
    assert r.refresh() == snap
    exported = snap.to_dict()
    exported['rejections'][0]['reason'] = 'changed'
    assert snap.rejections[0].reason != 'changed'


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('duplicate_schema', [{}, {'required': 'invalid'}])
def test_all_duplicate_identity_occurrences_excluded_regardless_order(manager, reverse, duplicate_schema):
    manager._tools['srv'].append({'name': 'good', 'input_schema': duplicate_schema})
    if reverse:
        manager._tools['srv'].reverse()
    manager._tools['srv'].append({'name': 'healthy', 'input_schema': {}})
    snap = CapabilityRegistry(manager).refresh()
    assert 'mcp__srv__good' not in snap.catalog
    assert 'mcp__srv__healthy' in snap.catalog
    assert sum(r.reason == 'duplicate-identity' for r in snap.rejections) == 2


def test_bad_schema_and_missing_name_do_not_discard_healthy_metadata(manager):
    manager._tools['srv'] += [{'input_schema': {}}, {'name': 'bad', 'input_schema': {'required': 'bad'}}]
    manager._tools['broken'] = None
    snap = CapabilityRegistry(manager).refresh()
    assert snap.catalog['mcp__srv__good'].lifecycle_state == 'active'
    assert 'mcp__srv__bad' not in snap.catalog
    assert {'capture-failed', 'invalid-source', 'invalid-contract'} <= {r.reason for r in snap.rejections}


def test_previously_valid_tool_is_removed_when_its_new_contract_is_invalid(manager):
    r = CapabilityRegistry(manager)
    old = r.refresh()
    manager._tools['srv'][0]['input_schema'] = {'required': 'invalid'}
    new = r.refresh()
    assert 'mcp__srv__good' not in new.catalog
    assert old.catalog['mcp__srv__good'].lifecycle_state == 'active'
    assert new.catalog['read_file'] == old.catalog['read_file']


def test_explicit_effective_disabled_configuration_changes_snapshot_without_discovery_change(manager):
    r = CapabilityRegistry(manager)
    enabled = r.refresh(disabled_map={})
    effective = {'srv': {'good'}}
    disabled = r.refresh(disabled_map=effective)
    assert disabled.catalog['mcp__srv__good'].lifecycle_state == 'unavailable'
    assert enabled.catalog['mcp__srv__good'].lifecycle_state == 'active'
    assert disabled.mcp_inventory_generation == enabled.mcp_inventory_generation
    assert disabled.generation > enabled.generation
    assert disabled.mcp_configuration_id != enabled.mcp_configuration_id
    assert disabled.catalog['mcp__srv__good'].descriptor_id != enabled.catalog['mcp__srv__good'].descriptor_id
    assert r.refresh(disabled_map=effective) == disabled
    effective['srv'].clear()
    assert r.refresh(disabled_map=effective).catalog['mcp__srv__good'].lifecycle_state == 'active'
    # A configuration-only change for an undiscovered name still invalidates.
    before = r.snapshot()
    assert r.refresh(disabled_map={'srv': {'future'}}).generation > before.generation
    assert manager.get_all_tools()[0]['is_disabled'] is False  # discovery API unchanged
    assert manager.get_all_tools({'srv': {'good'}})[0]['is_disabled'] is True


def test_default_snapshot_reads_persisted_disabled_config_and_detects_updates(manager):
    database = manager.test_database
    server = SimpleNamespace(id='srv', is_enabled=True, disabled_tools='["good"]')
    database.query.return_value.all.return_value = [server]
    capture = manager.capability_catalog_snapshot()
    assert capture['tools'][0]['is_disabled'] is True
    assert database.close.called
    r = CapabilityRegistry(manager)
    disabled = r.refresh()
    assert disabled.catalog['mcp__srv__good'].lifecycle_state == 'unavailable'
    server.disabled_tools = '[]'
    enabled = r.refresh()
    assert enabled.catalog['mcp__srv__good'].lifecycle_state == 'active'
    assert enabled.generation > disabled.generation
    assert enabled.mcp_inventory_generation == disabled.mcp_inventory_generation
    server.disabled_tools = '{"broken": true}'
    with pytest.raises(ValueError):
        r.refresh()
    assert r.snapshot() == enabled  # failed capture is not a new current-state proof


def test_catalog_capture_does_not_change_execution_or_discovery_inputs(manager):
    before = manager.get_all_tools()
    manager.capability_catalog_snapshot(disabled_map={'srv': {'good'}})
    assert manager.get_all_tools() == before
    assert 'evolving_memory_recall' not in CapabilityRegistry().snapshot().catalog
    assert 'evolving_memory_correct' not in CapabilityRegistry().snapshot().catalog
