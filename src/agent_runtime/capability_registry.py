"""Canonical catalog facade and optional lifecycle metadata, dormant by default.

Existing schema, classification and MCP owners remain the sources of truth.
This object cannot invoke tools, issue grants, validate approvals or authorize
execution. Only trusted host orchestration may mutate it. It is not an
in-process sandbox for arbitrary Python plugins.
"""
from __future__ import annotations

import asyncio
import inspect
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any, Callable, Mapping

from src.agent_runtime.capability_descriptor import (
    CapabilityDescriptor, PluginIdentity, canonical_json, freeze_json, thaw_json, validate_token,
)
from src.agent_runtime.resources import ExternalResource, backend_from_dict
from src.model_capabilities import CapabilityQuery, ModelCapability
from src.model_capability_readers.base import ModelCapabilityRecord
from src.tool_capabilities import TOOL_CAPABILITIES, capabilities_for_tool
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.tool_types import TOOL_TAGS


class CapabilityCollisionError(ValueError):
    """A catalog identity conflicts with another contract or inventory entry."""


class PluginStateError(RuntimeError):
    """Invalid, stale or revoked lifecycle operation."""


class PluginState(str, Enum):
    REGISTERED = "registered"
    INITIALIZING = "initializing"
    ACTIVE = "active"
    DEGRADED = "degraded"
    FAILED = "failed"
    TEARDOWN = "teardown"
    REVOKED = "revoked"


@dataclass(frozen=True)
class PluginHandle:
    registry_id: str
    origin: str
    source_id: str
    generation: int
    artifact_digest: str


@dataclass(frozen=True)
class PluginRecord:
    handle: PluginHandle
    version: str
    owner: str
    state: PluginState = PluginState.REGISTERED
    attempt: int = 0
    error_count: int = 0
    last_error: str | None = None

    @property
    def producer_enrollment(self) -> str:
        return "disabled-unverified"


@dataclass(frozen=True)
class PluginVersion:
    """An exact version label and its artifact binding in this registry."""

    source_id: str
    version: str
    artifact_digest: str


@dataclass(frozen=True)
class RevocationSnapshot:
    origin: str
    source_id: str
    generation: int
    artifact_digests: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    durability: str = "process-local"

    @property
    def identity_domain(self) -> str:
        return _source_key(self.origin, self.source_id)[0]


@dataclass(frozen=True)
class CatalogRejection:
    """Credential-free diagnostic position and fixed reason, no remote content."""

    stage: str
    index: int
    reason: str


@dataclass(frozen=True)
class RegistrySnapshot:
    registry_id: str
    generation: int
    descriptors: tuple[CapabilityDescriptor, ...]
    revocations: tuple[RevocationSnapshot, ...]
    plugins: tuple[PluginRecord, ...]
    mcp_inventory_generation: int | None
    mcp_configuration_id: str | None = None
    rejections: tuple[CatalogRejection, ...] = ()
    plugin_versions: tuple[PluginVersion, ...] = ()
    providers: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def optional_producer_enrollment(self) -> str:
        return "disabled-unverified"

    @property
    def catalog(self) -> Mapping[str, CapabilityDescriptor]:
        return MappingProxyType({d.tool_id: d for d in self.descriptors})

    def compatible_providers(self, query: CapabilityQuery) -> tuple[Mapping[str, Any], ...]:
        """Filter advertised model metadata using the canonical capability query."""
        if not isinstance(query, CapabilityQuery):
            raise TypeError("Expected a model capability query")
        return tuple(provider for _, provider in sorted(self.providers.items())
                     if query.matches(ModelCapability.from_dict(provider["capability"])))

    def to_dict(self) -> dict[str, Any]:
        return {
            "registry_id": self.registry_id, "generation": self.generation,
            "catalog": {d.tool_id: d.to_dict() for d in self.descriptors},
            "revocations": [{"origin": r.origin, "source_id": r.source_id,
                             "generation": r.generation, "artifact_digests": list(r.artifact_digests),
                             "source_ids": list(r.source_ids), "durability": r.durability,
                             "identity_domain": r.identity_domain}
                            for r in self.revocations],
            "plugins": [{"origin": p.handle.origin, "source_id": p.handle.source_id,
                         "generation": p.handle.generation, "state": p.state.value,
                         "owner": p.owner, "version": p.version,
                         "attempt": p.attempt, "error_count": p.error_count,
                         "last_error": p.last_error, "artifact_digest": p.handle.artifact_digest,
                         "producer_enrollment": p.producer_enrollment} for p in self.plugins],
            "mcp_inventory_generation": self.mcp_inventory_generation,
            "mcp_configuration_id": self.mcp_configuration_id,
            "rejections": [{"stage": r.stage, "index": r.index, "reason": r.reason}
                           for r in self.rejections],
            "plugin_versions": [
                {"source_id": v.source_id, "version": v.version, "artifact_digest": v.artifact_digest}
                for v in self.plugin_versions
            ],
            "providers": thaw_json(self.providers),
            "optional_producer_enrollment": self.optional_producer_enrollment,
        }


def _source_key(origin: str, source_id: str) -> tuple[str, str]:
    return ("extension", source_id.lower()) if origin in {"plugin", "integration"} else (origin, source_id)


def _descriptor(tool_id: str, origin: str, source_id: str, schema: Mapping,
                **metadata: Any) -> CapabilityDescriptor:
    classification = capabilities_for_tool(tool_id)
    return CapabilityDescriptor(
        tool_id=tool_id, origin=origin, source_id=source_id, schema=schema,
        effects=frozenset(e.value for e in classification.effects),
        result_integrity=classification.result_integrity.value,
        known=classification.known, **metadata,
    )


def _unique_insert(catalog: dict[str, CapabilityDescriptor], descriptor: CapabilityDescriptor) -> None:
    # Descriptor construction validates every source before it reaches this boundary.
    if descriptor.tool_id in catalog:
        raise CapabilityCollisionError(f"Duplicate canonical name: {descriptor.tool_id}")
    catalog[descriptor.tool_id] = descriptor


def _capture_providers(records: Iterable[ModelCapabilityRecord]) -> Mapping[str, Mapping[str, Any]]:
    catalog: dict[str, Mapping[str, Any]] = {}
    for record in records:
        if not isinstance(record, ModelCapabilityRecord) or not isinstance(record.capability, ModelCapability):
            raise ValueError("Expected a canonical model capability record")
        stable_id = record.stable_model_id
        if not isinstance(stable_id, str) or not stable_id.strip():
            raise ValueError("Provider record requires a stable model identity")
        if stable_id in catalog:
            raise CapabilityCollisionError("Duplicate provider model identity")
        catalog[stable_id] = freeze_json(record.to_dict(include_raw=False))
    return MappingProxyType(dict(sorted(catalog.items())))


class CapabilityRegistry:
    """One host-owned projection; no singleton, plugin dependencies or new gate.

    Construction publishes first-party metadata only. Call refresh explicitly
    on the MCP manager's owning event-loop thread to capture optional discovery.
    Mutations and snapshots are synchronized. No source adapter or initializer
    callback runs under the catalog lock.
    """

    def __init__(self, mcp_manager: Any = None) -> None:
        self._lock = threading.RLock()
        self._registry_id = uuid.uuid4().hex
        self._generation = 0
        self._epoch = 0
        self._attempt = 0
        self._refresh_ticket = 0
        self._mcp_manager = None
        self._mcp_inventory_generation: int | None = None
        self._mcp_configuration_id: str | None = None
        self._rejections: tuple[CatalogRejection, ...] = ()
        self._catalog: dict[str, CapabilityDescriptor] = {}
        self._plugins: dict[tuple[str, str], PluginRecord] = {}
        self._plugin_versions: dict[str, dict[str, str]] = {}
        self._providers: Mapping[str, Mapping[str, Any]] = MappingProxyType({})
        self._revocations: dict[tuple[str, str], RevocationSnapshot] = {}
        self._revoked_artifacts: dict[str, RevocationSnapshot] = {}
        self.refresh()
        self._mcp_manager = mcp_manager

    def refresh(self, *, disabled_map: Mapping[str, set[str]] | None = None,
                providers: Iterable[ModelCapabilityRecord] | None = None) -> RegistrySnapshot:
        """Atomically replace the projection from current canonical sources.

        Invalid MCP rows are excluded with diagnostics; duplicate names exclude
        every occurrence. Invalid canonical sources or capture envelopes raise.
        Concurrent refresh publication rejects an older in-flight capture.
        MCP owner-thread capture must not race direct writes from other threads.
        A supplied provider inventory replaces the captured model metadata.
        Omitting it keeps the previous capture.
        """
        with self._lock:
            self._refresh_ticket += 1
            ticket = self._refresh_ticket
        provider_catalog = _capture_providers(providers) if providers is not None else None
        provider_content = canonical_json(provider_catalog) if provider_catalog is not None else None
        schemas: dict[str, Mapping] = {}
        for entry in FUNCTION_TOOL_SCHEMAS:
            if entry.get("type") != "function" or not isinstance(entry.get("function"), dict):
                raise ValueError("Invalid canonical function schema")
            function = entry["function"]
            name = function["name"]
            validate_token(name)
            if name in schemas:
                raise CapabilityCollisionError(f"Duplicate schema: {name}")
            schemas[name] = function["parameters"]
        catalog: dict[str, CapabilityDescriptor] = {}
        for name in sorted(set(schemas) | set(TOOL_CAPABILITIES) | set(TOOL_TAGS)):
            _unique_insert(catalog, _descriptor(
                name, "builtin", "odysseus", schemas.get(name, {}),
                schema_profile="native-function" if name in schemas else "legacy-tool-block",
                source="src.tool_schemas/src.tool_types/src.tool_capabilities",
            ))
        mcp_generation = None
        configuration_id = None
        rejections: list[CatalogRejection] = []
        if self._mcp_manager is not None:
            capture = (self._mcp_manager.capability_catalog_snapshot() if disabled_map is None else
                       self._mcp_manager.capability_catalog_snapshot(disabled_map=disabled_map))
            if not isinstance(capture, Mapping):
                raise ValueError("Invalid MCP capture envelope")
            mcp_generation = capture.get("generation")
            if type(mcp_generation) is not int or mcp_generation < 0:
                raise ValueError("Invalid MCP inventory generation")
            configuration_id = capture.get("configuration_id")
            if configuration_id is not None:
                PluginIdentity("configuration", configuration_id)
            rows = capture.get("tools")
            rejected_rows = capture.get("rejections", ())
            if not isinstance(rows, (list, tuple)) or not isinstance(rejected_rows, (list, tuple)):
                raise ValueError("Invalid MCP capture envelope")
            for rejected in rejected_rows:
                if (not isinstance(rejected, Mapping) or type(rejected.get("index")) is not int
                        or rejected["index"] < 0 or rejected.get("reason") not in (
                            "capture-failed", "invalid-source", "binding-unavailable")):
                    raise ValueError("Invalid MCP capture diagnostics")
                rejections.append(CatalogRejection("capture", rejected["index"], rejected["reason"]))
            # Count validated exact identities before contract validation. A
            # malformed duplicate cannot leave a valid competing row admitted.
            names: dict[str, list[int]] = {}
            for index, row in enumerate(rows):
                try:
                    if not isinstance(row, Mapping):
                        raise ValueError("Invalid MCP discovery row")
                    source_id, name = row["server_id"], row["name"]
                    validate_token(source_id)
                    validate_token(name)
                    tool_id = f"mcp__{source_id}__{name}"
                    names.setdefault(tool_id, []).append(index)
                except (ValueError, TypeError, KeyError):
                    rejections.append(CatalogRejection("registry", index, "invalid-identity"))
            for tool_id, indices in names.items():
                if len(indices) != 1:
                    rejections.extend(CatalogRejection("registry", i, "duplicate-identity") for i in indices)
                    continue
                index = indices[0]
                row = rows[index]
                if row.get("qualified_name") != tool_id:
                    rejections.append(CatalogRejection("registry", index, "invalid-identity"))
                    continue
                try:
                    source_id = row["server_id"]
                    binding = row["backend_binding"]
                    owner = None
                    if binding is not None:
                        if not isinstance(binding, Mapping):
                            raise ValueError("Invalid MCP backend binding")
                        backend = backend_from_dict(dict(binding))
                        if (not isinstance(backend, ExternalResource) or backend.namespace != "mcp"
                                or backend.server_id != source_id or backend.tool_id != tool_id):
                            raise ValueError("MCP backend identity mismatch")
                        captured_binding = backend.to_dict()
                        if binding.keys() != captured_binding.keys():
                            raise ValueError("MCP backend identity mismatch")
                        binding = captured_binding
                        owner = backend.owner or None
                    if type(row["is_disabled"]) is not bool:
                        raise ValueError("Invalid MCP disabled state")
                    descriptor = _descriptor(
                        tool_id, "mcp", source_id, row["input_schema"],
                        source="src.mcp_manager.McpManager", schema_profile="mcp-input-schema",
                        backend_binding=binding, owner=owner,
                        lifecycle_state="active" if binding and not row["is_disabled"] else "unavailable",
                    )
                    _unique_insert(catalog, descriptor)
                except (ValueError, TypeError, KeyError, RecursionError):
                    rejections.append(CatalogRejection("registry", index, "invalid-contract"))
        with self._lock:
            if ticket != self._refresh_ticket:
                raise PluginStateError("Source capture superseded; refresh again")
            for d in self._catalog.values():
                if d.origin in {"plugin", "integration"}:
                    _unique_insert(catalog, d)
            for name, descriptor in list(catalog.items()):
                revocation = self._revocations.get(_source_key(descriptor.origin, descriptor.source_id))
                if revocation:
                    catalog[name] = replace(descriptor, lifecycle_state="revoked",
                                            lifecycle_generation=revocation.generation)
            diagnostics = tuple(sorted(rejections, key=lambda r: (r.stage, r.index, r.reason)))
            providers_changed = provider_catalog is not None and provider_content != canonical_json(self._providers)
            if (catalog != self._catalog or mcp_generation != self._mcp_inventory_generation
                    or configuration_id != self._mcp_configuration_id or diagnostics != self._rejections
                    or providers_changed):
                self._catalog = catalog
                self._mcp_inventory_generation = mcp_generation
                self._mcp_configuration_id = configuration_id
                self._rejections = diagnostics
                if provider_catalog is not None:
                    self._providers = provider_catalog
                self._generation += 1
            return self.snapshot()

    def get(self, tool_id: str) -> CapabilityDescriptor | None:
        """Exact canonical lookup, without alias expansion or precedence rules."""
        if not isinstance(tool_id, str):
            return None
        with self._lock:
            return self._catalog.get(tool_id)

    def get_current(self, tool_id: str, *, registry_id: str, generation: int,
                    descriptor_id: str) -> CapabilityDescriptor | None:
        """Resolve an exact reference to the last published catalog generation."""
        if (type(tool_id) is not str or type(registry_id) is not str or type(generation) is not int
                or type(descriptor_id) is not str):
            return None
        with self._lock:
            if registry_id != self._registry_id or generation != self._generation:
                return None
            descriptor = self._catalog.get(tool_id)
            if descriptor is None or descriptor.descriptor_id != descriptor_id:
                return None
            return descriptor

    def snapshot(self) -> RegistrySnapshot:
        with self._lock:
            return RegistrySnapshot(
                self._registry_id, self._generation,
                tuple(self._catalog[n] for n in sorted(self._catalog)),
                tuple(sorted(set(self._revocations.values()), key=lambda r: r.generation)),
                tuple(self._plugins[k] for k in sorted(self._plugins)),
                self._mcp_inventory_generation,
                self._mcp_configuration_id, self._rejections,
                tuple(PluginVersion(source, version, digest)
                      for source, versions in sorted(self._plugin_versions.items())
                      for version, digest in sorted(versions.items())),
                self._providers,
            )

    def register_plugin(self, source_id: str, *, owner: str, version: str = "1",
                        origin: str = "plugin", manifest: Mapping[str, str] | None = None) -> PluginRecord:
        """Trusted host metadata registration, never permission or reauthorization."""
        validate_token(source_id)
        if origin not in {"plugin", "integration"}:
            raise ValueError("First-party and MCP origins belong to existing source owners")
        if not isinstance(owner, str) or not owner.strip() or not isinstance(version, str) or not version.strip():
            raise ValueError("Owner and version are required")
        identity = PluginIdentity.from_manifest(source_id, manifest)
        source_id = identity.source_id
        with self._lock:
            key = _source_key(origin, source_id)
            if key in self._revocations or identity.artifact_digest in self._revoked_artifacts:
                raise PluginStateError("Revoked identity requires trusted reauthorization, unsupported here")
            if key in self._plugins and self._plugins[key].state != PluginState.TEARDOWN:
                raise PluginStateError("Identity already registered")
            versions = self._plugin_versions.get(source_id, {})
            previous_digest = versions.get(version)
            if previous_digest is not None and previous_digest != identity.artifact_digest:
                raise CapabilityCollisionError("Version already bound to a different artifact")
            self._epoch += 1
            record = PluginRecord(PluginHandle(self._registry_id, origin, source_id, self._epoch,
                                              identity.artifact_digest), version, owner)
            self._plugins[key] = record
            versions[version] = identity.artifact_digest
            self._plugin_versions[source_id] = versions
            self._generation += 1
            return record

    def _current(self, handle: PluginHandle) -> PluginRecord:
        if not isinstance(handle, PluginHandle) or handle.registry_id != self._registry_id:
            raise PluginStateError("Foreign lifecycle handle")
        if type(handle.generation) is not int or handle.generation <= 0:
            raise PluginStateError("Stale lifecycle generation")
        record = self._plugins.get(_source_key(handle.origin, handle.source_id))
        if record is None or record.handle != handle:
            raise PluginStateError("Stale lifecycle generation")
        return record

    def _publish(self, record: PluginRecord) -> PluginRecord:
        self._plugins[_source_key(record.handle.origin, record.handle.source_id)] = record
        state = "active" if record.state == PluginState.ACTIVE else (
            "revoked" if record.state == PluginState.REVOKED else "unavailable")
        for name, descriptor in list(self._catalog.items()):
            if (descriptor.origin, descriptor.source_id) == (record.handle.origin, record.handle.source_id):
                self._catalog[name] = replace(descriptor, lifecycle_state=state)
        self._generation += 1
        return record

    def register_tool(self, handle: PluginHandle, tool_name: str, schema: Mapping[str, Any],
                      *, resource_requirements: frozenset[str] = frozenset({"runtime-resolution"})) -> CapabilityDescriptor:
        """Admit validated contracts with host-bound identity and trusted effects.

        No alias/target references are supported, so cyclic registrations and
        builtin or MCP impersonation have no representation.
        """
        validate_token(tool_name)
        with self._lock:
            record = self._current(handle)
            if record.state not in {PluginState.REGISTERED, PluginState.ACTIVE}:
                raise PluginStateError("Cannot register tools in this lifecycle state")
        descriptor = _descriptor(
            f"{handle.origin}__{handle.source_id}__{tool_name}", handle.origin, handle.source_id, schema,
            version=record.version, owner=record.owner, lifecycle_generation=handle.generation,
            lifecycle_registry_id=self._registry_id,
            source_artifact_digest=handle.artifact_digest,
            lifecycle_state="active" if record.state == PluginState.ACTIVE else "unavailable",
            source="host-extension-registration", schema_profile="extension-input-schema",
            resource_requirements=resource_requirements | {"runtime-resolution"},
        )
        with self._lock:
            if self._current(handle) != record:
                raise PluginStateError("Contract capture superseded by lifecycle transition")
            existing = self._catalog.get(descriptor.tool_id)
            if existing is not None:
                if existing == descriptor:
                    return existing
                raise CapabilityCollisionError("Name already bound to a different contract")
            self._catalog[descriptor.tool_id] = descriptor
            self._generation += 1
            return descriptor

    def initialize(self, handle: PluginHandle, initializer: Callable[[], Any] | None = None,
                   *, reconnect: bool = False) -> PluginRecord:
        """Run a synchronous callback in its isolated, host-owned caller thread.

        The facade starts no workers and owns no plugin resources. Blocking
        callbacks are refused on an event-loop thread. Teardown/revoke fence
        publication immediately, but cannot stop arbitrary callback code. The
        host owns its thread, deadline, cancellation and resource cleanup.
        """
        if initializer is not None:
            if not callable(initializer) or inspect.iscoroutinefunction(initializer):
                raise TypeError("Initializer must be synchronous")
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                raise PluginStateError("Run initializer in an isolated host-owned thread")
        with self._lock:
            record = self._current(handle)
            allowed = {PluginState.DEGRADED, PluginState.FAILED} if reconnect else {PluginState.REGISTERED}
            if record.state not in allowed:
                raise PluginStateError("Invalid initialization transition")
            self._attempt += 1
            pending = self._publish(replace(record, state=PluginState.INITIALIZING, attempt=self._attempt))
        error: BaseException | None = None
        try:
            result = initializer() if initializer is not None else None
            if inspect.isawaitable(result) or inspect.isasyncgen(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("Initializer returned asynchronous work without completing it")
        except BaseException as caught:
            error = caught
        with self._lock:
            current = self._plugins[_source_key(handle.origin, handle.source_id)]
            superseded = current != pending
            if not superseded:
                failed = error is not None
                current = self._publish(replace(
                    pending, state=PluginState.FAILED if failed else PluginState.ACTIVE,
                    error_count=pending.error_count + 1 if failed else 0,
                    last_error=type(error).__name__ if failed else None,
                ))
        if error is not None and not isinstance(error, Exception):
            raise error
        if superseded:
            raise PluginStateError("Initialization completion superseded by lifecycle transition")
        return current

    def fail(self, handle: PluginHandle) -> PluginRecord:
        with self._lock:
            record = self._current(handle)
            if record.state not in {PluginState.ACTIVE, PluginState.INITIALIZING, PluginState.DEGRADED}:
                raise PluginStateError("Invalid failure transition")
            return self._publish(replace(record, state=PluginState.DEGRADED, attempt=0,
                                         error_count=record.error_count + 1))

    def teardown(self, handle: PluginHandle) -> PluginRecord:
        """Fence metadata publication; transport cleanup remains with its owner."""
        with self._lock:
            record = self._current(handle)
            if record.state == PluginState.REVOKED:
                return record
            if record.state == PluginState.TEARDOWN:
                return record
            self._catalog = {n: d for n, d in self._catalog.items()
                             if (d.origin, d.source_id) != (handle.origin, handle.source_id)}
            return self._publish(replace(record, state=PluginState.TEARDOWN, attempt=0))

    def revoke(self, origin: str, source_id: str) -> RevocationSnapshot:
        """Terminal metadata tombstone, including identities not yet discovered.

        Builtins cannot be revoked through optional extension lifecycle. This
        does not revoke existing Gate08 authority by itself and grants nothing.
        No clear/reinstate API exists; host must retain this object for its life.
        """
        validate_token(source_id)
        if origin not in {"plugin", "integration", "mcp"}:
            raise ValueError("Cannot revoke first-party catalog through plugin lifecycle")
        with self._lock:
            key = _source_key(origin, source_id)
            source_id = key[1]
            if key in self._revocations:
                return self._revocations[key]
            self._epoch += 1
            digests = set(self._plugin_versions.get(source_id, {}).values()) if key[0] == "extension" else set()
            affected = {k for k, p in self._plugins.items()
                        if p.handle.artifact_digest in digests and k not in self._revocations} | {key}
            revocation = RevocationSnapshot(origin, source_id, self._epoch,
                                            tuple(sorted(digests)), tuple(sorted(k[1] for k in affected)))
            for affected_key in affected:
                self._revocations[affected_key] = revocation
                if affected_key in self._plugins:
                    self._publish(replace(self._plugins[affected_key], state=PluginState.REVOKED, attempt=0))
            for digest in digests:
                self._revoked_artifacts.setdefault(digest, revocation)
            for name, descriptor in list(self._catalog.items()):
                if _source_key(descriptor.origin, descriptor.source_id) in affected:
                    self._catalog[name] = replace(descriptor, lifecycle_state="revoked",
                                                 lifecycle_generation=revocation.generation)
            self._generation += 1
            return revocation
