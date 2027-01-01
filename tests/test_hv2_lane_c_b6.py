"""Independent B6 metadata, version and MCP configuration contracts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src import mcp_manager
from src.agent_runtime.capability_registry import (
    CapabilityCollisionError,
    CapabilityRegistry,
    PluginState,
    PluginStateError,
)
from src.model_capabilities import (
    CAP_TOOL_CALL,
    CAP_VISION,
    FAMILY_CHAT,
    SOURCE_PROVIDER_READER,
    CapabilityAssertion,
    CapabilityQuery,
    ModelCapability,
)
from src.model_capability_readers.base import ModelCapabilityRecord


V1 = {"main.py": "a" * 64, "pkg/support.py": "b" * 64}
V2 = {**V1, "pkg/support.py": "c" * 64}


def register(registry, source="test_source", *, version="1", manifest=V1, origin="plugin"):
    return registry.register_plugin(source, owner="alice", version=version, manifest=manifest, origin=origin)


def get_current(registry, snapshot, descriptor):
    return registry.get_current(descriptor.tool_id, registry_id=snapshot.registry_id,
                                generation=snapshot.generation, descriptor_id=descriptor.descriptor_id)


def test_version_binding_is_exact_and_conflicts_are_atomic_across_teardown():
    registry = CapabilityRegistry()
    first = register(registry, "Test_Source")
    registry.teardown(first.handle)
    before = registry.snapshot()
    with pytest.raises(CapabilityCollisionError, match="Version already bound"):
        register(registry, origin="integration", manifest=V2)
    assert registry.snapshot() == before

    reloaded = register(registry, manifest=dict(reversed(tuple(V1.items()))))
    assert reloaded.handle.artifact_digest == first.handle.artifact_digest
    assert reloaded.handle.generation > first.handle.generation
    before = registry.snapshot()
    with pytest.raises(PluginStateError, match="Identity already registered"):
        register(registry, version="2", manifest=V2)
    assert registry.snapshot() == before

    registry.teardown(reloaded.handle)
    second = register(registry, version="2", manifest=V2)
    descriptor = registry.register_tool(second.handle, "lookup", {"type": "object"})
    assert descriptor.version == "2"
    assert descriptor.source_artifact_digest == second.handle.artifact_digest
    assert [(v.source_id, v.version, v.artifact_digest) for v in registry.snapshot().plugin_versions] == [
        ("test_source", "1", first.handle.artifact_digest),
        ("test_source", "2", second.handle.artifact_digest),
    ]


def test_concurrent_conflicting_versions_publish_only_the_winning_artifact():
    registry = CapabilityRegistry()
    gate = Barrier(2)

    def contender(manifest):
        gate.wait(timeout=5)
        try:
            return register(registry, manifest=manifest)
        except PluginStateError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [record for record in pool.map(contender, (V1, V2)) if record is not None]
    assert len(winners) == 1
    snapshot = registry.snapshot()
    assert snapshot.plugins == tuple(winners)
    assert len(snapshot.plugin_versions) == 1
    assert snapshot.plugin_versions[0].artifact_digest == winners[0].handle.artifact_digest


def test_revoke_covers_old_exact_artifacts_and_preserves_earlier_tombstones():
    registry = CapabilityRegistry()
    first = register(registry)
    registry.teardown(first.handle)
    second = register(registry, version="2", manifest=V2)
    old_alias = register(registry, "old_alias", origin="integration")
    old_tool = registry.register_tool(old_alias.handle, "lookup", {})
    first_revocation = registry.revoke("integration", "old_alias")
    assert registry.get(old_tool.tool_id).lifecycle_generation == first_revocation.generation
    new_alias = register(registry, "new_alias", manifest=V2)
    new_tool = registry.register_tool(new_alias.handle, "lookup", {})
    registry.initialize(new_alias.handle)
    independent = register(registry, "independent", manifest={"elsewhere.py": "d" * 64})

    revocation = registry.revoke("plugin", "test_source")
    assert set(revocation.artifact_digests) == {first.handle.artifact_digest, second.handle.artifact_digest}
    assert revocation.source_ids == ("new_alias", "test_source")
    assert registry.revoke("plugin", "OLD_ALIAS") == first_revocation
    assert registry.get(old_tool.tool_id).lifecycle_generation == first_revocation.generation
    assert registry.get(new_tool.tool_id).lifecycle_generation == revocation.generation
    assert registry.initialize(independent.handle).state is PluginState.ACTIVE
    before = registry.snapshot()
    for artifacts in (V1, V2):
        with pytest.raises(PluginStateError, match="Revoked identity"):
            register(registry, "replacement", version="9", manifest=artifacts)
    assert registry.refresh() == before


def test_descriptor_currentness_pins_registry_generation_and_exact_json_contract():
    registry = CapabilityRegistry()
    record = register(registry)
    descriptor = registry.register_tool(record.handle, "lookup", {"properties": {"value": {"const": True}}})
    snapshot = registry.snapshot()
    with pytest.raises(CapabilityCollisionError):
        registry.register_tool(record.handle, "lookup", {"properties": {"value": {"const": 1}}})
    assert registry.snapshot() == snapshot
    assert get_current(registry, snapshot, descriptor) is descriptor
    assert get_current(CapabilityRegistry(), snapshot, descriptor) is None
    assert get_current(registry, snapshot, replace(descriptor, version="wrong")) is None
    assert registry.get_current(descriptor.tool_id, registry_id=snapshot.registry_id,
                                generation=str(snapshot.generation), descriptor_id=descriptor.descriptor_id) is None
    assert registry.get("LOOKUP") is None
    assert registry.get([]) is None

    registry.initialize(record.handle)
    assert get_current(registry, snapshot, descriptor) is None
    active = registry.snapshot()
    active_descriptor = active.catalog[descriptor.tool_id]
    assert get_current(registry, active, active_descriptor).lifecycle_state == "active"
    registry.revoke("plugin", "test_source")
    assert get_current(registry, active, active_descriptor) is None
    assert registry.get(descriptor.tool_id).lifecycle_state == "revoked"
    assert registry.snapshot().optional_producer_enrollment == "disabled-unverified"


def test_falsey_failing_initializer_is_run_and_never_publishes_active():
    class InitializationError(Exception):
        def __bool__(self):
            return False

    class Initializer:
        def __bool__(self):
            return False

        def __call__(self):
            raise InitializationError("private input")

    registry = CapabilityRegistry()
    record = register(registry)
    descriptor = registry.register_tool(record.handle, "lookup", {})
    failed = registry.initialize(record.handle, Initializer())
    assert (failed.state, failed.error_count, failed.last_error) == (PluginState.FAILED, 1, "InitializationError")
    assert registry.get(descriptor.tool_id).lifecycle_state == "unavailable"
    assert "private input" not in str(registry.snapshot().to_dict())


def test_provider_projection_is_inert_immutable_and_queries_exact_capabilities():
    limits = {"window": {"tokens": 500}}
    evidence = {"probe": {"detail": ["supported"]}}
    model = ModelCapabilityRecord(
        vendor="generic_openai", model_id="vendor/chat", stable_model_id="exact/provider/chat",
        capability=ModelCapability.build(family=FAMILY_CHAT, capabilities=[CAP_TOOL_CALL],
                                         limits=limits, source=SOURCE_PROVIDER_READER),
        capability_assertions=(CapabilityAssertion.build(capability=CAP_TOOL_CALL, evidence=evidence),),
        raw={"authorization": "raw-provider-secret"},
    )
    other = replace(model, model_id="vision-name-only", stable_model_id="exact/provider/other",
                    capability=ModelCapability.build(family=FAMILY_CHAT, capabilities=[]),
                    capability_assertions=())
    registry = CapabilityRegistry()
    initial = registry.snapshot()
    catalog = registry.refresh(providers=[other, model])
    assert catalog.generation > initial.generation
    assert catalog.catalog == initial.catalog
    assert registry.refresh(providers=[model, other]) == catalog
    tool_call = CapabilityQuery(surface="native", capabilities_all=(CAP_TOOL_CALL,))
    assert [m["stable_model_id"] for m in catalog.compatible_providers(tool_call)] == [model.stable_model_id]
    assert not catalog.compatible_providers(CapabilityQuery(surface="vision", capabilities_all=(CAP_VISION,)))
    assert registry.get(model.stable_model_id) is None
    limits["window"]["tokens"] = 42
    evidence["probe"]["detail"].append("mutated")
    projected = catalog.providers[model.stable_model_id]
    assert projected["capability"]["limits"]["window"]["tokens"] == 500
    assert projected["capability"]["source"] == SOURCE_PROVIDER_READER
    assert projected["capability_assertions"][0]["evidence"]["probe"]["detail"] == ("supported",)
    assert "raw-provider-secret" not in str(catalog.to_dict())
    with pytest.raises(TypeError):
        projected["capability"]["limits"]["window"]["tokens"] = 2
    catalog.to_dict()["providers"].clear()
    with pytest.raises(CapabilityCollisionError):
        registry.refresh(providers=[model, replace(other, stable_model_id=model.stable_model_id)])
    with pytest.raises(ValueError):
        registry.refresh(providers=[{"model_id": "untyped"}])
    assert registry.refresh() == catalog
    assert not registry.refresh(providers=[]).providers
    assert catalog.providers


def connected_manager():
    manager = mcp_manager.McpManager()
    manager._tools["remote"] = [{"name": "lookup", "input_schema": {"type": "object"}}]
    manager._connections["remote"] = {"name": "Remote", "status": "connected"}
    manager._sessions["remote"] = object()
    manager._resource_endpoints["remote"] = ("stdio:remote",)
    manager._resource_owners["remote"] = "alice"
    manager._register_resource_connection("remote", manager._sessions["remote"])
    return manager


def test_persisted_server_disable_recovers_before_transport_disconnect(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path / 'mcp.db'}"
    engine = create_engine(url)
    mcp_manager.McpServer.__table__.create(engine)
    with Session(engine) as db:
        db.add(mcp_manager.McpServer(id="remote", name="Remote"))
        db.commit()
        assert db.get(mcp_manager.McpServer, "remote").is_enabled is True
    monkeypatch.setattr(mcp_manager, "SessionLocal", lambda: Session(engine))
    try:
        registry = CapabilityRegistry(connected_manager())
        tool_id = "mcp__remote__lookup"
        enabled = registry.refresh()
        first_descriptor = enabled.catalog[tool_id]
        assert first_descriptor.lifecycle_state == "active"

        with Session(engine) as db:
            db.get(mcp_manager.McpServer, "remote").is_enabled = False
            db.commit()
        engine.dispose()
        engine = create_engine(url)
        disabled = registry.refresh()
        assert disabled.catalog[tool_id].lifecycle_state == "unavailable"
        assert disabled.mcp_inventory_generation == enabled.mcp_inventory_generation
        assert disabled.mcp_configuration_id != enabled.mcp_configuration_id
        assert get_current(registry, enabled, first_descriptor) is None
        assert CapabilityRegistry(connected_manager()).refresh().catalog[tool_id].lifecycle_state == "unavailable"

        def unexpected_db():
            pytest.fail("Explicit effective map must bypass persisted capture")

        with monkeypatch.context() as override:
            override.setattr(mcp_manager, "SessionLocal", unexpected_db)
            assert registry.refresh(disabled_map={}).catalog[tool_id].lifecycle_state == "active"
        assert registry.refresh().catalog[tool_id].lifecycle_state == "unavailable"

        with Session(engine) as db:
            server = db.get(mcp_manager.McpServer, "remote")
            server.is_enabled = True
            server.disabled_tools = '{"invalid": true}'
            db.commit()
        before = registry.snapshot()
        with pytest.raises(ValueError, match="Invalid persisted MCP disabled tools"):
            registry.refresh()
        assert registry.snapshot() == before
        with Session(engine) as db:
            db.get(mcp_manager.McpServer, "remote").disabled_tools = '[]'
            db.commit()
        recovered = registry.refresh()
        assert recovered.catalog[tool_id].descriptor_id == first_descriptor.descriptor_id
        assert recovered.mcp_configuration_id == enabled.mcp_configuration_id
        assert get_current(registry, enabled, first_descriptor) is None
        assert recovered.optional_producer_enrollment == "disabled-unverified"
    finally:
        engine.dispose()


@pytest.mark.parametrize("invalid_field,value", [
    ("incarnation", None), ("endpoint_id", ""), ("server_id", "other"), ("contained", True),
    ("external", False), ("owner", None), ("unexpected", "credential"),
])
def test_malformed_mcp_binding_is_excluded_without_exposing_values(invalid_field, value):
    manager = connected_manager()
    capture = manager.capability_catalog_snapshot(disabled_map={})
    row = capture["tools"][0]
    row["backend_binding"][invalid_field] = value
    registry = CapabilityRegistry(SimpleNamespace(capability_catalog_snapshot=lambda: capture))
    snapshot = registry.refresh()
    assert registry.get(row["qualified_name"]) is None
    assert [r.reason for r in snapshot.rejections] == ["invalid-contract"]
    assert "credential" not in str(snapshot.rejections)
    assert "read_file" in snapshot.catalog


def test_mcp_refresh_detects_exact_schema_change_and_rejects_malformed_duplicate():
    manager = connected_manager()
    registry = CapabilityRegistry(manager)
    row = manager._tools["remote"][0]
    row["input_schema"]["properties"] = {"value": {"const": True}}
    previous = registry.refresh(disabled_map={})
    row["input_schema"]["properties"]["value"]["const"] = 1
    changed = registry.refresh(disabled_map={})
    assert changed.generation > previous.generation
    tool_id = "mcp__remote__lookup"
    assert changed.catalog[tool_id].descriptor_id != previous.catalog[tool_id].descriptor_id
    assert get_current(registry, previous, previous.catalog[tool_id]) is None

    capture = manager.capability_catalog_snapshot(disabled_map={})
    capture["tools"].append({**capture["tools"][0], "qualified_name": "mcp__other__lookup"})
    registry = CapabilityRegistry(SimpleNamespace(capability_catalog_snapshot=lambda: capture))
    assert [r.reason for r in registry.refresh().rejections] == ["duplicate-identity", "duplicate-identity"]
    assert registry.get(tool_id) is None
    before = registry.snapshot()
    capture["rejections"] = {"malformed": "envelope"}
    with pytest.raises(ValueError, match="Invalid MCP capture envelope"):
        registry.refresh()
    assert registry.snapshot() == before
