"""Immutable capability metadata. Execution authority stays in Gate08.

Schemas describe existing tool contracts, not grants. Backend bindings are inert
snapshots; the runtime resolver must still resolve and validate every operation.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Any, Mapping

from src.tool_capabilities import ResultIntegrity, ToolEffect

INVOKER_REFERENCE = "src.tool_execution.execute_tool_block"
BACKEND_RESOLVER_REFERENCE = "src.agent_runtime.remote_resources.resolve_backend"
_ORIGINS = frozenset({"builtin", "mcp", "integration", "plugin"})
_STATES = frozenset({"active", "unavailable", "revoked"})
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}\Z", re.ASCII)
_SHA256 = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)


def validate_token(value: str) -> None:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value) or "__" in value:
        raise ValueError("Expected an exact identifier without namespace delimiters")


@dataclass(frozen=True)
class PluginIdentity:
    """Stable host-asserted artifact identity, independent of display origin.

    The host must hash all executable artifacts and dependencies. Presentation
    names, owner and version are deliberately outside the artifact manifest.
    This validates metadata; it does not attest to code provenance or enroll it.
    """

    source_id: str
    artifact_digest: str

    def __post_init__(self) -> None:
        validate_token(self.source_id)
        object.__setattr__(self, "source_id", self.source_id.lower())
        if not isinstance(self.artifact_digest, str) or not _SHA256.fullmatch(self.artifact_digest):
            raise ValueError("Artifact digest must be exact lowercase SHA256")

    @classmethod
    def from_manifest(cls, source_id: str, manifest: Mapping[str, str]) -> PluginIdentity:
        validate_token(source_id)
        if not isinstance(manifest, Mapping) or not manifest:
            raise ValueError("A nonempty executable artifact manifest is required")
        artifacts = dict(manifest)
        for path, digest in artifacts.items():
            if (not isinstance(path, str) or not path or "\\" in path
                    or any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in path)
                    or any(p in {"", ".", ".."} for p in path.split("/"))):
                raise ValueError("Artifact paths must be exact relative POSIX paths")
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                raise ValueError("Artifact hashes must be exact lowercase SHA256")
        content = canonical_json({"format": "odysseus-plugin-artifacts-v1", "artifacts": artifacts})
        return cls(source_id, hashlib.sha256(content.encode("utf-8")).hexdigest())


def freeze_json(value: Any, _parents: frozenset[int] = frozenset()) -> Any:
    """Copy JSON values into read-only containers; reject cycles and non-JSON."""
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Nonfinite JSON number")
        return value
    if id(value) in _parents:
        raise ValueError("Cyclic JSON contract")
    parents = _parents | {id(value)}
    if isinstance(value, Mapping):
        if any(type(k) is not str for k in value):
            raise ValueError("JSON object keys must be strings")
        return MappingProxyType({k: freeze_json(v, parents) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(v, parents) for v in value)
    raise ValueError("Contract must contain only JSON values")


def thaw_json(value: Any) -> Any:
    """Return detached, JSON-serializable containers."""
    if isinstance(value, Mapping):
        return {k: thaw_json(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(v) for v in value]
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(thaw_json(value), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


@dataclass(frozen=True)
class CapabilityDescriptor:
    tool_id: str
    origin: str
    source_id: str
    schema: Mapping[str, Any]
    effects: frozenset[str]
    result_integrity: str
    known: bool
    version: str = "1"
    schema_profile: str = "native-function"
    source: str = "src.tool_schemas.FUNCTION_TOOL_SCHEMAS"
    owner: str | None = None
    lifecycle_registry_id: str | None = None
    lifecycle_generation: int = 0
    lifecycle_state: str = "active"
    admission_requirements: frozenset[str] = frozenset({"gate08"})
    resource_requirements: frozenset[str] = frozenset({"runtime-resolution"})
    backend_binding: Mapping[str, Any] | None = None
    invoker_reference: str = INVOKER_REFERENCE
    backend_resolver_reference: str = BACKEND_RESOLVER_REFERENCE
    source_artifact_digest: str | None = None
    descriptor_id: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.origin not in _ORIGINS or self.lifecycle_state not in _STATES:
            raise ValueError("Invalid origin or lifecycle state")
        validate_token(self.source_id)
        if self.source_artifact_digest is not None:
            PluginIdentity(self.source_id, self.source_artifact_digest)
            if self.origin not in {"plugin", "integration"} or self.source_id != self.source_id.lower():
                raise ValueError("Artifact identity requires a canonical extension source")
        if self.origin == "builtin":
            validate_token(self.tool_id)
            if self.source_id != "odysseus":
                raise ValueError("Builtin source identity is reserved")
        else:
            parts = self.tool_id.split("__") if isinstance(self.tool_id, str) else []
            if len(parts) != 3 or parts[:2] != [self.origin, self.source_id]:
                raise ValueError("Tool name must bind exact origin and source namespace")
            validate_token(parts[2])
        if not isinstance(self.schema, Mapping):
            raise ValueError("Schema must be a JSON object")
        schema = freeze_json(self.schema)
        # Native and MCP owners use JSON Schema objects. Tools without native
        # schemas are represented explicitly by schema_profile='legacy-tool-block'.
        if schema and schema.get("type", "object") != "object":
            raise ValueError("Tool parameter schema must describe an object")
        if "properties" in schema and not isinstance(schema["properties"], Mapping):
            raise ValueError("Schema properties must be an object")
        if "required" in schema and (
            not isinstance(schema["required"], tuple)
            or any(type(k) is not str for k in schema["required"])
        ):
            raise ValueError("Schema required must be an array of strings")
        object.__setattr__(self, "schema", schema)
        for name in ("effects", "admission_requirements", "resource_requirements"):
            values = getattr(self, name)
            if not isinstance(values, (set, frozenset, tuple, list)):
                raise ValueError(f"{name} must be a collection of strings")
            if any(not isinstance(v, str) or not v or any(ord(c) < 32 for c in v) for v in values):
                raise ValueError(f"Invalid {name}")
            object.__setattr__(self, name, frozenset(values))
        if not self.effects <= {e.value for e in ToolEffect}:
            raise ValueError("Unknown tool effect")
        if self.result_integrity not in {v.value for v in ResultIntegrity} or type(self.known) is not bool:
            raise ValueError("Invalid trusted classification")
        if type(self.lifecycle_generation) is not int or self.lifecycle_generation < 0:
            raise ValueError("Invalid lifecycle generation")
        if self.lifecycle_registry_id is not None and (
            not isinstance(self.lifecycle_registry_id, str)
            or not re.fullmatch(r"[a-f0-9]{32}", self.lifecycle_registry_id)
        ):
            raise ValueError("Invalid lifecycle registry identity")
        for name in ("version", "schema_profile", "source"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be nonempty")
        if self.owner is not None and (not isinstance(self.owner, str) or not self.owner.strip()):
            raise ValueError("Owner must be nonempty or absent")
        if "gate08" not in self.admission_requirements:
            raise ValueError("Gate08 admission is mandatory")
        if (self.invoker_reference != INVOKER_REFERENCE
                or self.backend_resolver_reference != BACKEND_RESOLVER_REFERENCE):
            raise ValueError("Execution references must name canonical runtime owners")
        if self.backend_binding is not None:
            if not isinstance(self.backend_binding, Mapping):
                raise ValueError("Backend binding must be metadata")
            object.__setattr__(self, "backend_binding", freeze_json(self.backend_binding))
        # Include the content ID in equality so JSON booleans, integers and
        # floating-point numbers cannot compare equal as distinct contracts.
        content = canonical_json(self._content())
        object.__setattr__(self, "descriptor_id", hashlib.sha256(content.encode("utf-8")).hexdigest())

    def _content(self) -> dict[str, Any]:
        return {f.name: sorted(getattr(self, f.name)) if isinstance(getattr(self, f.name), frozenset)
                else thaw_json(getattr(self, f.name)) for f in fields(self) if f.init}

    def to_dict(self) -> dict[str, Any]:
        return {"descriptor_id": self.descriptor_id, **self._content()}
