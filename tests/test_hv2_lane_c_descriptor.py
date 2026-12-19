"""Contract identity and admission regressions for the canonical descriptor."""
from dataclasses import FrozenInstanceError, replace

import pytest

from src.agent_runtime.capability_descriptor import CapabilityDescriptor
from src.agent_runtime.capability_registry import CapabilityRegistry
from src.tool_capabilities import capabilities_for_tool


def descriptor(**changes):
    baseline = dict(tool_id="read_file", origin="builtin", source_id="odysseus",
                    schema={"type": "object", "properties": {"path": {"type": "string"}}},
                    effects=frozenset({"read_workspace"}), result_integrity="workspace_untrusted", known=True)
    return CapabilityDescriptor(**{**baseline, **changes})


@pytest.mark.parametrize("change", [
    {"schema": {"type": "object", "properties": {"path": {"type": "integer"}}}},
    {"effects": {"execute_code"}},
    {"version": "2"}, {"owner": "alice"}, {"lifecycle_generation": 2},
    {"lifecycle_registry_id": "a" * 32},
    {"lifecycle_state": "unavailable"}, {"known": False}, {"result_integrity": "external_untrusted"},
    {"admission_requirements": {"gate08", "exact-approval"}},
    {"resource_requirements": {"workspace"}}, {"schema_profile": "legacy-tool-block"},
    {"source": "other-version"}, {"backend_binding": {"incarnation": "new"}},
    {"tool_id": "write_file"},
    {"tool_id": "plugin__p__read_file", "source_id": "p", "origin": "plugin"},
])
def test_each_contract_change_invalidates_identity_independently(change):
    assert descriptor().descriptor_id != descriptor(**change).descriptor_id
    assert len(descriptor().descriptor_id) == 64


def test_canonical_map_and_set_order_is_irrelevant_but_array_order_matters():
    a = descriptor(schema={"required": ["a", "b"], "properties": {"a": {}, "b": {}}},
                   effects={"read_workspace", "read_private"})
    b = descriptor(schema={"properties": {"b": {}, "a": {}}, "required": ["a", "b"]},
                   effects={"read_private", "read_workspace"})
    assert a.descriptor_id == b.descriptor_id
    assert a.descriptor_id != replace(b, schema={"required": ["b", "a"], "properties": {"a": {}, "b": {}}}).descriptor_id


def test_input_and_all_export_levels_are_detached_and_internal_levels_immutable():
    schema = {"properties": {"path": {"enum": ["a", "b"]}}}
    d = descriptor(schema=schema)
    identity = d.descriptor_id
    schema["properties"]["path"]["enum"].append("c")
    exported = d.to_dict()
    exported["schema"]["properties"]["path"]["enum"].append("d")
    assert d.schema["properties"]["path"]["enum"] == ("a", "b")
    assert d.descriptor_id == identity
    with pytest.raises(TypeError):
        d.schema["properties"]["path"]["new"] = True
    with pytest.raises(FrozenInstanceError):
        d.owner = "mallory"


@pytest.mark.parametrize("schema", [None, [], {"type": "array"}, {"properties": []},
                                     {"required": "path"}, {"required": [2]}, {"x": float("nan")},
                                     {"x": {1: "key"}}, {"x": object()}])
def test_malformed_schema_rejected(schema):
    with pytest.raises(ValueError):
        descriptor(schema=schema)


def test_cyclic_schema_rejected():
    schema = {}
    schema["recursive"] = schema
    with pytest.raises(ValueError, match="Cyclic"):
        descriptor(schema=schema)


@pytest.mark.parametrize("tool_id", ["../passwd", "shell alias", "a/b", "a\\b", "x\x00", "x\n", "x\x7f", "ｒead_file", "a:b", "mcp__email__read_email", "plugin__p__read_file", ""])
def test_malicious_builtin_alias_rejected(tool_id):
    with pytest.raises(ValueError):
        descriptor(tool_id=tool_id)


@pytest.mark.parametrize("changes", [{"origin": "evil"}, {"source_id": "foreign"},
                                        {"effects": {"execute"}}, {"known": "true"},
                                        {"lifecycle_generation": True}, {"admission_requirements": set()},
                                        {"invoker_reference": "plugin.invoke"}])
def test_malformed_descriptor_metadata_rejected(changes):
    with pytest.raises(ValueError):
        descriptor(**changes)


def test_no_effect_declaration_or_alias_execution_path_at_registration():
    reg = CapabilityRegistry()
    handle = reg.register_plugin("p", manifest={'producer.py': 'a' * 64}, owner="alice").handle
    d = reg.register_tool(handle, "read_file", {"type": "object"})
    trusted = capabilities_for_tool(d.tool_id)
    assert not d.known
    assert d.effects == frozenset(e.value for e in trusted.effects)
    assert d.result_integrity == trusted.result_integrity.value
    assert "execute_code" in d.effects and "destructive" in d.effects
    with pytest.raises(TypeError):
        reg.register_tool(handle, "other", {}, effects={"read_workspace"})
    with pytest.raises(TypeError):
        reg.register_tool(handle, "other", {}, alias_of="read_file")
