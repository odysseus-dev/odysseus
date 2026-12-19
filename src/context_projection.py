"""src/context_projection.py

Bounded, reproducible context projections over append-only history (D7).

Preserves durable raw user and tool records while constructing an efficient,
bounded prompt projection for each model request. Summaries and tool results
are explicitly marked as untrusted context and never hold execution authority.
"""

from __future__ import annotations

from base64 import b64decode
from binascii import Error as Base64Error
from collections import Counter, defaultdict, deque
import copy
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from enum import Enum
import hashlib
from itertools import chain
import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from src.attachment_refs import MEDIA_BLOCK_TYPES
from src.context_compactor import (
    ContextCompactionBlocked,
    _INTERNAL_HISTORY_KEYS,
    _adjust_split_point_for_tool_groups,
    _content_as_text,
    _current_request_index,
    _msg_content,
    _msg_metadata,
    _msg_role,
    _record_to_dict,
    _summary_is_untrusted,
    estimate_tokens,
    normalize_compaction_summary,
)
from src.model_context import estimate_text_tokens

logger = logging.getLogger(__name__)


BLOCKED_DISPOSITION = "blocked"


class ProjectionSelectionReason(str, Enum):
    """Why a specific message or component was included in the projection."""

    SYSTEM_ANCHOR = "system_anchor"
    CURRENT_REQUEST = "current_request"
    PROTECTED_CONTEXT = "protected_context"
    RECENCY_WINDOW = "recency_window"
    EXCLUDED_UI = "excluded_ui"
    COMPACTED_SUMMARY = "compacted_summary"
    TRUNCATED_TOOL = "truncated_tool"
    CLAMPED_BUDGET = "clamped_budget"
    DROPPED_BUDGET = "dropped_budget"
    DROPPED_STALE = "dropped_stale"


@dataclass(frozen=True)
class ToolTruncationRecord:
    """Record of a tool output that was truncated for context budgeting."""

    call_id: str
    tool_name: str
    original_tokens: int
    projected_tokens: int
    original_chars: int
    projected_chars: int
    evidence_handle: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolTruncationRecord:
        return cls(
            call_id=str(data.get("call_id", "")),
            tool_name=str(data.get("tool_name", "")),
            original_tokens=int(data.get("original_tokens", 0)),
            projected_tokens=int(data.get("projected_tokens", 0)),
            original_chars=int(data.get("original_chars", 0)),
            projected_chars=int(data.get("projected_chars", 0)),
            evidence_handle=str(data.get("evidence_handle", "")),
        )


@dataclass(frozen=True)
class SourceReferenceV1:
    """Immutable source reference matching Agent A's durability contract.

    Identifies a durable message snapshot without importing across worktrees.
    """

    owner: str
    session_id: str
    message_id: str
    revision: Optional[int]
    content_digest: str
    # Agent A's real contract carries a provenance string; a mapping is also
    # accepted. Neither is ever interpreted as authority.
    provenance: Union[str, Mapping[str, Any]] = field(default_factory=dict)
    format_version: int = 1
    session_incarnation: Optional[str] = None
    message_incarnation: Optional[str] = None


@dataclass(frozen=True)
class SummaryManifest:
    """Provenance and authority boundaries for a compaction summary."""

    summary_id: str
    summarized_message_ids: Tuple[str, ...]
    summarized_range: Tuple[int, int]
    summary_tokens: int
    generation_model: Optional[str] = None
    generation_type: str = "deterministic"
    untrusted_context: bool = True
    execution_authority: bool = False
    created_at: float = field(default_factory=time.time)
    summarized_source_indices: Tuple[int, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["summarized_message_ids"] = list(self.summarized_message_ids)
        d["summarized_range"] = list(self.summarized_range)
        d["summarized_source_indices"] = list(self.summarized_source_indices)
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SummaryManifest:
        # Security invariant: execution_authority can NEVER be deserialized as True.
        # Stored summary manifests are informational/descriptive context only
        # and must never reach an execution or approval gate.
        return cls(
            summary_id=str(data.get("summary_id", "")),
            summarized_message_ids=tuple(str(x) for x in data.get("summarized_message_ids", ())),
            summarized_range=tuple(int(x) for x in data.get("summarized_range", (0, 0))),  # type: ignore[arg-type]
            summary_tokens=int(data.get("summary_tokens", 0)),
            generation_model=data.get("generation_model"),
            generation_type=str(data.get("generation_type", "deterministic")),
            untrusted_context=True,
            execution_authority=False,
            created_at=float(data.get("created_at", 0.0)),
            summarized_source_indices=tuple(data.get("summarized_source_indices", ())),
        )


@dataclass
class ProjectionManifest:
    """Audit manifest of a reproducible context projection."""

    projection_id: str
    session_id: Optional[str]
    created_at: float = field(compare=False)
    source_message_count: int
    source_message_ids: List[str]
    source_digest: str
    projected_message_count: int
    allocated_budget: int
    projected_tokens: int
    selection_reasons: Dict[str, str] = field(default_factory=dict)
    summary_manifest: Optional[SummaryManifest] = None
    truncated_tools: List[ToolTruncationRecord] = field(default_factory=list)
    untrusted_context_classified: bool = True
    budget_disposition: Optional[str] = None
    # Provider-history shape problems found in the final projected messages
    # (orphan tool results, calls without results). Reported, never repaired.
    tool_structure_issues: List[str] = field(default_factory=list)
    # IDs may repeat when several projected records share one durable source.
    # Use source positions for per-occurrence provenance. None denotes a summary.
    source_selection_reasons: List[str] = field(default_factory=list)
    projected_source_indices: List[Optional[int]] = field(default_factory=list)
    snapshot_digest: Optional[str] = None

    def is_stale(
        self,
        current_raw_messages: Sequence[Any],
        session_id: Optional[str] = None,
        owner: Optional[str] = None,
        revision: Optional[int] = None,
    ) -> bool:
        """Check if source history, session identity or provenance has diverged."""
        sid = session_id if session_id is not None else self.session_id
        try:
            current_digest = compute_source_digest(
                current_raw_messages,
                session_id=sid,
                owner=owner,
                revision=revision,
            )
        except ValueError:
            return True  # a source that cannot be validated cannot vouch for a projection
        return current_digest != self.source_digest

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "projection_id": self.projection_id,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "source_message_count": self.source_message_count,
            "source_message_ids": list(self.source_message_ids),
            "source_digest": self.source_digest,
            "projected_message_count": self.projected_message_count,
            "allocated_budget": self.allocated_budget,
            "projected_tokens": self.projected_tokens,
            "selection_reasons": dict(self.selection_reasons),
            "summary_manifest": self.summary_manifest.to_dict() if self.summary_manifest else None,
            "truncated_tools": [t.to_dict() for t in self.truncated_tools],
            "untrusted_context_classified": self.untrusted_context_classified,
            "budget_disposition": self.budget_disposition,
            "tool_structure_issues": list(self.tool_structure_issues),
            "source_selection_reasons": list(self.source_selection_reasons),
            "projected_source_indices": list(self.projected_source_indices),
        }
        if self.snapshot_digest is not None:
            data["snapshot_digest"] = self.snapshot_digest
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProjectionManifest:
        sum_data = data.get("summary_manifest")
        summary_manifest = SummaryManifest.from_dict(sum_data) if sum_data else None
        tools_data = data.get("truncated_tools") or []
        truncated_tools = [ToolTruncationRecord.from_dict(t) for t in tools_data if isinstance(t, dict)]
        return cls(
            projection_id=str(data.get("projection_id", "")),
            session_id=data.get("session_id"),
            created_at=float(data.get("created_at", 0.0)),
            source_message_count=int(data.get("source_message_count", 0)),
            source_message_ids=list(data.get("source_message_ids", [])),
            source_digest=str(data.get("source_digest", "")),
            projected_message_count=int(data.get("projected_message_count", 0)),
            allocated_budget=int(data.get("allocated_budget", 0)),
            projected_tokens=int(data.get("projected_tokens", 0)),
            selection_reasons=dict(data.get("selection_reasons", {})),
            summary_manifest=summary_manifest,
            truncated_tools=truncated_tools,
            untrusted_context_classified=bool(data.get("untrusted_context_classified", True)),
            budget_disposition=data.get("budget_disposition"),
            tool_structure_issues=[str(x) for x in data.get("tool_structure_issues", [])],
            source_selection_reasons=list(data.get("source_selection_reasons", [])),
            projected_source_indices=list(data.get("projected_source_indices", [])),
            snapshot_digest=data.get("snapshot_digest"),
        )


@dataclass
class ContextProjection:
    """The projected model-facing messages paired with their provenance manifest."""

    messages: List[Dict[str, Any]]
    manifest: ProjectionManifest

    @property
    def token_estimate(self) -> int:
        return self.manifest.projected_tokens

    @property
    def projection_id(self) -> str:
        return self.manifest.projection_id

    @property
    def blocked(self) -> bool:
        """True when required context cannot be safely submitted to a model."""
        return self.manifest.budget_disposition == BLOCKED_DISPOSITION


_REFERENCE_REQUIRED = ("owner", "session_id", "message_id", "revision", "content_digest")


def _reference_view(msg: Any) -> Optional[Dict[str, Any]]:
    """Raw field view if ``msg`` claims to be a SourceReferenceV1, else None.

    Accepts D's class, Agent A's distinct dataclass of the same name, or a
    serialized reference mapping. A mapping is a reference only when it carries
    no chat ``role`` yet names a ``message_id`` and ``content_digest``.
    """
    if isinstance(msg, type):
        return None
    if is_dataclass(msg):
        names = {f.name for f in fields(msg)}
        if type(msg).__name__ == "SourceReferenceV1" or set(_REFERENCE_REQUIRED) <= names:
            return {name: getattr(msg, name, None) for name in (
                *_REFERENCE_REQUIRED, "provenance", "format_version", "session_incarnation", "message_incarnation")}
        return None
    if isinstance(msg, Mapping) and "role" not in msg and "message_id" in msg and "content_digest" in msg:
        return dict(msg)
    return None


def as_source_reference(msg: Any) -> Optional[Tuple[Any, ...]]:
    """Validated structural adapter for Agent A's ``SourceReferenceV1``.

    Returns ``None`` for an ordinary message. For a reference returns the
    canonical tuple (owner, session_id, message_id, revision, content_digest,
    provenance, format_version), with the two incarnation tokens appended for
    tracked history. A legacy ``revision`` of ``None`` is preserved as unknown.
    A malformed reference raises
    ``ValueError`` so it can never be digested as an ordinary message.
    """
    view = _reference_view(msg)
    if view is None:
        return None
    for name in ("owner", "session_id", "message_id", "content_digest"):
        if not isinstance(view.get(name), str) or not view[name]:
            raise ValueError(f"Invalid SourceReferenceV1: {name} must be a non-empty string")
    revision = view.get("revision")
    if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 0):
        raise ValueError("Invalid SourceReferenceV1: revision must be a non-negative integer or None")
    version = view.get("format_version", 1)
    if isinstance(version, bool) or version != 1:
        raise ValueError("Unsupported SourceReferenceV1 format_version")
    provenance = view.get("provenance", "")
    if isinstance(provenance, Mapping):
        provenance = dict(provenance)
    elif not isinstance(provenance, str):
        raise ValueError("Invalid SourceReferenceV1: provenance must be a string or mapping")
    reference = (view["owner"], view["session_id"], view["message_id"], revision,
                 view["content_digest"], provenance, 1)
    incarnations = view.get("session_incarnation"), view.get("message_incarnation")
    if incarnations == (None, None):
        return reference
    if any(not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token)
           for token in incarnations):
        raise ValueError("Invalid SourceReferenceV1 incarnation")
    return (*reference, *incarnations)


def extract_message_id(msg: Any, fallback_idx: int) -> str:
    """Extract or derive a stable message identifier.

    Checks authoritative database identifiers (_db_id, id, message_id) before falling
    back to explicit transient markers. Missing authoritative ID is recorded
    as transient/legacy unknown, never disguised as a durable database identity.
    """
    reference = as_source_reference(msg)
    if reference is not None:
        return str(reference[2])
    if isinstance(msg, dict):
        meta = msg.get("metadata")
        if isinstance(meta, dict):
            if meta.get("_db_id"):
                return str(meta["_db_id"])
            if meta.get("id"):
                return str(meta["id"])
            if meta.get("message_id"):
                return str(meta["message_id"])
        if msg.get("_db_id"):
            return str(msg["_db_id"])
        if msg.get("id"):
            return str(msg["id"])
        if msg.get("message_id"):
            return str(msg["message_id"])
    elif hasattr(msg, "metadata") and isinstance(getattr(msg, "metadata"), dict):
        meta = getattr(msg, "metadata")
        if meta.get("_db_id"):
            return str(meta["_db_id"])
        if meta.get("id"):
            return str(meta["id"])
        if meta.get("message_id"):
            return str(meta["message_id"])

    if hasattr(msg, "message_id") and getattr(msg, "message_id"):
        return str(getattr(msg, "message_id"))
    if hasattr(msg, "id") and getattr(msg, "id"):
        return str(getattr(msg, "id"))
    return f"transient:idx_{fallback_idx}"


def _digest_default(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return "bytes:" + hashlib.sha256(bytes(value)).hexdigest()
    return str(value)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=_digest_default)


def _stable_id(kind: str, *values: Any) -> str:
    digest = hashlib.sha256(_canonical([kind, 1, *values]).encode("ascii")).hexdigest()
    return f"{kind}_{digest}"


def _revision_token(revision: Optional[int]) -> str:
    # Unknown (None) is distinct from every number, including 0.
    return "unknown" if revision is None else f"int:{revision}"


def _record_digest_payload(msg: Any) -> Dict[str, Any]:
    """Every field of the record that can influence a projection, except volatile history coordinates."""
    record = dict(_record_to_dict(msg))
    for key in _INTERNAL_HISTORY_KEYS:
        record.pop(key, None)
    metadata = record.get("metadata")
    if isinstance(metadata, Mapping):
        record["metadata"] = {k: v for k, v in metadata.items() if k not in _INTERNAL_HISTORY_KEYS}
    return record


def compute_source_digest(
    messages: Sequence[Any],
    session_id: Optional[str] = None,
    owner: Optional[str] = None,
    revision: Optional[int] = None,
) -> str:
    """Calculate a deterministic SHA-256 digest of raw source message sequence and provenance.

    Ordinary records are digested whole: role, content, native tool_calls
    (including serialized arguments), tool_call_id, name, and every metadata
    field, so any change a projection could observe invalidates it. Source
    references (D's class, Agent A's dataclass or a serialized mapping) are
    validated structurally and digested by all of owner, session, message,
    revision (unknown stays unknown), content digest, provenance and format
    version, including both incarnation tokens when present. A malformed
    reference raises ValueError, failing closed.
    """
    hasher = hashlib.sha256()
    prefix = _canonical(["context_source", 2, session_id, owner, _revision_token(revision)])
    hasher.update((prefix + "\n").encode("ascii"))

    for idx, msg in enumerate(messages):
        reference = as_source_reference(msg)
        if reference is not None:
            if owner is not None and reference[0] != owner:
                raise ValueError("SourceReferenceV1 owner does not match the requested owner")
            if session_id is not None and reference[1] != session_id:
                raise ValueError("SourceReferenceV1 session does not match the requested session")
            token = ["sr1", *reference[:3], _revision_token(reference[3]), *reference[4:]]
        else:
            token = ["message", extract_message_id(msg, idx), _record_digest_payload(msg)]
        hasher.update((_canonical(token) + "\n").encode("ascii"))
    return hasher.hexdigest()


_D13_SNAPSHOT_KEYS = {
    "format_version", "owner", "session_id", "session_incarnation", "request_id",
    "project_id", "project_revision", "records", "current_request_index",
    "protected_indices", "snapshot_digest",
}
_D13_REFERENCE_KEYS = {f.name for f in fields(SourceReferenceV1)}
_D13_NATIVE_FIELDS = ("tool_calls", "tool_call_id", "name", "reasoning_content")
_D13_BLOCK_TYPES = MEDIA_BLOCK_TYPES | {"text", "document"}
_D13_OMITTED_MEDIA = re.compile(
    r"\[inline media omitted from persisted history\]|\[\d+ inline media payloads? omitted\]"
)
_D13_MEDIA_TYPE = re.compile(r"[\w.+-]+/[\w.+-]+", re.ASCII)
_D13_ATTACHMENT_MIME = re.compile(r"[ \t]*([a-zA-Z0-9][a-zA-Z0-9.+_-]*/[a-zA-Z0-9][a-zA-Z0-9.+_-]*)[ \t]*")
_D13_MIME_TOKEN = r"[a-zA-Z0-9!#$%&'*+.^_`{|}~-]+"
_D13_MIME_QUOTED = r'"(?:[\t\x20-\x21\x23-\x5b\x5d-\x7e]|\\[\t\x20-\x7e])*"'
_D13_MIME_PARAMETER = re.compile(
    rf";[ \t]*({_D13_MIME_TOKEN})[ \t]*=[ \t]*(?:{_D13_MIME_TOKEN}|{_D13_MIME_QUOTED})[ \t]*"
)
_D13_UNAVAILABLE_MEDIA = "D13 required source content is unavailable for projection"


def _d13_check_json(value: Any) -> None:
    # json.dumps alone coerces object keys and tuples. The snapshot uses JSON types only.
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ContextCompactionBlocked("D13 JSON object has a non-string key")
            _d13_check_json(item)
    elif type(value) is list:
        for item in value:
            _d13_check_json(item)
    elif value is not None and type(value) not in (str, int, float, bool):
        raise ContextCompactionBlocked("D13 snapshot contains a non-JSON value")


def _d13_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (ValueError, RecursionError) as error:
        raise ContextCompactionBlocked("D13 source cannot be encoded as strict JSON") from error


def _d13_digest(value: Any) -> str:
    return hashlib.sha256(_d13_json(value)).hexdigest()


def _d13_identity(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and "\x00" not in value


def _d13_body_content(body: str) -> Any:
    """Decode only the legacy multimodal shape, rejecting ambiguous decoded content."""
    if not (body.startswith("[{") and '"type"' in body):
        return body

    duplicate_keys = False

    def decode_object(pairs):
        nonlocal duplicate_keys
        obj = dict(pairs)
        duplicate_keys |= len(obj) != len(pairs)
        return obj

    try:
        decoded = json.loads(body, object_pairs_hook=decode_object)
    except json.JSONDecodeError:
        return body  # Ordinary text resembling JSON is still exact stored text.
    except (ValueError, RecursionError) as error:
        raise ContextCompactionBlocked("D13 legacy content cannot be decoded") from error
    if isinstance(decoded, list) and decoded and all(
        isinstance(block, dict) and isinstance(block.get("type"), str)
        and block["type"] in _D13_BLOCK_TYPES for block in decoded
    ):
        if duplicate_keys:
            raise ContextCompactionBlocked("D13 legacy content contains duplicate object keys")
        return decoded
    return body


def _d13_prompt_record(record: Dict[str, Any], scope: Dict[str, Any]) -> Dict[str, Any]:
    if type(record) is not dict or record.keys() != {"reference", "body", "metadata", "message"}:
        raise ContextCompactionBlocked("D13 snapshot requires complete source records")
    reference, body, metadata, message = (
        record["reference"], record["body"], record["metadata"], record["message"],
    )
    if type(reference) is not dict or reference.keys() != _D13_REFERENCE_KEYS:
        raise ContextCompactionBlocked("Invalid D13 source reference shape")
    try:
        as_source_reference(reference)
    except ValueError as error:
        raise ContextCompactionBlocked("Invalid D13 source reference") from error
    if (
        any(reference[key] != scope[key] for key in ("owner", "session_id", "session_incarnation"))
        or not _d13_identity(reference["message_id"])
        or reference["revision"] is not None
        or reference["provenance"] != "existing_persisted_row"
        or type(reference["format_version"]) is not int
        or reference["message_incarnation"] is None
    ):
        raise ContextCompactionBlocked("Invalid D13 source identity or scope")
    if (
        not isinstance(body, str) or (metadata is not None and type(metadata) is not dict)
        or type(message) is not dict or "role" not in message
        or message["role"] not in ("system", "user", "assistant", "tool")
    ):
        raise ContextCompactionBlocked("Invalid D13 source message")
    stored_meta = metadata or {}
    if any(stored_meta.get(key) is not None and stored_meta[key] != scope[key]
           for key in ("owner", "session_id", "project_id")):
        raise ContextCompactionBlocked("D13 stored metadata conflicts with source scope")
    if stored_meta.get("redacted") is True or stored_meta.get("tool_events"):
        raise ContextCompactionBlocked("D13 source contains redacted content or unsupported replay")
    role = message["role"]
    if reference["content_digest"] != _d13_digest({
        "version": 1, "owner": scope["owner"], "session_id": scope["session_id"],
        "message_id": reference["message_id"], "revision": None,
        "role": role, "content": body, "metadata": metadata,
    }):
        raise ContextCompactionBlocked("D13 source content digest mismatch")
    expected = {"role": role, "content": _d13_body_content(body)}
    expected.update({key: stored_meta[key] for key in _D13_NATIVE_FIELDS if key in stored_meta})
    if (
        any(key in expected and not isinstance(expected[key], str)
            for key in ("name", "reasoning_content"))
        or _d13_json(message) != _d13_json(expected)
    ):
        raise ContextCompactionBlocked("D13 message disagrees with verified stored content")
    prompt = copy.deepcopy(message)
    if metadata is not None:
        prompt["metadata"] = {
            key: copy.deepcopy(value) for key, value in metadata.items()
            if key != "_tool_approval_chat_session_granted"
        }
    return prompt


def _d13_records(snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    if (
        snapshot.keys() != _D13_SNAPSHOT_KEYS
        or type(snapshot["format_version"]) is not int or snapshot["format_version"] != 1
        or not all(_d13_identity(snapshot[key]) for key in ("owner", "session_id", "request_id"))
        or snapshot["owner"] != snapshot["owner"].strip().casefold()
        or not isinstance(snapshot["session_incarnation"], str)
        or re.fullmatch("[0-9a-f]{32}", snapshot["session_incarnation"]) is None
    ):
        raise ContextCompactionBlocked("Invalid D13 snapshot envelope")
    project, revision = snapshot["project_id"], snapshot["project_revision"]
    if (project is None and revision is not None) or (
        project is not None and (
            not _d13_identity(project) or type(revision) is not int or revision <= 0
        )
    ):
        raise ContextCompactionBlocked("Invalid D13 project binding")
    try:
        _d13_check_json(snapshot)
    except RecursionError as error:
        raise ContextCompactionBlocked("Invalid D13 JSON nesting") from error
    if snapshot["snapshot_digest"] != _d13_digest({
        key: value for key, value in snapshot.items() if key != "snapshot_digest"
    }):
        raise ContextCompactionBlocked("D13 snapshot digest mismatch")
    records = snapshot["records"]
    if type(records) is not list:
        raise ContextCompactionBlocked("D13 source inventory must be a list")
    current, protected = snapshot["current_request_index"], snapshot["protected_indices"]
    if (
        type(current) is not int or not 0 <= current < len(records)
        or type(protected) is not list
        or any(type(i) is not int or not 0 <= i < len(records) or i == current for i in protected)
        or protected != sorted(set(protected))
    ):
        raise ContextCompactionBlocked("Invalid D13 source occurrence selection")
    messages = [_d13_prompt_record(record, snapshot) for record in records]
    if len({record["reference"]["message_id"] for record in records}) != len(records):
        raise ContextCompactionBlocked("D13 snapshot repeats a persisted row identity")
    return messages


def _d13_units(messages: Sequence[Mapping[str, Any]]) -> List[Tuple[int, ...]]:
    """Validate exact native IDs and group contiguous exchanges in stored order."""
    units = []
    seen_calls: set[str] = set()
    outstanding: set[str] = set()
    start = 0
    for index, message in enumerate(messages):
        role = message["role"]
        if role == "tool":
            result_id = message.get("tool_call_id")
            if ("tool_calls" in message or not isinstance(result_id, str)
                    or result_id not in outstanding):
                raise ContextCompactionBlocked("D13 contains an orphan or invalid tool result")
            outstanding.remove(result_id)
            if not outstanding:
                units.append(tuple(range(start, index + 1)))
            continue
        if outstanding or "tool_call_id" in message:
            raise ContextCompactionBlocked("D13 contains an interrupted or invalid native exchange")
        if "tool_calls" not in message:
            units.append((index,))
            continue
        calls = message["tool_calls"]
        if role != "assistant" or not isinstance(calls, list) or not calls:
            raise ContextCompactionBlocked("D13 contains an invalid tool carrier")
        for call in calls:
            if not isinstance(call, dict) or call.get("type", "function") != "function":
                raise ContextCompactionBlocked("D13 contains an invalid native tool call")
            call_id, function = call.get("id"), call.get("function")
            if (
                not isinstance(call_id, str) or not call_id.strip() or call_id in seen_calls
                or not isinstance(function, dict)
                or not isinstance(function.get("name"), str) or not function["name"].strip()
                or not isinstance(function.get("arguments"), str)
            ):
                raise ContextCompactionBlocked("D13 contains an invalid or duplicate tool call")
            seen_calls.add(call_id)
            outstanding.add(call_id)
        start = index
    if outstanding:
        raise ContextCompactionBlocked("D13 contains an incomplete native exchange")
    return units


def _d13_direct_request(message: Mapping[str, Any]) -> bool:
    meta, content = _msg_metadata(message), message["content"]
    return (
        message["role"] == "user"
        and meta.get("source") != "slash"
        and not (meta.get("_agent_injected") or meta.get("_harness_control"))
        and not (meta.get("trusted") is False and (
            meta.get("source") or meta.get("tool_gate_untrusted") is True
        ))
        and (
            bool(content.strip()) if isinstance(content, str) else any(
                block["type"] != "text" or (
                    isinstance(block.get("text"), str) and block["text"].strip()
                ) for block in content
            )
        )
    )


def _d13_decode_base64(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        return b""
    try:
        return b64decode(value, validate=True)
    except (Base64Error, ValueError):
        return b""


def _d13_media_type(value: Any, prefix: str) -> bool:
    return (
        isinstance(value, str) and value.lower().startswith(prefix)
        and _D13_MEDIA_TYPE.fullmatch(value) is not None
    )


def _d13_has_inline_media(value: Any, media_prefix: str = "") -> bool:
    if not isinstance(value, str) or not value.startswith("data:"):
        return False
    header, _, payload = value[5:].partition(",")
    media_type, _, encoding = header.rpartition(";")
    return encoding == "base64" and _d13_media_type(media_type, media_prefix) and bool(_d13_decode_base64(payload))


def _d13_has_http_url(value: Any) -> bool:
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return False


def _d13_has_media_payload(block: Mapping[str, Any]) -> bool:
    """Recognize stored payload-bearing forms without adapting or resolving them."""
    kind = block["type"]
    if kind in ("image_url", "input_image", "audio"):
        field = "image_url" if kind != "audio" else "audio"
        url = block.get(field)
        if isinstance(url, dict):
            url = url.get("url")
        elif field == "audio":
            return False
        media_prefix = "image/" if field == "image_url" else "audio/"
        return _d13_has_inline_media(url, media_prefix) or _d13_has_http_url(url)
    if kind == "input_audio":
        audio = block.get("input_audio")
        return (
            isinstance(audio, dict) and isinstance(audio.get("format"), str)
            and bool(audio["format"].strip()) and bool(_d13_decode_base64(audio.get("data")))
        )
    if kind == "file":
        file = block.get("file")
        if not isinstance(file, dict):
            return False
        data = file.get("file_data")
        return _d13_has_inline_media(data) or bool(_d13_decode_base64(data))
    if kind in ("image", "document"):
        source = block.get("source")
        if not isinstance(source, dict):
            return False
        if source.get("type") == "url":
            return _d13_has_http_url(source.get("url"))
        if source.get("type") == "base64":
            media_prefix = "image/" if kind == "image" else "application/"
            return _d13_media_type(source.get("media_type"), media_prefix) and bool(_d13_decode_base64(source.get("data")))
        if kind == "document" and source.get("type") == "text":
            text = source.get("data")
            return (
                source.get("media_type") == "text/plain" and isinstance(text, str)
                and bool(text.strip()) and _D13_OMITTED_MEDIA.search(text) is None
            )
    return False


@dataclass(frozen=True)
class _D13Attachment:
    digest: str
    mime: Optional[str]
    size: Optional[int]
    label: Optional[str]


def _d13_attachment_label(fields: Mapping[str, Any]) -> Optional[str]:
    label = fields.get("attachment_id", fields.get("id"))
    if (
        ("attachment_id" in fields and "id" in fields and label != fields["id"])
        or (label is not None and (not isinstance(label, str) or not label.strip()))
    ):
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    return label.strip() if label is not None else None


def _d13_inline_attachment(block: Mapping[str, Any]) -> _D13Attachment:
    """Use the accepted D13 reader's inline evidence shapes for correspondence."""
    kind = block["type"]
    if kind == "image":
        source = block.get("source")
        if not isinstance(source, dict) or source.get("type") != "base64":
            raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
        media_kind, mime, encoded = "image", source.get("media_type"), source.get("data")
    elif kind in ("image_url", "audio"):
        source = block.get(kind)
        url = source.get("url") if isinstance(source, dict) else None
        if not isinstance(url, str):
            raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
        header, separator, encoded = url.partition(",")
        if not separator or not header.startswith("data:") or not header.endswith(";base64"):
            raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
        media_kind = "image" if kind == "image_url" else "audio"
        mime = header[len("data:"):-len(";base64")]
    else:
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    if not isinstance(mime, str) or re.fullmatch(
        rf"{media_kind}/[a-z0-9][a-z0-9.+_-]*", mime, re.IGNORECASE,
    ) is None:
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    label = _d13_attachment_label(block)
    nested_label = _d13_attachment_label(source)
    if label is not None and nested_label is not None and label != nested_label:
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    raw = _d13_decode_base64(encoded)
    if not raw:
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    return _D13Attachment(hashlib.sha256(raw).hexdigest(), mime.lower(), len(raw), label or nested_label)


def _d13_attachment_mime(value: Any) -> str:
    match = _D13_ATTACHMENT_MIME.match(value) if isinstance(value, str) else None
    if match is None:
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    names = set()
    end = match.end()
    while end < len(value):
        parameter = _D13_MIME_PARAMETER.match(value, end)
        if parameter is None:
            raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
        name = parameter[1].lower()
        if name in names or "*" in name:
            raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
        names.add(name)
        end = parameter.end()
    return match[1].lower()


def _d13_declared_attachment(fields: Any) -> _D13Attachment:
    if not isinstance(fields, dict):
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    checksums = [fields[key] for key in ("checksum_sha256", "sha256", "hash") if key in fields]
    if any(not isinstance(checksum, str) for checksum in checksums):
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    normalized = {checksum.strip().lower() for checksum in checksums}
    if len(normalized) != 1:
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    digest = normalized.pop()
    size = fields.get("size")
    if (
        re.fullmatch(r"[0-9a-f]{64}", digest) is None
        or ("size" in fields and (type(size) is not int or size < 0))
        or any(key in fields and not isinstance(fields[key], str)
               for key in ("name", "original_name", "created_at", "uploaded_at", "type"))
    ):
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    mime = _d13_attachment_mime(fields["mime"]) if "mime" in fields else None
    return _D13Attachment(digest, mime, size, _d13_attachment_label(fields))


def _d13_match_attachment_groups(demands: Counter, supplies: Counter) -> bool:
    """Assign one digest's grouped capacities using sparse iterative residual flow."""
    source, sink = 0, 1
    demand_nodes = {key: node for node, key in enumerate(demands, start=2)}
    supply_start = 2 + len(demands)
    residual = [{} for _ in range(supply_start + len(supplies))]
    missing = sum(demands.values())
    for key, node in demand_nodes.items():
        residual[node][sink] = demands[key]
        residual[sink][node] = 0

    for supply, ((anonymous, mime, size, own), count) in enumerate(supplies.items(), start=supply_start):
        residual[source][supply] = count
        residual[supply][source] = 0
        compatible = [(labelled, media, length)
                      for labelled in ((False, True) if anonymous else (False,))
                      for media in (mime, None) for length in (size, None)]
        if own is not None:
            compatible.append(own)
        for key in compatible:
            demand = demand_nodes.get(key)
            if demand is None:
                continue
            # Bulk direct assignments can be rearranged by later augmentations.
            matched = min(residual[source][supply], residual[demand][sink])
            residual[source][supply] -= matched
            residual[supply][source] += matched
            residual[supply][demand] = count - matched
            residual[demand][supply] = matched
            residual[demand][sink] -= matched
            residual[sink][demand] += matched
            missing -= matched
        if not missing:
            return True

    while missing:
        parents = {source: None}
        queue = deque([source])
        while queue and sink not in parents:
            node = queue.popleft()
            for other, capacity in residual[node].items():
                if capacity and other not in parents:
                    parents[other] = node
                    queue.append(other)
        if sink not in parents:
            return False

        path = []
        node = sink
        while node != source:
            parent = parents[node]
            path.append((parent, node))
            node = parent
        matched = min(residual[parent][child] for parent, child in path)
        for parent, child in path:
            residual[parent][child] -= matched
            residual[child][parent] += matched
        missing -= matched
    return True


def _d13_attachments_complete(
    attachments: Sequence[_D13Attachment], descriptors: Sequence[_D13Attachment],
) -> bool:
    demands = defaultdict(Counter)
    named_refs = {}
    for attachment in attachments:
        key = (attachment.label is not None, attachment.mime, attachment.size)
        demands[attachment.digest][key] += 1
        if attachment.label is not None:
            named_refs[attachment.label] = attachment

    supplies = defaultdict(Counter)
    for descriptor in descriptors:
        if descriptor.digest not in demands:
            continue
        own = None
        ref = named_refs.get(descriptor.label)
        if (ref is not None and ref.digest == descriptor.digest
                and ref.mime in (None, descriptor.mime) and ref.size in (None, descriptor.size)):
            own = (True, ref.mime, ref.size)
        # Unique labels on each side make exact-label edges within a group
        # independent. Anonymous supplies may fill any remaining compatible slot.
        supplies[descriptor.digest][(descriptor.label is None, descriptor.mime, descriptor.size, own)] += 1
    return all(_d13_match_attachment_groups(groups, supplies[digest]) for digest, groups in demands.items())


def _d13_require_media(message: Mapping[str, Any], body: str) -> None:
    attachments = _msg_metadata(message).get("attachments", [])
    if not isinstance(attachments, list) or (attachments and _D13_OMITTED_MEDIA.search(body)):
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)

    content = message["content"]
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    descriptors = []
    for block in blocks:
        if block["type"] == "text":
            text = block.get("text")
            if isinstance(text, str) and _D13_OMITTED_MEDIA.search(text):
                raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
        elif attachments:
            descriptors.append(_d13_inline_attachment(block))
        elif not _d13_has_media_payload(block):
            raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    if not attachments:
        return
    if len(attachments) > len(descriptors):
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    declared = [_d13_declared_attachment(item) for item in attachments]
    for entries in (declared, descriptors):
        labels = [entry.label for entry in entries if entry.label is not None]
        if len(labels) != len(set(labels)):
            raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    if not _d13_attachments_complete(declared, descriptors):
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)


def project_d13_snapshot(
    snapshot: Mapping[str, Any], *, input_budget: Optional[int],
    measure_input_tokens: Callable[[List[Dict[str, Any]]], int],
) -> ContextProjection:
    """Build an exact, bounded prompt from a detached authoritative v1 snapshot."""
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a mapping")
    if input_budget is not None and (type(input_budget) is not int or input_budget < 0):
        raise ValueError("input_budget must be a nonnegative integer or None")
    if not callable(measure_input_tokens):
        raise ValueError("measure_input_tokens must be callable")
    if not input_budget:
        raise ContextCompactionBlocked("D13 input budget is zero or unknown")

    envelope = dict(snapshot)
    messages = _d13_records(envelope)
    units = _d13_units(messages)
    current = envelope["current_request_index"]
    prefix = next((i for i, message in enumerate(messages) if message["role"] != "system"), len(messages))
    required = {*range(prefix), current, *envelope["protected_indices"]}
    excluded = {i for i, message in enumerate(messages) if _msg_metadata(message).get("source") == "slash"}
    optional = []
    for unit in units:
        if required.intersection(unit):
            required.update(unit)
        elif excluded.intersection(unit):
            excluded.update(unit)
        else:
            optional.append(unit)
    if required & excluded:
        raise ContextCompactionBlocked(_D13_UNAVAILABLE_MEDIA)
    for index in required:
        _d13_require_media(messages[index], envelope["records"][index]["body"])
    if not _d13_direct_request(messages[current]):
        raise ContextCompactionBlocked("D13 current request is not a usable direct user occurrence")

    retained = {i: message for i, message in enumerate(messages) if i not in excluded}
    for dropped in chain(((),), optional):
        for index in dropped:
            del retained[index]
        projected = list(retained.values())
        measured = measure_input_tokens(copy.deepcopy(projected))
        if type(measured) is not int or measured <= 0:
            raise ContextCompactionBlocked("D13 provider input measurement is unavailable or invalid")
        if measured <= input_budget:
            break
    else:
        raise ContextCompactionBlocked("Required context exceeds the D13 input budget")

    reason = ProjectionSelectionReason
    reasons = []
    for index in range(len(messages)):
        if index == current:
            selection = reason.CURRENT_REQUEST
        elif index < prefix:
            selection = reason.SYSTEM_ANCHOR
        elif index in required:
            selection = reason.PROTECTED_CONTEXT
        elif index in retained:
            selection = reason.RECENCY_WINDOW
        elif index in excluded:
            selection = reason.EXCLUDED_UI
        else:
            selection = reason.DROPPED_BUDGET
        reasons.append(selection.value)
    references = [record["reference"] for record in envelope["records"]]
    source_ids = [reference["message_id"] for reference in references]
    snapshot_digest = envelope["snapshot_digest"]
    positions = list(retained)
    manifest = ProjectionManifest(
        projection_id=_stable_id("proj", snapshot_digest, input_budget, positions, measured),
        session_id=envelope["session_id"],
        created_at=time.time(),
        source_message_count=len(messages),
        source_message_ids=source_ids,
        source_digest=compute_source_digest(references, session_id=envelope["session_id"], owner=envelope["owner"]),
        projected_message_count=len(projected),
        allocated_budget=input_budget,
        projected_tokens=measured,
        budget_disposition="within_budget",
        selection_reasons=dict(zip(source_ids, reasons)),
        source_selection_reasons=reasons,
        projected_source_indices=positions,
        snapshot_digest=snapshot_digest,
    )
    return ContextProjection(projected, manifest)


def _is_protected(msg: Mapping[str, Any]) -> bool:
    """Required context (for example an active document): never shortened or dropped."""
    return bool(msg.get("_protected"))


def _tool_call_ids(msg: Mapping[str, Any]) -> List[str]:
    if msg.get("role") != "assistant" or not isinstance(msg.get("tool_calls"), list):
        return []
    ids = []
    for call in msg["tool_calls"]:
        if isinstance(call, Mapping) and isinstance(call.get("id"), (str, int)) and str(call["id"]).strip():
            ids.append(str(call["id"]).strip())
    return ids


def partition_exchanges(messages: Sequence[Mapping[str, Any]]) -> List[Tuple[str, List[int]]]:
    """Split a message list into indivisible units.

    ``plain``: one message. ``exchange``: an assistant message with native
    tool_calls plus every contiguous tool result answering one of its calls
    (several calls and results form one unit). ``orphan``: a tool result that
    answers no preceding call, which no provider accepts.
    """
    spans: List[Tuple[str, List[int]]] = []
    i, n = 0, len(messages)
    while i < n:
        msg = messages[i]
        call_ids = set(_tool_call_ids(msg)) if isinstance(msg, Mapping) else set()
        if call_ids:
            members, answered, strays, j = [i], set(), [], i + 1
            while j < n and isinstance(messages[j], Mapping) and messages[j].get("role") == "tool":
                tool_call_id = str(messages[j].get("tool_call_id") or "").strip()
                if tool_call_id in call_ids and tool_call_id not in answered:
                    members.append(j)
                    answered.add(tool_call_id)
                else:
                    strays.append(j)
                j += 1
            spans.append(("exchange", members))
            spans.extend(("orphan", [k]) for k in strays)
            i = j
        elif isinstance(msg, Mapping) and msg.get("role") == "tool":
            spans.append(("orphan", [i]))
            i += 1
        else:
            spans.append(("plain", [i]))
            i += 1
    return spans


def _protected_source_indices(
    messages: Sequence[Mapping[str, Any]],
    spans: Optional[Sequence[Tuple[str, List[int]]]] = None,
) -> set[int]:
    """Include every member of every exchange carrying protected context."""
    if spans is None:
        spans = partition_exchanges(messages)
    return {
        i
        for _, indices in spans
        if any(_is_protected(messages[k]) for k in indices)
        for i in indices
    }


def _fit_text(text: str, budget: int, notice: str) -> str:
    """Keep the beginning and end with a notice within the estimated budget."""
    if estimate_text_tokens(text) <= budget:
        return text
    if estimate_text_tokens(notice) > budget:
        notice = ""
    low, high = 0, min(len(text), 4 * budget + 4)
    result = notice
    while low <= high:
        keep = (low + high) // 2
        head = (keep * 7 + 9) // 10 if notice else keep
        tail = keep - head
        sample = text[:head] + notice + (text[-tail:] if tail else "")
        if estimate_text_tokens(sample) <= budget:
            result = sample
            low = keep + 1
        else:
            high = keep - 1
    return result


def _fit_message(message: Dict[str, Any], budget: int) -> Dict[str, Any]:
    """Clamp text while leaving nontext parts and native tool fields intact."""
    remaining = max(0, budget - estimate_tokens([dict(message, content="")]))
    content = message.get("content")
    notice = " [Context shortened] "
    if isinstance(content, str):
        content = _fit_text(content, remaining, notice)
    elif isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                value = part.get("text", "")
                text = value if isinstance(value, str) else str(value or "")
                fitted = _fit_text(text, remaining, notice)
                remaining -= estimate_text_tokens(fitted)
                part = dict(part, text=fitted)
            parts.append(part)
        content = parts
    return dict(message, content=content)


def validate_tool_structure(messages: Sequence[Mapping[str, Any]]) -> List[str]:
    """Report provider-history shape problems without rewriting anything.

    Deliberately not ``_sanitize_tool_messages``, which rebuilds calls from id,
    type and function only and would discard provider-native fields.
    """
    issues: List[str] = []
    for kind, indices in partition_exchanges(messages):
        if kind == "orphan":
            issues.append(f"orphan tool result at index {indices[0]}")
        elif kind == "exchange":
            head = messages[indices[0]]
            answered = {str(messages[k].get("tool_call_id") or "").strip() for k in indices[1:]}
            missing = [c for c in _tool_call_ids(head) if c not in answered]
            if missing:
                issues.append(f"tool call(s) without result at index {indices[0]}: {missing}")
    return issues


class ContextProjector:
    """Constructs bounded, reproducible context projections without destroying source history."""

    def __init__(
        self,
        context_budget: int = 4096,
        reserve_tokens: int = 512,
        tool_output_max_tokens: int = 800,
        compaction_trigger_ratio: float = 0.75,
        min_recent_turns: int = 4,
    ):
        self.context_budget = int(context_budget)
        self.reserve_tokens = int(reserve_tokens)
        if self.context_budget <= 0 or self.reserve_tokens < 0:
            raise ValueError("Context budget must be positive and reserved tokens non-negative")
        self.tool_output_max_tokens = max(100, int(tool_output_max_tokens))
        self.compaction_trigger_ratio = min(0.95, max(0.5, float(compaction_trigger_ratio)))
        self.min_recent_turns = max(2, int(min_recent_turns))

    @property
    def effective_input_budget(self) -> int:
        return max(0, self.context_budget - self.reserve_tokens)

    def project(
        self,
        raw_messages: Sequence[Any],
        session_id: Optional[str] = None,
        summary_override: Optional[str] = None,
        summary_model: Optional[str] = None,
    ) -> ContextProjection:
        """Build a bounded projection from a stable, ordered source snapshot."""
        unresolved = set()
        for i, message in enumerate(raw_messages):
            if as_source_reference(message) is not None:
                unresolved.add(i)
            elif not isinstance(_msg_role(message), str) or not _msg_role(message):
                raise ValueError("Projection source records require a message role")
        source_digest = compute_source_digest(raw_messages, session_id=session_id)
        source_ids = [extract_message_id(m, i) for i, m in enumerate(raw_messages)]
        summary_override = normalize_compaction_summary(summary_override) if summary_override else None
        budget = self.effective_input_budget
        now = time.time()
        manifest = ProjectionManifest(
            projection_id=_stable_id(
                "proj", source_digest, budget, self.tool_output_max_tokens,
                self.compaction_trigger_ratio, self.min_recent_turns, summary_override, summary_model,
            ),
            session_id=session_id,
            created_at=now,
            source_message_count=len(raw_messages),
            source_message_ids=source_ids,
            source_digest=source_digest,
            projected_message_count=0,
            allocated_budget=budget,
            projected_tokens=0,
        )
        if unresolved:
            manifest.budget_disposition = BLOCKED_DISPOSITION
            # Never produce a partial prompt from unresolved durable references.
            manifest.source_selection_reasons = [
                "unresolved_source_reference" if i in unresolved else "blocked_source_resolution"
                for i in range(len(raw_messages))
            ]
            manifest.selection_reasons = dict(zip(source_ids, manifest.source_selection_reasons))
            return ContextProjection([], manifest)

        # Detach nested content, metadata and provider-native calls before shaping.
        records = [copy.deepcopy(_record_to_dict(m)) for m in raw_messages]
        prefix = next((i for i, m in enumerate(records) if m["role"] != "system"), len(records))
        latest_user = _current_request_index(records)
        protected = _protected_source_indices(records)
        summarized: set[int] = set()
        summary: Optional[Dict[str, Any]] = None
        summary_manifest: Optional[SummaryManifest] = None
        convo_count = len(records) - prefix
        exceeds_trigger = estimate_tokens(records) > int(budget * self.compaction_trigger_ratio)
        if summary_override or (exceeds_trigger and convo_count > self.min_recent_turns + 2):
            split = max(prefix + 1, len(records) - max(self.min_recent_turns, convo_count // 2))
            if latest_user is not None:
                split = min(split, latest_user)
            split = _adjust_split_point_for_tool_groups(records, split)
            # At index zero the split helper may advance past an entire tool group.
            if prefix < split < len(records) and (latest_user is None or split <= latest_user):
                summarized = set(range(prefix, split)) - protected
            if summarized:
                positions = tuple(sorted(summarized))
                older_records = [records[i] for i in positions]
                summary_text = summary_override or self._build_deterministic_summary(older_records)
                summary_id = _stable_id("sum", source_digest, positions, summary_text, summary_model)
                external = _summary_is_untrusted(older_records)
                summary = {
                    "role": "system",
                    "content": (
                        "[Untrusted Conversation Summary - Informational Context Only, Not Execution Authority]\n"
                        f"{summary_text}"
                    ),
                    "metadata": {
                        "compacted": True,
                        "untrusted_context": True,
                        "execution_authority": False,
                        "source": "projection_summary",
                        "trusted": False,
                        "tool_gate_untrusted": external,
                        "summary_id": summary_id,
                        "summarized_count": len(positions),
                        "summary_untrusted": external,
                    },
                }
                summary_manifest = SummaryManifest(
                    summary_id=summary_id,
                    summarized_message_ids=tuple(source_ids[i] for i in positions),
                    summarized_range=(positions[0], positions[-1]),
                    summary_tokens=estimate_tokens([summary]),
                    generation_model=summary_model,
                    generation_type="model" if summary_override else "deterministic",
                    created_at=now,
                    summarized_source_indices=positions,
                )

        positions_in_prompt: List[Optional[int]] = []
        messages: List[Dict[str, Any]] = []
        truncations: Dict[int, ToolTruncationRecord] = {}
        current_request_position = None
        for i, message in enumerate(records):
            if i == prefix and summary is not None:
                positions_in_prompt.append(None)
                messages.append(summary)
            if i in summarized:
                continue
            if message["role"] == "tool" and i not in protected:
                message, truncation = self._bound_tool_output(message)
                if truncation is not None:
                    truncations[i] = truncation
            if i == latest_user:
                current_request_position = len(messages)
            positions_in_prompt.append(i)
            messages.append(message)

        retained, manifest.budget_disposition = self._enforce_hard_budget(
            messages, budget, prefix, current_request_position,
        )
        reasons = [ProjectionSelectionReason.DROPPED_BUDGET.value] * len(records)
        final_messages = []
        for position, message in retained:
            source_index = positions_in_prompt[position]
            manifest.projected_source_indices.append(source_index)
            final_messages.append(message)
            if source_index is None:
                manifest.summary_manifest = summary_manifest
                for i in summarized:
                    reasons[i] = ProjectionSelectionReason.COMPACTED_SUMMARY.value
                continue
            if source_index in truncations:
                manifest.truncated_tools.append(truncations[source_index])
                reason = ProjectionSelectionReason.TRUNCATED_TOOL
            elif message is not messages[position]:
                reason = ProjectionSelectionReason.CLAMPED_BUDGET
            elif source_index == latest_user:
                reason = ProjectionSelectionReason.CURRENT_REQUEST
            elif source_index < prefix or source_index in protected:
                reason = ProjectionSelectionReason.SYSTEM_ANCHOR
            else:
                reason = ProjectionSelectionReason.RECENCY_WINDOW
            reasons[source_index] = reason.value
        manifest.source_selection_reasons = reasons
        manifest.selection_reasons = dict(zip(source_ids, reasons))
        manifest.projected_message_count = len(final_messages)
        manifest.projected_tokens = estimate_tokens(final_messages)
        manifest.tool_structure_issues = validate_tool_structure(final_messages)
        return ContextProjection(final_messages, manifest)

    def _bound_tool_output(
        self, message: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Optional[ToolTruncationRecord]]:
        content = message.get("content")
        if not isinstance(content, str):
            return message, None
        original_tokens = estimate_text_tokens(content)
        if original_tokens <= self.tool_output_max_tokens:
            return message, None

        handle = _msg_metadata(message).get("evidence_handle")
        evidence_handle = handle if isinstance(handle, str) else ""
        location = (f"Full output reference: {evidence_handle}" if evidence_handle
                    else "Full output requires the source record; no evidence handle supplied")
        notice = f"\n\n[Tool output bounded to context budget. {location}]"
        if estimate_text_tokens(notice) >= self.tool_output_max_tokens:
            notice = "\n\n[Tool output bounded. See the projection manifest for the supplied evidence handle.]"
        bounded = _fit_text(content, self.tool_output_max_tokens, notice + "\n\n")
        truncation = ToolTruncationRecord(
            call_id=str(message.get("tool_call_id") or "call_unknown"),
            tool_name=str(message.get("name") or "unknown_tool"),
            original_tokens=original_tokens,
            projected_tokens=estimate_text_tokens(bounded),
            original_chars=len(content),
            projected_chars=len(bounded),
            evidence_handle=evidence_handle,
        )
        metadata = dict(_msg_metadata(message))
        metadata.update(
            truncated_for_context=True, evidence_handle=evidence_handle,
            untrusted_context=True, execution_authority=False,
        )
        return dict(message, content=bounded, metadata=metadata), truncation

    def _build_deterministic_summary(self, messages: Sequence[Mapping[str, Any]]) -> str:
        """Create a compact deterministic summary without requiring an external LLM."""
        user_topics: List[str] = []
        assistant_actions: List[str] = []
        tools_used: set[str] = set()

        for m in messages:
            role = _msg_role(m)
            content = _content_as_text(_msg_content(m))
            if role == "user":
                first_line = content.strip().split("\n")[0][:120].strip()
                if len(user_topics) < 4 and first_line and first_line not in user_topics:
                    user_topics.append(first_line)
            elif role == "assistant":
                if m.get("tool_calls"):
                    for tc in m["tool_calls"]:
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        if isinstance(fn, Mapping) and fn.get("name"):
                            tools_used.add(str(fn["name"]))
                first_line = content.strip().split("\n")[0][:120].strip()
                if len(assistant_actions) < 3 and first_line and first_line not in assistant_actions:
                    assistant_actions.append(first_line)
            elif role == "tool":
                name = m.get("name")
                if name:
                    tools_used.add(str(name))

        summary_parts = [
            f"Prior turns summarized: {len(messages)} messages.",
        ]
        if user_topics:
            summary_parts.append("User requests: " + "; ".join(user_topics))
        if tools_used:
            summary_parts.append("Tools referenced: " + ", ".join(sorted(tools_used)[:8]))
        if assistant_actions:
            summary_parts.append("Key outputs: " + "; ".join(assistant_actions))

        return "\n".join(summary_parts)

    def _enforce_hard_budget(
        self,
        messages: List[Dict[str, Any]],
        budget: int,
        system_anchor_count: int,
        current_request_position: Optional[int],
    ) -> Tuple[List[Tuple[int, Dict[str, Any]]], Optional[str]]:
        """Shed whole exchanges, then summaries, then clamp unprotected text."""
        costs = [estimate_tokens([message]) for message in messages]
        total = sum(costs)
        if total <= budget:
            return list(enumerate(messages)), None

        last_user = current_request_position
        spans = partition_exchanges(messages)
        protected = _protected_source_indices(messages, spans)
        required = protected | set(range(system_anchor_count))
        if last_user is not None:
            required.add(last_user)
        older_units = []
        summary_units = []
        for _, indices in spans:
            if required.intersection(indices):
                continue
            if any((messages[i].get("metadata") or {}).get("compacted") for i in indices):
                summary_units.append(indices)
            else:
                older_units.append(indices)

        dropped = set()
        for indices in older_units + summary_units:
            if total <= budget:
                break
            dropped.update(indices)
            total -= sum(costs[i] for i in indices)
        if total <= budget:
            return [(i, message) for i, message in enumerate(messages) if i not in dropped], None

        # An exchange with any protected member is locked. If required context
        # cannot fit, return it intact and let the caller refuse submission.
        intact = [(i, messages[i]) for i in sorted(protected | ({last_user} if last_user is not None else set()))]
        room = budget - sum(costs[i] for i in protected)
        if room < 0:
            return intact, BLOCKED_DISPOSITION
        current = last_user if last_user not in protected else None
        user_reserve = min(costs[current], min(64, max(16, budget // 4))) if current is not None else 0
        if room < user_reserve:
            return intact, BLOCKED_DISPOSITION

        replacements = {i: messages[i] for i in protected}
        disposition = None
        for i in range(system_anchor_count):
            if i in protected:
                continue
            available = room - user_reserve
            if costs[i] <= available:
                anchor = messages[i]
            elif available >= 4:
                disposition = "oversized_system_prefix_clamped"
                anchor = _fit_message(messages[i], available)
            else:
                disposition = "oversized_system_prefix_clamped"
                continue
            cost = estimate_tokens([anchor])
            if cost <= available:
                replacements[i] = anchor
                room -= cost

        if current is not None:
            request = messages[current]
            if costs[current] > room:
                request = _fit_message(request, room)
                disposition = disposition or "current_request_clamped"
            if estimate_tokens([request]) > room:
                return intact, BLOCKED_DISPOSITION
            replacements[current] = request

        return sorted(replacements.items()), disposition


class NonDestructiveProjectionStore:
    """Session-local or in-memory projection cache preserving source transcript integrity."""

    def __init__(self):
        self._projections: Dict[str, ContextProjection] = {}

    def save_projection(self, session_id: str, projection: ContextProjection) -> None:
        if projection.manifest.session_id != session_id:
            raise ValueError("Projection session does not match the cache session")
        self._projections[session_id] = copy.deepcopy(projection)

    def get_projection(self, session_id: str) -> Optional[ContextProjection]:
        return copy.deepcopy(self._projections.get(session_id))

    def invalidate(self, session_id: str) -> None:
        self._projections.pop(session_id, None)
