"""Versioned, bounded wire types for the local workspace broker."""

from __future__ import annotations

import hashlib
import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

VERSION = 2
MAX_FRAME_BYTES = 1_048_576
MAX_STRING_CHARS = 262_144
MAX_TARGETS = 256
MAX_TARGET_READ_BYTES = 128 * 1024
_HEX = re.compile(r"^[0-9a-f]{64}$")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
_OPERATION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class ProtocolError(ValueError):
    """Malformed or out-of-contract broker protocol data."""


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError(f"duplicate key: {key}")
        result[key] = value
    return result


def _json_bytes(value: Any) -> bytes:
    try:
        data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ProtocolError("value is not canonical JSON") from exc
    if len(data) > MAX_FRAME_BYTES:
        raise ProtocolError("frame exceeds byte limit")
    return data


def _object(value: Any, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ProtocolError(f"invalid {label} keys")
    return value


def _string(value: Any, label: str, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_STRING_CHARS or "\x00" in value:
        raise ProtocolError(f"invalid {label}")
    return value


def _id(value: Any, label: str) -> str:
    value = _string(value, label)
    if not _ID.fullmatch(value):
        raise ProtocolError(f"invalid {label}")
    return value


def _path(value: Any, label: str) -> str:
    value = _string(value, label)
    parts = value.split("/")
    if (value.startswith("/") or "\\" in value or any(c in value for c in "\r\n")
            or any(p in ("", ".", "..") for p in parts) or parts[0] == ".broker"):
        raise ProtocolError("target path must be workspace-relative POSIX path")
    return value


@dataclass(frozen=True)
class TargetReference:
    path: str
    role: Literal["add", "update", "delete"]
    expected_sha256: str | None = None
    new_bytes: bytes | None = None

    def __post_init__(self) -> None:
        _path(self.path, "target path")
        if self.role not in ("add", "update", "delete"):
            raise ProtocolError("invalid target role")
        if self.role == "add":
            if self.expected_sha256 is not None or not isinstance(self.new_bytes, bytes):
                raise ProtocolError("added target requires new bytes and no expected hash")
        elif not isinstance(self.expected_sha256, str) or not _HEX.fullmatch(self.expected_sha256):
            raise ProtocolError("existing target requires lowercase SHA256")
        if self.role == "delete" and self.new_bytes is not None:
            raise ProtocolError("deleted target cannot have new bytes")
        if self.role == "update" and not isinstance(self.new_bytes, bytes):
            raise ProtocolError("updated target requires new bytes")
        if isinstance(self.new_bytes, bytes) and len(self.new_bytes) > MAX_FRAME_BYTES:
            raise ProtocolError("target bytes exceed limit")


@dataclass(frozen=True)
class PatchAdmission:
    operation_id: str
    dispatch_id: str
    request_id: str
    invocation_id: str
    action_id: str
    owner: str
    session: str
    project: str | None
    workspace: str
    approval_id: str | None
    policy_revision: str
    expires_at_ms: int
    seal_id: str
    namespace_generation: str
    # Exact Gate08-normalized input. The broker extracts the patch from a
    # structured wrapper using one strict field, then derives target bytes.
    patch_text: str
    targets: tuple[TargetReference, ...]

    def __post_init__(self) -> None:
        for name in ("operation_id", "dispatch_id", "request_id", "invocation_id", "action_id"):
            _id(getattr(self, name), name)
        if not _OPERATION_ID.fullmatch(self.operation_id):
            raise ProtocolError("invalid operation_id")
        for name in ("owner", "session", "workspace", "policy_revision"):
            _string(getattr(self, name), name)
        _string(self.project, "project", optional=True)
        if self.approval_id is not None:
            _id(self.approval_id, "approval_id")
        if type(self.expires_at_ms) is not int or self.expires_at_ms < 0:
            raise ProtocolError("invalid expiry")
        _id(self.seal_id, "seal_id")
        _id(self.namespace_generation, "namespace_generation")
        _string(self.patch_text, "patch text")
        if not isinstance(self.targets, tuple) or not 1 <= len(self.targets) <= MAX_TARGETS or not all(isinstance(t, TargetReference) for t in self.targets):
            raise ProtocolError("invalid targets")
        paths = [t.path for t in self.targets]
        if len(set(paths)) != len(paths):
            raise ProtocolError("duplicate target path")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "patch_admission", "version": VERSION, "operation_id": self.operation_id,
                "dispatch_id": self.dispatch_id, "request_id": self.request_id, "invocation_id": self.invocation_id,
                "action_id": self.action_id, "owner": self.owner, "session": self.session, "project": self.project,
                "workspace": self.workspace, "approval_id": self.approval_id, "policy_revision": self.policy_revision,
                "expires_at_ms": self.expires_at_ms, "seal_id": self.seal_id,
                "namespace_generation": self.namespace_generation, "patch_text": self.patch_text,
                "targets": [{"path": t.path, "role": t.role, "expected_sha256": t.expected_sha256,
                             "new_bytes_b64": base64.b64encode(t.new_bytes).decode("ascii") if t.new_bytes is not None else None} for t in self.targets]}

    @property
    def digest(self) -> str:
        return hashlib.sha256(_json_bytes(self.as_dict())).hexdigest()


SettlementKind = Literal["refused_before_entry", "verified_commit", "verified_rollback", "uncertain_partial"]


@dataclass(frozen=True)
class TargetPoststate:
    path: str
    exists: bool
    sha256: str | None

    def __post_init__(self) -> None:
        _path(self.path, "witness path")
        if type(self.exists) is not bool or (self.exists and (not isinstance(self.sha256, str) or not _HEX.fullmatch(self.sha256))) or (not self.exists and self.sha256 is not None):
            raise ProtocolError("invalid target poststate")


@dataclass(frozen=True)
class Settlement:
    kind: SettlementKind
    transaction_id: str
    operation_digest: str
    dispatch_id: str
    mutation_attempted: bool
    witness: tuple[TargetPoststate, ...]

    def __post_init__(self) -> None:
        if self.kind not in ("refused_before_entry", "verified_commit", "verified_rollback", "uncertain_partial"):
            raise ProtocolError("invalid settlement kind")
        _id(self.transaction_id, "transaction_id")
        _id(self.dispatch_id, "dispatch_id")
        if not isinstance(self.operation_digest, str) or not _HEX.fullmatch(self.operation_digest):
            raise ProtocolError("invalid operation digest")
        if type(self.mutation_attempted) is not bool:
            raise ProtocolError("invalid mutation_attempted")
        if not isinstance(self.witness, tuple) or len(self.witness) > MAX_TARGETS or not all(isinstance(x, TargetPoststate) for x in self.witness):
            raise ProtocolError("invalid witness")
        if len({x.path for x in self.witness}) != len(self.witness):
            raise ProtocolError("duplicate witness target")
        if (self.kind == "refused_before_entry" and (self.mutation_attempted or self.witness)
                or self.kind in {"verified_commit", "verified_rollback"} and not self.witness
                or self.kind in {"verified_commit", "verified_rollback"} and not self.mutation_attempted):
            raise ProtocolError("inconsistent settlement")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "settlement", "version": VERSION, "kind": self.kind, "transaction_id": self.transaction_id,
                "operation_digest": self.operation_digest, "dispatch_id": self.dispatch_id,
                "mutation_attempted": self.mutation_attempted,
                "witness": [{"path": x.path, "exists": x.exists, "sha256": x.sha256} for x in self.witness]}


@dataclass(frozen=True)
class StatusQuery:
    operation_id: str
    operation_digest: str
    dispatch_id: str
    absent_generation: str | None = None

    def __post_init__(self) -> None:
        _id(self.operation_id, "operation_id")
        if not _OPERATION_ID.fullmatch(self.operation_id):
            raise ProtocolError("invalid operation_id")
        _id(self.dispatch_id, "dispatch_id")
        if self.absent_generation is not None:
            _id(self.absent_generation, "absent_generation")
        if not isinstance(self.operation_digest, str) or not _HEX.fullmatch(self.operation_digest):
            raise ProtocolError("invalid status digest")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "status_query", "version": VERSION, "operation_id": self.operation_id,
                "operation_digest": self.operation_digest, "dispatch_id": self.dispatch_id,
                **({"absent_generation": self.absent_generation} if self.absent_generation is not None else {})}


@dataclass(frozen=True)
class RevisionBarrier:
    barrier_id: str
    revision: str

    def __post_init__(self) -> None:
        _id(self.barrier_id, "barrier_id")
        _string(self.revision, "revision")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "revision_barrier", "version": VERSION,
                "barrier_id": self.barrier_id, "revision": self.revision}


@dataclass(frozen=True)
class BarrierAcknowledgment:
    barrier_id: str
    revision: str

    def __post_init__(self) -> None:
        _id(self.barrier_id, "barrier_id")
        _string(self.revision, "revision")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "barrier_ack", "version": VERSION,
                "barrier_id": self.barrier_id, "revision": self.revision}


@dataclass(frozen=True)
class TargetSealQuery:
    query_id: str
    request_id: str
    invocation_id: str
    action_id: str
    dispatch_id: str
    owner: str
    session: str
    project: str | None
    workspace: str
    policy_revision: str
    normalized_input: str
    paths: tuple[str, ...]

    def __post_init__(self) -> None:
        for field in ("query_id", "request_id", "invocation_id", "action_id", "dispatch_id"):
            _id(getattr(self, field), field)
        for field in ("owner", "session", "workspace", "policy_revision", "normalized_input"):
            _string(getattr(self, field), field)
        _string(self.project, "project", optional=True)
        if (not isinstance(self.paths, tuple) or not 1 <= len(self.paths) <= MAX_TARGETS
                or any(_path(path, "seal path") != path for path in self.paths)
                or len(set(self.paths)) != len(self.paths)):
            raise ProtocolError("invalid seal paths")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "target_seal_query", "version": VERSION,
                **{field: getattr(self, field) for field in ("query_id", "request_id", "invocation_id",
                   "action_id", "dispatch_id", "owner", "session", "project", "workspace",
                   "policy_revision", "normalized_input")},
                "paths": list(self.paths)}


@dataclass(frozen=True)
class SealedTarget:
    path: str
    exists: bool
    sha256: str | None

    def __post_init__(self) -> None:
        _path(self.path, "sealed path")
        if (type(self.exists) is not bool or self.exists != (self.sha256 is not None)
                or self.sha256 is not None and (not isinstance(self.sha256, str) or not _HEX.fullmatch(self.sha256))):
            raise ProtocolError("invalid sealed target")


@dataclass(frozen=True)
class TargetSealReply:
    query_id: str
    seal_id: str
    namespace_generation: str
    operation_digest: str
    targets: tuple[SealedTarget, ...]

    def __post_init__(self) -> None:
        _id(self.query_id, "query_id")
        _id(self.seal_id, "seal_id")
        _id(self.namespace_generation, "namespace_generation")
        if not isinstance(self.operation_digest, str) or not _HEX.fullmatch(self.operation_digest):
            raise ProtocolError("invalid sealed operation digest")
        if (not isinstance(self.targets, tuple) or not 1 <= len(self.targets) <= MAX_TARGETS
                or any(not isinstance(item, SealedTarget) for item in self.targets)
                or len({item.path for item in self.targets}) != len(self.targets)):
            raise ProtocolError("invalid sealed targets")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "target_seal_reply", "version": VERSION, "query_id": self.query_id,
                "seal_id": self.seal_id, "namespace_generation": self.namespace_generation,
                "operation_digest": self.operation_digest,
                "targets": [{"path": item.path, "exists": item.exists, "sha256": item.sha256}
                            for item in self.targets]}


def seal_query_digest(query: TargetSealQuery) -> str:
    return hashlib.sha256(_json_bytes(query.as_dict())).hexdigest()


@dataclass(frozen=True)
class TargetReadQuery:
    query_id: str
    seal_id: str
    namespace_generation: str
    seal_operation_digest: str
    path: str
    offset: int
    length: int

    def __post_init__(self) -> None:
        for field in ("query_id", "seal_id", "namespace_generation"):
            _id(getattr(self, field), field)
        if not isinstance(self.seal_operation_digest, str) or not _HEX.fullmatch(self.seal_operation_digest):
            raise ProtocolError("Invalid seal operation digest")
        _path(self.path, "read target path")
        if type(self.offset) is not int or not 0 <= self.offset < 2**63:
            raise ProtocolError("Invalid target read offset")
        if type(self.length) is not int or not 0 < self.length <= MAX_TARGET_READ_BYTES:
            raise ProtocolError("Invalid target read length")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "target_read_query", "version": VERSION,
                **{field: getattr(self, field) for field in (
                    "query_id", "seal_id", "namespace_generation", "seal_operation_digest",
                    "path", "offset", "length",
                )}}


@dataclass(frozen=True)
class TargetReadReply:
    query_id: str
    request_digest: str
    content: bytes | None
    eof: bool

    def __post_init__(self) -> None:
        _id(self.query_id, "query_id")
        if not isinstance(self.request_digest, str) or not _HEX.fullmatch(self.request_digest):
            raise ProtocolError("Invalid target read request digest")
        if (type(self.eof) is not bool
                or (self.content is None and self.eof)
                or (self.content is not None and (type(self.content) is not bytes
                    or len(self.content) > MAX_TARGET_READ_BYTES or (not self.content and not self.eof)))):
            raise ProtocolError("Invalid target read content")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "target_read_reply", "version": VERSION, "query_id": self.query_id,
                "request_digest": self.request_digest, "eof": self.eof,
                "content_b64": base64.b64encode(self.content).decode("ascii") if self.content is not None else None}


QUERY_OPS = ("read", "list", "walk")
QUERY_STATUSES = ("ok", "not_found", "not_file", "not_directory", "refused", "limit")
MAX_QUERY_ENTRIES = 512
MAX_PRUNE_NAMES = 64
# Encoded entries stay well inside one frame together with the envelope.
QUERY_ENTRY_BUDGET = 640 * 1024


def _query_path(value: Any) -> str:
    """Workspace-relative path, or "" for the workspace root."""
    if value == "":
        return value
    return _path(value, "query path")


@dataclass(frozen=True)
class QueryEntry:
    path: str
    kind: Literal["file", "dir", "other"]
    size: int
    executable: bool = False

    def __post_init__(self) -> None:
        _path(self.path, "entry path")
        if (self.kind not in ("file", "dir", "other") or type(self.size) is not int or self.size < 0
                or type(self.executable) is not bool or (self.executable and self.kind != "file")):
            raise ProtocolError("invalid query entry")

    def as_list(self) -> list:
        return [self.path, self.kind, self.size, self.executable]


@dataclass(frozen=True)
class WorkspaceQuery:
    """Read-only, broker-mediated observation of the protected workspace.

    ``read`` returns a byte slice of one regular file; ``list`` one directory;
    ``walk`` a page of a deterministic recursive listing starting at entry
    ``offset``, pruning directories named in ``prune``. Symlinks and linked
    files are never followed or read.
    """
    query_id: str
    owner: str
    project: str | None
    workspace: str
    policy_revision: str
    op: str
    path: str
    offset: int
    length: int
    prune: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _id(self.query_id, "query_id")
        for name in ("owner", "workspace", "policy_revision"):
            _string(getattr(self, name), name)
        _string(self.project, "project", optional=True)
        if self.op not in QUERY_OPS:
            raise ProtocolError("invalid query operation")
        _query_path(self.path)
        if type(self.offset) is not int or not 0 <= self.offset < 2**63:
            raise ProtocolError("invalid query offset")
        limit = MAX_TARGET_READ_BYTES if self.op == "read" else MAX_QUERY_ENTRIES
        if type(self.length) is not int or not 0 < self.length <= limit:
            raise ProtocolError("invalid query length")
        if (not isinstance(self.prune, tuple) or len(self.prune) > MAX_PRUNE_NAMES
                or any(not isinstance(n, str) or not n or "/" in n or n in (".", "..") or len(n) > 255
                       for n in self.prune)):
            raise ProtocolError("invalid prune names")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "workspace_query", "version": VERSION, "query_id": self.query_id,
                "owner": self.owner, "project": self.project, "workspace": self.workspace,
                "policy_revision": self.policy_revision, "op": self.op, "path": self.path,
                "offset": self.offset, "length": self.length, "prune": list(self.prune)}


@dataclass(frozen=True)
class WorkspaceQueryReply:
    query_id: str
    request_digest: str
    status: str
    content: bytes | None = None
    eof: bool = False
    size: int = 0
    entries: tuple[QueryEntry, ...] = ()
    next_offset: int | None = None

    def __post_init__(self) -> None:
        _id(self.query_id, "query_id")
        if not isinstance(self.request_digest, str) or not _HEX.fullmatch(self.request_digest):
            raise ProtocolError("invalid query request digest")
        if self.status not in QUERY_STATUSES:
            raise ProtocolError("invalid query status")
        if self.content is not None and (type(self.content) is not bytes
                                         or len(self.content) > MAX_TARGET_READ_BYTES):
            raise ProtocolError("invalid query content")
        if type(self.eof) is not bool or type(self.size) is not int or self.size < 0:
            raise ProtocolError("invalid query reply")
        if (not isinstance(self.entries, tuple) or len(self.entries) > MAX_QUERY_ENTRIES
                or not all(isinstance(e, QueryEntry) for e in self.entries)):
            raise ProtocolError("invalid query entries")
        if self.next_offset is not None and (type(self.next_offset) is not int or self.next_offset <= 0):
            raise ProtocolError("invalid query continuation")
        if self.status != "ok" and (self.content is not None or self.entries or self.next_offset is not None):
            raise ProtocolError("refused query carries data")

    def as_dict(self) -> dict[str, Any]:
        return {"type": "workspace_query_reply", "version": VERSION, "query_id": self.query_id,
                "request_digest": self.request_digest, "status": self.status,
                "content_b64": base64.b64encode(self.content).decode("ascii") if self.content is not None else None,
                "eof": self.eof, "size": self.size, "entries": [e.as_list() for e in self.entries],
                "next_offset": self.next_offset}


BrokerMessage = (PatchAdmission | Settlement | StatusQuery | RevisionBarrier | BarrierAcknowledgment
                 | TargetSealQuery | TargetSealReply | TargetReadQuery | TargetReadReply
                 | WorkspaceQuery | WorkspaceQueryReply)


def encode(message: BrokerMessage) -> bytes:
    if not isinstance(message, BrokerMessage):
        raise ProtocolError("unsupported broker message")
    return _json_bytes(message.as_dict())


def read_query_digest(query: TargetReadQuery) -> str:
    return hashlib.sha256(encode(query)).hexdigest()


def decode(frame: bytes) -> BrokerMessage:
    if not isinstance(frame, bytes) or len(frame) > MAX_FRAME_BYTES:
        raise ProtocolError("invalid frame size")
    try:
        value = json.loads(frame.decode("utf-8", "strict"), object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ProtocolError("invalid JSON constant")))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("invalid UTF-8 JSON frame") from exc
    if not isinstance(value, dict) or type(value.get("version")) is not int or value.get("version") != VERSION:
        raise ProtocolError("unsupported protocol version")
    if value.get("type") == "patch_admission":
        keys = {"type", "version", "operation_id", "dispatch_id", "request_id", "invocation_id", "action_id", "owner", "session", "project", "workspace", "approval_id", "policy_revision", "expires_at_ms", "seal_id", "namespace_generation", "patch_text", "targets"}
        d = _object(value, keys, "patch admission")
        if not isinstance(d["targets"], list) or len(d["targets"]) > MAX_TARGETS:
            raise ProtocolError("invalid targets")
        targets_list = []
        for item in d["targets"]:
            t = _object(item, {"path", "role", "expected_sha256", "new_bytes_b64"}, "target")
            encoded = t["new_bytes_b64"]
            if encoded is not None:
                if not isinstance(encoded, str):
                    raise ProtocolError("invalid target byte encoding")
                try:
                    raw = base64.b64decode(encoded.encode("ascii"), validate=True)
                except (ValueError, UnicodeError, binascii.Error) as exc:
                    raise ProtocolError("invalid target byte encoding") from exc
                if base64.b64encode(raw).decode("ascii") != encoded:
                    raise ProtocolError("noncanonical target byte encoding")
            else:
                raw = None
            targets_list.append(TargetReference(t["path"], t["role"], t["expected_sha256"], raw))
        targets = tuple(targets_list)
        result = PatchAdmission(*(d[k] for k in ("operation_id", "dispatch_id", "request_id", "invocation_id", "action_id", "owner", "session", "project", "workspace", "approval_id", "policy_revision", "expires_at_ms", "seal_id", "namespace_generation", "patch_text")), targets)
        if encode(result) != frame:
            raise ProtocolError("noncanonical admission")
        return result
    if value.get("type") == "settlement":
        keys = {"type", "version", "kind", "transaction_id", "operation_digest", "dispatch_id", "mutation_attempted", "witness"}
        d = _object(value, keys, "settlement")
        if not isinstance(d["witness"], list) or len(d["witness"]) > MAX_TARGETS:
            raise ProtocolError("invalid witness")
        witness = tuple(TargetPoststate(**_object(x, {"path", "exists", "sha256"}, "poststate")) for x in d["witness"])
        result = Settlement(d["kind"], d["transaction_id"], d["operation_digest"], d["dispatch_id"], d["mutation_attempted"], witness)
        if encode(result) != frame:
            raise ProtocolError("noncanonical settlement")
        return result
    if value.get("type") == "status_query":
        keys = {"type", "version", "operation_id", "operation_digest", "dispatch_id"}
        if 'absent_generation' in value:
            keys.add('absent_generation')
        d = _object(value, keys, "status query")
        result = StatusQuery(d["operation_id"], d["operation_digest"], d["dispatch_id"], d.get('absent_generation'))
        if encode(result) != frame:
            raise ProtocolError("noncanonical status query")
        return result
    if value.get("type") == "revision_barrier":
        d = _object(value, {"type", "version", "barrier_id", "revision"}, "revision barrier")
        result = RevisionBarrier(d["barrier_id"], d["revision"])
        if encode(result) != frame:
            raise ProtocolError("noncanonical revision barrier")
        return result
    if value.get("type") == "barrier_ack":
        d = _object(value, {"type", "version", "barrier_id", "revision"}, "barrier acknowledgment")
        result = BarrierAcknowledgment(d["barrier_id"], d["revision"])
        if encode(result) != frame:
            raise ProtocolError("noncanonical barrier acknowledgment")
        return result
    if value.get("type") == "target_seal_query":
        fields = ("query_id", "request_id", "invocation_id", "action_id", "dispatch_id", "owner",
                  "session", "project", "workspace", "policy_revision", "normalized_input")
        d = _object(value, {"type", "version", "paths", *fields}, "target seal query")
        if not isinstance(d["paths"], list):
            raise ProtocolError("invalid seal paths")
        result = TargetSealQuery(*(d[field] for field in fields), tuple(d["paths"]))
        if encode(result) != frame:
            raise ProtocolError("noncanonical target seal query")
        return result
    if value.get("type") == "target_seal_reply":
        d = _object(value, {"type", "version", "query_id", "seal_id", "namespace_generation",
                            "operation_digest", "targets"}, "target seal reply")
        if not isinstance(d["targets"], list) or len(d["targets"]) > MAX_TARGETS:
            raise ProtocolError("invalid sealed targets")
        targets = tuple(SealedTarget(**_object(item, {"path", "exists", "sha256"}, "sealed target"))
                        for item in d["targets"])
        result = TargetSealReply(d["query_id"], d["seal_id"], d["namespace_generation"],
                                 d["operation_digest"], targets)
        if encode(result) != frame:
            raise ProtocolError("noncanonical target seal reply")
        return result
    if value.get("type") == "target_read_query":
        fields = ("query_id", "seal_id", "namespace_generation", "seal_operation_digest", "path", "offset", "length")
        d = _object(value, {"type", "version", *fields}, "target read query")
        result = TargetReadQuery(*(d[field] for field in fields))
        if encode(result) != frame:
            raise ProtocolError("noncanonical target read query")
        return result
    if value.get("type") == "target_read_reply":
        d = _object(value, {"type", "version", "query_id", "request_digest", "content_b64", "eof"},
                    "target read reply")
        encoded = d["content_b64"]
        if encoded is None:
            content = None
        elif isinstance(encoded, str) and len(encoded) <= (MAX_TARGET_READ_BYTES + 2) // 3 * 4:
            try:
                content = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise ProtocolError("invalid target read encoding") from exc
        else:
            raise ProtocolError("invalid target read encoding")
        result = TargetReadReply(d["query_id"], d["request_digest"], content, d["eof"])
        if encode(result) != frame:
            raise ProtocolError("noncanonical target read reply")
        return result
    if value.get("type") == "workspace_query":
        fields = ("query_id", "owner", "project", "workspace", "policy_revision", "op", "path",
                  "offset", "length")
        d = _object(value, {"type", "version", "prune", *fields}, "workspace query")
        if not isinstance(d["prune"], list):
            raise ProtocolError("invalid prune names")
        result = WorkspaceQuery(*(d[field] for field in fields), tuple(d["prune"]))
        if encode(result) != frame:
            raise ProtocolError("noncanonical workspace query")
        return result
    if value.get("type") == "workspace_query_reply":
        d = _object(value, {"type", "version", "query_id", "request_digest", "status", "content_b64",
                            "eof", "size", "entries", "next_offset"}, "workspace query reply")
        encoded = d["content_b64"]
        if encoded is None:
            content = None
        elif isinstance(encoded, str) and len(encoded) <= (MAX_TARGET_READ_BYTES + 2) // 3 * 4:
            try:
                content = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise ProtocolError("invalid query content encoding") from exc
        else:
            raise ProtocolError("invalid query content encoding")
        if not isinstance(d["entries"], list) or len(d["entries"]) > MAX_QUERY_ENTRIES:
            raise ProtocolError("invalid query entries")
        entries = []
        for item in d["entries"]:
            if not isinstance(item, list) or len(item) != 4:
                raise ProtocolError("invalid query entry")
            entries.append(QueryEntry(*item))
        result = WorkspaceQueryReply(d["query_id"], d["request_digest"], d["status"], content, d["eof"],
                                     d["size"], tuple(entries), d["next_offset"])
        if encode(result) != frame:
            raise ProtocolError("noncanonical workspace query reply")
        return result
    raise ProtocolError("unsupported broker message type")


def workspace_query_digest(query: WorkspaceQuery) -> str:
    return hashlib.sha256(encode(query)).hexdigest()
