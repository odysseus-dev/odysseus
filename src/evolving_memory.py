"""src/evolving_memory.py

Versioned, provenance-tracked evolving personal memory system (D8).

Supports local-first user, project, episodic, and procedural knowledge with:
- Strict source provenance and confidence tracking
- Versioned corrections (user correction outranks weaker extraction)
- Non-destructive contradiction preservation
- Explicit tombstoning and deletion
- Owner and project scope isolation
- Stale vector index defense (tombstoned knowledge is never resurrected)
- Deterministic local keyword fallback retrieval (zero cloud/GPU dependency)
- Policy-neutral privacy controls (automatic learning disabled by default)

Writer-concurrency contract (supported behavior, not a recommendation):

* The primary JSON file is the sole memory authority. Any number of store
  instances, threads and processes on one POSIX host may share one data
  directory. Every mutation takes an exclusive advisory ``flock`` on
  ``<storage file>.lock``, reloads the durable file strictly *inside* that lock,
  validates every precondition against that fresh state, writes a temp file,
  fsyncs it, atomically replaces the store and fsyncs the directory, then
  publishes. A stale instance therefore applies its change on top of current
  state; it can never replace it. ``reload()`` alone is not the mechanism.
* Reads refresh when the durable file's signature changes, so a stale instance
  stops serving what another instance deleted.
* A tombstone in the durable ledger is authoritative over any entry record,
  keyword retrieval, vector hit, listing, import and reindex path.
* Unsupported, and failing closed rather than degrading: non-POSIX hosts (no
  qualified cross-process lock), network filesystems with unreliable ``flock``,
  and writers that do not use this class. A primary file that is corrupt,
  unsupported, or that disappears after being loaded raises
  ``MemoryStoreUnreadable``; the existing bytes are never replaced.
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
import functools
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
import uuid

try:  # POSIX advisory locking; absence fails writes closed, never silently.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

from src.memory import (
    MemoryStoreUnreadable,
    get_text_similarity,
    tokenize,
)

logger = logging.getLogger(__name__)

ENVELOPE_VERSION = 1
DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0


class MemoryStoreBusy(MemoryStoreUnreadable):
    """The cross-process writer lock could not be acquired within its bound."""


class MemoryType(str, Enum):
    """Classification of knowledge item."""

    USER_PROFILE = "user_profile"   # Identity, background, personal bio
    PREFERENCE = "preference"       # Likes, dislikes, tool/environment preferences
    FACT = "fact"                   # General semantic facts
    EPISODIC = "episodic"           # Interaction events, timestamps, specific occurrences
    PROCEDURAL = "procedural"       # Instructions, workflows, conventions, skills
    PROJECT = "project"             # Project-specific paths, conventions, architectural rules


class MemoryScope(str, Enum):
    """Visibility boundary of a memory entry."""

    USER = "user"           # Scoped to owner across all projects
    PROJECT = "project"     # Scoped to owner + specific project_id
    SESSION = "session"     # Transient to one session
    GLOBAL = "global"       # System-level, read-only


class MemoryStatus(str, Enum):
    """Lifecycle status of a memory entry."""

    ACTIVE = "active"           # Current, valid, retrievable
    SUPERSEDED = "superseded"   # Replaced by a newer version or explicit correction
    TOMBSTONED = "tombstoned"   # Explicitly deleted; must NEVER be returned
    DISPUTED = "disputed"       # Contradicted by competing evidence with no resolution yet


class MemorySourceType(str, Enum):
    """Source origin determining confidence and authority."""

    USER_EXPLICIT = "user_explicit"       # User directly provided or corrected (confidence=1.0)
    AGENT_EXTRACTED = "agent_extracted"   # Inferred by agent from dialogue (confidence < 1.0)
    PROCEDURAL_LEARNED = "procedural_learned"  # Learned procedural pattern
    SYSTEM_MIGRATED = "system_migrated"   # Imported from legacy store without provenance
    CONSOLIDATED = "consolidated"         # Cleaned/deduplicated by consolidation review


@dataclass
class MemoryProvenance:
    """Detailed audit origin for a memory record."""

    source_type: MemorySourceType
    confidence: float = 1.0
    source_session_id: Optional[str] = None
    source_message_id: Optional[str] = None
    source_action_id: Optional[str] = None
    observed_at: float = field(default_factory=time.time)
    recorded_at: float = field(default_factory=time.time)
    evidence_text: Optional[str] = None
    source_actor: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_type": self.source_type.value,
            "confidence": self.confidence,
            "source_session_id": self.source_session_id,
            "source_message_id": self.source_message_id,
            "source_action_id": self.source_action_id,
            "observed_at": self.observed_at,
            "recorded_at": self.recorded_at,
            "evidence_text": self.evidence_text,
            "source_actor": self.source_actor,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> MemoryProvenance:
        st_val = data.get("source_type", MemorySourceType.SYSTEM_MIGRATED.value)
        try:
            st = MemorySourceType(st_val)
        except ValueError:
            st = MemorySourceType.SYSTEM_MIGRATED

        return cls(
            source_type=st,
            confidence=float(data.get("confidence", 1.0)),
            source_session_id=data.get("source_session_id"),
            source_message_id=data.get("source_message_id"),
            source_action_id=data.get("source_action_id"),
            observed_at=float(data.get("observed_at", 0.0)),
            recorded_at=float(data.get("recorded_at", 0.0)),
            evidence_text=data.get("evidence_text"),
            source_actor=data.get("source_actor"),
        )


@dataclass
class VersionedMemoryEntry:
    """Cohesive, versioned memory record."""

    id: str
    text: str
    memory_type: MemoryType
    scope: MemoryScope
    owner: str
    provenance: MemoryProvenance
    project_id: Optional[str] = None
    version: int = 1
    status: MemoryStatus = MemoryStatus.ACTIVE
    supersedes_id: Optional[str] = None
    superseded_by: Optional[str] = None
    conflicting_ids: List[str] = field(default_factory=list)
    tombstone_info: Optional[Dict[str, Any]] = None
    pinned: bool = False
    uses: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def is_retrievable_for(self, owner: Optional[str], project_id: Optional[str] = None) -> bool:
        """Check if entry is live and visible to caller."""
        if not isinstance(owner, str) or not owner or not self.owner:
            return False
        if self.status != MemoryStatus.ACTIVE:
            return False
        if owner is not None and self.owner != owner:
            return False
        if self.scope == MemoryScope.PROJECT:
            if self.project_id != project_id:
                return False
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "memory_type": self.memory_type.value,
            "scope": self.scope.value,
            "owner": self.owner,
            "project_id": self.project_id,
            "version": self.version,
            "status": self.status.value,
            "provenance": self.provenance.to_dict(),
            "supersedes_id": self.supersedes_id,
            "superseded_by": self.superseded_by,
            "conflicting_ids": list(self.conflicting_ids),
            "tombstone_info": dict(self.tombstone_info) if self.tombstone_info else None,
            "pinned": self.pinned,
            "uses": self.uses,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> VersionedMemoryEntry:
        prov_data = data.get("provenance") or {}
        prov = MemoryProvenance.from_dict(prov_data)

        mt_val = data.get("memory_type", MemoryType.FACT.value)
        try:
            mt = MemoryType(mt_val)
        except ValueError:
            mt = MemoryType.FACT

        sc_val = data.get("scope", MemoryScope.USER.value)
        try:
            sc = MemoryScope(sc_val)
        except ValueError:
            sc = MemoryScope.USER

        st_val = data.get("status", MemoryStatus.ACTIVE.value)
        try:
            st = MemoryStatus(st_val)
        except ValueError:
            st = MemoryStatus.ACTIVE

        return cls(
            id=str(data.get("id", uuid.uuid4().hex)),
            text=str(data.get("text", "")),
            memory_type=mt,
            scope=sc,
            owner=str(data.get("owner", "")),
            provenance=prov,
            project_id=data.get("project_id"),
            version=int(data.get("version", 1)),
            status=st,
            supersedes_id=data.get("supersedes_id"),
            superseded_by=data.get("superseded_by"),
            conflicting_ids=list(data.get("conflicting_ids", [])),
            tombstone_info=data.get("tombstone_info"),
            pinned=bool(data.get("pinned", False)),
            uses=int(data.get("uses", 0)),
            metadata=dict(data.get("metadata", {})),
            created_at=float(data.get("created_at", time.time())),
            updated_at=float(data.get("updated_at", time.time())),
        )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any, minimum: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _optional_str(value: Any) -> bool:
    return value is None or isinstance(value, str)


def parse_persisted_entry(item: Any) -> VersionedMemoryEntry:
    """Strictly validate one persisted entry; never coerce an unknown value.

    ``VersionedMemoryEntry.from_dict`` stays lenient for non-persisted callers,
    but turning an unrecognized persisted ``status`` into ACTIVE would revive
    deleted knowledge, so the durable loader validates before constructing.
    """
    _require(isinstance(item, dict), "entry must be an object")
    for key in ("id", "text", "owner", "memory_type", "scope", "status", "provenance", "version"):
        _require(key in item, f"entry is missing '{key}'")
    _require(isinstance(item["id"], str) and bool(item["id"]), "entry id must be a non-empty string")
    _require(isinstance(item["text"], str), "entry text must be a string")
    _require(isinstance(item["owner"], str), "entry owner must be a string")
    for key, enum in (("memory_type", MemoryType), ("scope", MemoryScope), ("status", MemoryStatus)):
        _require(isinstance(item[key], str) and item[key] in {m.value for m in enum},
                 f"entry {key} is not a supported value")
    _require(_is_int(item["version"], 1), "entry version must be a positive integer")
    provenance = item["provenance"]
    _require(isinstance(provenance, dict), "entry provenance must be an object")
    _require(provenance.get("source_type") in {m.value for m in MemorySourceType},
             "provenance source_type is not a supported value")
    _require(_is_number(provenance.get("confidence", 1.0)) and 0.0 <= provenance.get("confidence", 1.0) <= 1.0,
             "provenance confidence must be a number in [0, 1]")
    for key in ("observed_at", "recorded_at"):
        _require(_is_number(provenance.get(key, 0.0)), f"provenance {key} must be a finite number")
    for key in ("source_session_id", "source_message_id", "source_action_id", "evidence_text", "source_actor"):
        _require(_optional_str(provenance.get(key)), f"provenance {key} must be a string or null")
    for key in ("project_id", "supersedes_id", "superseded_by"):
        _require(_optional_str(item.get(key)), f"entry {key} must be a string or null")
    conflicts = item.get("conflicting_ids", [])
    _require(isinstance(conflicts, list) and all(isinstance(c, str) for c in conflicts),
             "entry conflicting_ids must be a list of strings")
    _require(item.get("tombstone_info") is None or isinstance(item.get("tombstone_info"), dict),
             "entry tombstone_info must be an object or null")
    _require(isinstance(item.get("pinned", False), bool), "entry pinned must be a boolean")
    _require(_is_int(item.get("uses", 0)), "entry uses must be a non-negative integer")
    _require(isinstance(item.get("metadata", {}), dict), "entry metadata must be an object")
    for key in ("created_at", "updated_at"):
        _require(_is_number(item.get(key, 0.0)), f"entry {key} must be a finite number")
    # A historical record with absent timestamps has unknown dates. Loading it
    # again must not manufacture newer provenance or change its ranking.
    return VersionedMemoryEntry.from_dict({"created_at": 0.0, "updated_at": 0.0, **item})


def parse_envelope(data: Any) -> Tuple[Dict[str, VersionedMemoryEntry], Dict[str, Dict[str, Any]], int]:
    """Validate a complete persisted envelope before any state is published.

    Raises ValueError for anything that is not exactly a supported, well-formed
    version-1 envelope. Returns (entries, tombstone ledger, generation) with the
    ledger already authoritative over entry status.
    """
    _require(isinstance(data, dict), "store envelope must be a JSON object")
    _require(_is_int(data.get("version")) and data["version"] == ENVELOPE_VERSION,
             f"unsupported store format version: {data.get('version')!r}")
    generation = data.get("generation", 0)
    _require(_is_int(generation), "store generation must be a non-negative integer")
    raw_entries = data.get("entries")
    _require(isinstance(raw_entries, list), "store entries must be a list")
    raw_tombstones = data.get("tombstones")
    _require(isinstance(raw_tombstones, dict), "store tombstones must be an object")
    for key, info in raw_tombstones.items():
        _require(isinstance(key, str) and bool(key) and isinstance(info, dict),
                 "tombstone ledger entries must map ids to objects")
    entries: Dict[str, VersionedMemoryEntry] = {}
    for position, item in enumerate(raw_entries):
        try:
            entry = parse_persisted_entry(item)
        except ValueError as exc:
            raise ValueError(f"entry {position}: {exc}") from exc
        _require(entry.id not in entries, f"duplicate entry id {entry.id!r}")
        entries[entry.id] = entry
    entries, ledger = _sanitize_deleted_state(entries, raw_tombstones)
    return entries, ledger, generation


@dataclass
class MemoryRecallResult:
    """Ranked memory recall output with provenance justification."""

    entry: VersionedMemoryEntry
    score: float
    retrieval_lane: str  # "vector_accelerated" or "local_keyword"
    relevance_reasons: List[str] = field(default_factory=list)


class PrivacyManager:
    """Manages privacy settings, consent, and retention without pre-empting maintainer decisions."""

    def __init__(self, auto_learning_enabled: bool = False):
        # Explicit requirement: Do not activate automatic learning by default!
        self._auto_learning_enabled = bool(auto_learning_enabled)
        self._private_sessions: Set[str] = set()

    @property
    def auto_learning_enabled(self) -> bool:
        return self._auto_learning_enabled

    def enable_auto_learning(self, authorized: bool) -> None:
        if not authorized:
            raise PermissionError("Enabling automatic learning requires explicit maintainer/owner authorization.")
        self._auto_learning_enabled = True

    def disable_auto_learning(self) -> None:
        self._auto_learning_enabled = False

    def mark_private_session(self, session_id: str) -> None:
        self._private_sessions.add(session_id)

    def is_private_session(self, session_id: Optional[str]) -> bool:
        return bool(session_id and session_id in self._private_sessions)

    def can_extract(self, session_id: Optional[str]) -> bool:
        """Check if memory extraction is permitted for session."""
        if not self._auto_learning_enabled:
            return False
        if self.is_private_session(session_id):
            return False
        return True


def _mutating(method):
    """Run a mutation inside the exclusive writer section on freshly loaded state."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._writer():
            return copy.deepcopy(method(self, *args, **kwargs))
    return wrapper


def _reading(method):
    """Serve a read from state refreshed against the durable file."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._state_lock:
            self._synchronize()
            return copy.deepcopy(method(self, *args, **kwargs))
    return wrapper


def _fsync_directory(directory: str) -> None:
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _reject_constant(name: str):
    raise ValueError(f"non-finite JSON constant {name} is not accepted")


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _read_json(handle):
    return json.load(
        handle, object_pairs_hook=_unique_json_object,
        parse_constant=_reject_constant, parse_float=_finite_json_float,
    )


def _normalized_text(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _suppression_digest(owner: str, text: str) -> str:
    """Content-free import suppression evidence, not a secrecy guarantee."""
    return hashlib.sha256(f"{owner}\0{_normalized_text(text)}".encode("utf-8")).hexdigest()


def _shares_memory_scope(left: VersionedMemoryEntry, right: VersionedMemoryEntry) -> bool:
    return (left.owner, left.scope, left.project_id) == (right.owner, right.scope, right.project_id)


def _correction_neighbors(entries):
    neighbors = {memory_id: set() for memory_id in entries}
    for memory_id, entry in entries.items():
        for linked_id in (entry.supersedes_id, entry.superseded_by):
            linked = entries.get(linked_id)
            if linked is not None and _shares_memory_scope(entry, linked):
                neighbors[memory_id].add(linked_id)
                neighbors[linked_id].add(memory_id)
    return neighbors


def _sanitize_deleted_state(entries, tombstones):
    """Restrict old/new deletions and erase payloads without writing during load.

    Correction links form a component, including historical branches. They do
    not confer deletion rights across owners or scopes. Contradiction links
    are deliberately excluded. Free-form reasons are never deletion evidence.
    """
    ledger = {}
    for memory_id, info in tombstones.items():
        clean = {}
        if _is_number(info.get("deleted_at")):
            clean["deleted_at"] = info["deleted_at"]
        for key in ("deleted_by", "owner"):
            if isinstance(info.get(key), str):
                clean[key] = info[key]
        digests = info.get("text_digests", [])
        if isinstance(digests, list):
            valid = sorted({d for d in digests if isinstance(d, str) and re.fullmatch(r"[0-9a-f]{64}", d)})
            if valid:
                clean["text_digests"] = valid
        ledger[memory_id] = clean
    for memory_id, entry in entries.items():
        if entry.status == MemoryStatus.TOMBSTONED and memory_id not in ledger:
            # Feed historical inline evidence through the same allowlist.
            _, inline = _sanitize_deleted_state({}, {memory_id: entry.tombstone_info or {}})
            ledger.update(inline)
    neighbors = _correction_neighbors(entries)
    pending = list(ledger)
    while pending:
        memory_id = pending.pop()
        for linked_id in neighbors.get(memory_id, ()):
            if linked_id not in ledger:
                ledger[linked_id] = dict(ledger[memory_id])
                # A different version has different content, not the seed's fingerprint.
                ledger[linked_id].pop("text_digests", None)
                pending.append(linked_id)
    sanitized = dict(entries)
    for memory_id, info in ledger.items():
        entry = entries.get(memory_id)
        if entry is None:
            continue
        info["owner"] = entry.owner
        info["deleted_by"] = entry.owner
        info.setdefault("deleted_at", entry.updated_at)
        if entry.text:
            info["text_digests"] = sorted(set(info.get("text_digests", [])) | {
                _suppression_digest(entry.owner, entry.text)})
        sanitized[memory_id] = replace(
            entry, text="", status=MemoryStatus.TOMBSTONED,
            provenance=MemoryProvenance(MemorySourceType.SYSTEM_MIGRATED, confidence=0.0,
                                        observed_at=0.0, recorded_at=0.0),
            metadata={}, conflicting_ids=[], pinned=False, uses=0,
            tombstone_info=dict(info), updated_at=info["deleted_at"],
        )
    return sanitized, ledger


def _legacy_number(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _identity_text(value: Any, name: str) -> Optional[str]:
    """An optional identity field as stored: None or text.

    Integer identities (database row ids are integers elsewhere in this
    repository) are stringified losslessly. Anything else is rejected at the
    call, because a value the strict loader cannot read back would make the
    whole store unreadable.
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    raise ValueError(f"{name} must be a string, an integer identity or None")


def _optional_text(value: Any, name: str) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    raise ValueError(f"{name} must be a string or None")


@dataclass(frozen=True)
class _ManualMemoryScope:
    """Additional scope restriction after the existing owner check."""

    project_id: Optional[str] = None

    def includes(self, entry: VersionedMemoryEntry) -> bool:
        if entry.scope == MemoryScope.USER:
            return entry.project_id is None
        return (entry.scope == MemoryScope.PROJECT
                and self.project_id is not None and entry.project_id == self.project_id)

    def require_access(self, entry: VersionedMemoryEntry, owner: str) -> None:
        if entry.owner != owner or not self.includes(entry):
            raise PermissionError("Memory is outside the authorized scope.")


class EvolvingMemoryStore:
    """Primary local memory repository with versioning, tombstoning and fallback retrieval.

    See the module docstring for the writer-concurrency contract.
    """

    def __init__(
        self,
        data_dir: str,
        storage_file: str = "evolving_memory.json",
        auto_migrate: bool = False,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ):
        self.data_dir = data_dir
        self.storage_path = os.path.join(data_dir, storage_file)
        self.lock_path = self.storage_path + ".lock"
        self.legacy_path = os.path.join(data_dir, "memory.json")
        self.lock_timeout = float(lock_timeout)
        if not math.isfinite(self.lock_timeout) or self.lock_timeout < 0:
            raise ValueError("lock_timeout must be finite and non-negative")
        self.privacy = PrivacyManager(auto_learning_enabled=False)
        self._memories: Dict[str, VersionedMemoryEntry] = {}
        self._tombstones: Dict[str, Dict[str, Any]] = {}  # id -> tombstone_info
        self._generation = 0
        self._deletion_scrub_required = False
        self._signature: Optional[Tuple[int, ...]] = None  # None: no durable file loaded yet
        self._state_lock = threading.RLock()  # per-instance state; flock covers other instances/processes
        self._writer_depth = 0
        self._load_store(auto_migrate=auto_migrate)

    # ------------------------------------------------------------------
    # Durable state: strict load, synchronization and the writer section
    # ------------------------------------------------------------------

    @staticmethod
    def _file_signature(info: os.stat_result) -> Tuple[int, ...]:
        return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _read_durable(self):
        """Read and fully validate the primary file. Publishes nothing."""
        try:
            with open(self.storage_path, "r", encoding="utf-8") as handle:
                info = os.fstat(handle.fileno())
                data = _read_json(handle)
            entries, ledger, generation = parse_envelope(data)
            scrub_required = data["tombstones"] != ledger or any(
                item["id"] in ledger and item != entries[item["id"]].to_dict()
                for item in data["entries"])
        except FileNotFoundError:
            raise
        except Exception as exc:
            logger.error("Failed to load evolving memory store: %s", exc)
            raise MemoryStoreUnreadable(f"Cannot parse evolving memory: {exc}") from exc
        return entries, ledger, generation, self._file_signature(info), scrub_required

    def _synchronize(self, *, force: bool = False) -> None:
        """Bring in-memory state in line with the durable file, or fail closed."""
        with self._state_lock:
            try:
                info = os.stat(self.storage_path)
            except FileNotFoundError:
                if self._signature is not None or self._generation:
                    raise MemoryStoreUnreadable(
                        "Primary evolving memory store disappeared after it was loaded; "
                        "refusing to serve cached state or recreate it from empty") from None
                return  # never existed: a fresh, empty store
            except OSError as exc:
                raise MemoryStoreUnreadable(f"Cannot stat evolving memory store: {exc}") from exc
            if not force and self._file_signature(info) == self._signature:
                return
            try:
                entries, ledger, generation, signature, scrub_required = self._read_durable()
            except FileNotFoundError:
                raise MemoryStoreUnreadable("Primary evolving memory store disappeared during load") from None
            if generation < self._generation:
                raise MemoryStoreUnreadable(
                    f"Durable store generation regressed ({generation} < {self._generation}); "
                    "an older file replaced it and could restore deleted knowledge")
            if self._tombstones.keys() - ledger.keys():
                raise MemoryStoreUnreadable("Durable store lost previously observed tombstones")
            self._memories, self._tombstones = entries, ledger
            self._generation, self._signature = generation, signature
            self._deletion_scrub_required = scrub_required

    def _load_store(self, auto_migrate: bool = False) -> None:
        """Load entries from primary storage; explicit migration only."""
        self._synchronize(force=True)
        if self._signature is None and auto_migrate and os.path.exists(self.legacy_path):
            self.migrate_legacy_file()

    def reload(self) -> None:
        """Reload store state from durable storage, reconciling external writes."""
        self._synchronize(force=True)

    @contextmanager
    def _writer(self):
        """Exclusive section: cross-process lock, then a fresh strict reload.

        Re-entrant within one instance. Every precondition a mutation checks runs
        after the reload, against objects that reflect the latest durable state.
        """
        with self._state_lock:
            if self._writer_depth:
                self._writer_depth += 1
                try:
                    yield
                finally:
                    self._writer_depth -= 1
                return
            descriptor = self._acquire_file_lock()
            self._writer_depth = 1
            try:
                self._synchronize(force=True)
                yield
            finally:
                self._writer_depth = 0
                os.close(descriptor)  # closing releases the advisory lock

    def _acquire_file_lock(self) -> int:
        if fcntl is None:
            raise MemoryStoreUnreadable(
                "No qualified cross-process writer lock on this platform; evolving memory writes are unsupported")
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            descriptor = os.open(
                self.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as exc:
            raise MemoryStoreUnreadable(f"Cannot open the writer lock: {exc}") from exc
        deadline = time.monotonic() + self.lock_timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return descriptor
            except OSError as exc:
                if time.monotonic() >= deadline:
                    os.close(descriptor)
                    raise MemoryStoreBusy(
                        f"Evolving memory writer lock not acquired within {self.lock_timeout}s") from exc
                time.sleep(0.005)

    def _project_disputes(self, entry: VersionedMemoryEntry) -> VersionedMemoryEntry:
        """Project dispute IDs against the same primary snapshot as the entry."""
        if not entry.conflicting_ids:
            return entry
        visible = []
        for memory_id in entry.conflicting_ids:
            target = self._memories.get(memory_id)
            if target is not None and _shares_memory_scope(entry, target):
                visible.append(memory_id)
        return replace(entry, conflicting_ids=visible)

    def _is_live(self, entry: VersionedMemoryEntry) -> bool:
        """Active and not tombstoned in the authoritative ledger."""
        return entry.status == MemoryStatus.ACTIVE and entry.id not in self._tombstones

    def _is_deleted(self, memory_id: str) -> bool:
        entry = self._memories.get(memory_id)
        return memory_id in self._tombstones or (entry is not None and entry.status == MemoryStatus.TOMBSTONED)

    # ------------------------------------------------------------------
    # Explicit legacy import
    # ------------------------------------------------------------------

    @_mutating
    def migrate_legacy_file(self) -> int:
        """Explicit migration of legacy memory.json items with unknown provenance (D8.3).

        Never replaces an existing record id and never reintroduces an id in the
        tombstone ledger. As a design choice (not a reproduced path), it also
        skips text the same owner already has in any lifecycle state, so a
        deleted, superseded or already imported fact cannot return through an
        older file. Items without an id receive a deterministic id, making a
        repeated import idempotent. Parse and persistence failures propagate and
        leave both files untouched. Returns the number of newly imported items.
        """
        if not os.path.exists(self.legacy_path):
            return 0
        try:
            with open(self.legacy_path, "r", encoding="utf-8") as handle:
                data = _read_json(handle)
        except Exception as exc:
            logger.error("Could not read legacy memories: %s", exc)
            raise MemoryStoreUnreadable(f"Cannot parse legacy memory file: {exc}") from exc
        if not isinstance(data, list):
            raise MemoryStoreUnreadable("Legacy memory file must contain a JSON list")
        known_text = {
            (entry.owner, _normalized_text(entry.text)) for entry in self._memories.values()
        }
        suppressed = {
            (info.get("owner"), digest)
            for info in self._tombstones.values() for digest in info.get("text_digests", [])
        }
        staged = dict(self._memories)
        count = 0
        for item in data:
            if not isinstance(item, dict):
                continue
            # Validate explicit scope even for duplicate ids: a duplicate must
            # not hide an unsupported GLOBAL or SESSION import.
            if "scope" in item:
                try:
                    imported_scope = MemoryScope(item["scope"])
                except (TypeError, ValueError) as exc:
                    raise ValueError("Legacy memory file contains an unsupported scope.") from exc
                if imported_scope in (MemoryScope.GLOBAL, MemoryScope.SESSION):
                    raise ValueError(f"Legacy import does not support {imported_scope.value} scope.")
            raw_text = item.get("text")
            raw_owner = item.get("owner")
            if not isinstance(raw_text, str) or (raw_owner is not None and not isinstance(raw_owner, str)):
                logger.warning("Skipping malformed legacy memory text/owner without coercion")
                continue
            text = raw_text.strip()
            if not text:
                continue
            owner = raw_owner or ""
            raw_id = item.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                m_id = raw_id.strip()
            else:
                digest = hashlib.sha256(f"{owner}\0{_normalized_text(text)}".encode("utf-8")).hexdigest()
                m_id = f"legacy-{digest[:32]}"
            if m_id in staged or m_id in self._tombstones:
                continue
            if (owner, _normalized_text(text)) in known_text:
                continue
            if (owner, _suppression_digest(owner, text)) in suppressed:
                continue
            prov = MemoryProvenance(
                source_type=MemorySourceType.SYSTEM_MIGRATED,
                confidence=0.5,
                observed_at=_legacy_number(item.get("timestamp"), time.time()),
                recorded_at=time.time(),
                source_actor="legacy_migration",
            )
            staged[m_id] = VersionedMemoryEntry(
                id=m_id,
                text=text,
                memory_type=MemoryType.FACT,
                scope=MemoryScope.USER,
                owner=owner,
                provenance=prov,
                pinned=bool(item.get("pinned", False)),
                uses=max(0, int(_legacy_number(item.get("uses", 0), 0))),
            )
            known_text.add((owner, _normalized_text(text)))
            count += 1
        if count:
            self._atomic_write_store(staged, self._tombstones)
        return count

    def _atomic_write_store(
        self,
        staged_memories: Dict[str, VersionedMemoryEntry],
        staged_tombstones: Dict[str, Dict[str, Any]],
    ) -> None:
        """Persist staged state atomically, then publish it. Caller holds the writer section.

        A failure before ``os.replace`` leaves the durable file and live state
        unchanged and removes the temporary file. Once the replacement has
        happened the staged state *is* the durable state, so it is published
        before the directory fsync; if that fsync fails the operation raises
        (the rename is not confirmed durable) while memory still matches disk.
        """
        staged_memories, staged_tombstones = _sanitize_deleted_state(staged_memories, staged_tombstones)
        generation = self._generation + 1
        tmp_path = f"{self.storage_path}.tmp.{os.getpid()}.{time.time_ns()}"
        data = {
            "version": ENVELOPE_VERSION,
            "generation": generation,
            "updated_at": time.time(),
            "entries": [e.to_dict() for e in staged_memories.values()],
            "tombstones": staged_tombstones,
        }
        os.makedirs(os.path.dirname(self.storage_path), exist_ok=True)
        temporary_created = False
        try:
            # Exclusive creation prevents following or truncating a preexisting
            # temporary path. Private mode also survives the primary rename.
            with open(tmp_path, "x", encoding="utf-8", opener=lambda path, flags: os.open(
                path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)) as f:
                temporary_created = True
                json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            # Never replace a readable store with bytes the strict loader would
            # reject: that would make it permanently unreadable for every owner.
            with open(tmp_path, "r", encoding="utf-8") as written:
                committed_memories, committed_tombstones, _ = parse_envelope(_read_json(written))
            os.replace(tmp_path, self.storage_path)
        except Exception as exc:
            if temporary_created and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            logger.error("Failed atomic write to %s: %s", self.storage_path, exc)
            raise MemoryStoreUnreadable(f"Failed to persist evolving memory: {exc}") from exc
        self._memories, self._tombstones = committed_memories, committed_tombstones
        self._generation = generation
        self._deletion_scrub_required = False
        try:
            self._signature = self._file_signature(os.stat(self.storage_path))
        except OSError:
            self._signature = None  # unknown: force a reload at the next access
        try:
            _fsync_directory(os.path.dirname(self.storage_path) or ".")
        except Exception as exc:
            logger.error("Durability of the replaced evolving memory store is unconfirmed: %s", exc)
            raise MemoryStoreUnreadable(
                f"Evolving memory store replaced but directory durability is unconfirmed: {exc}") from exc

    # -------------------------------------------------------------------------
    # Core Operations: Add, Correct, Contradict, Delete
    # -------------------------------------------------------------------------

    @_mutating
    def scrub_deleted_payloads(self) -> bool:
        """Persist sanitation of historical deletions without changing live facts.

        Explicit trusted maintenance, never a model tool or constructor write.
        Returns whether a write was needed. Existing atomic failure semantics
        apply; backups, legacy imports and orphan temporaries are untouched.
        """
        if not self._deletion_scrub_required:
            return False
        self._atomic_write_store(self._memories, self._tombstones)
        return True

    @_mutating
    def add_memory(
        self,
        text: str,
        owner: str,
        memory_type: MemoryType = MemoryType.FACT,
        scope: MemoryScope = MemoryScope.USER,
        project_id: Optional[str] = None,
        source_type: MemorySourceType = MemorySourceType.USER_EXPLICIT,
        confidence: float = 1.0,
        session_id: Optional[str] = None,
        message_id: Optional[str] = None,
        action_id: Optional[str] = None,
        evidence_text: Optional[str] = None,
        pinned: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        scoped_result: bool = False,
    ) -> VersionedMemoryEntry:
        """Store a memory, with dispute IDs restricted when returning a scoped result."""
        if not isinstance(text, str):
            raise ValueError("Memory text must be a string.")
        text_clean = text.strip()
        if not text_clean:
            raise ValueError("Memory text cannot be empty.")
        if not isinstance(owner, str) or not owner:
            raise ValueError("Owner is required for personal memory.")
        if not isinstance(memory_type, MemoryType) or not isinstance(source_type, MemorySourceType):
            raise ValueError("Memory type and source type must be supported enum values.")
        if not isinstance(scope, MemoryScope) or scope in (MemoryScope.GLOBAL, MemoryScope.SESSION):
            raise ValueError("GLOBAL and SESSION memory scopes are unsupported for writes.")
        project_id = _optional_text(project_id, "project_id")
        if scope == MemoryScope.PROJECT and not project_id:
            raise ValueError("PROJECT memory requires a non-empty project_id.")
        session_id = _identity_text(session_id, "session_id")
        message_id = _identity_text(message_id, "message_id")
        action_id = _identity_text(action_id, "action_id")
        evidence_text = _optional_text(evidence_text, "evidence_text")
        if not _is_number(confidence):
            raise ValueError("Memory confidence must be a finite number")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Memory metadata must be a dictionary")
        pinned = bool(pinned)

        # Check for near-duplicates in active memories for same owner & scope
        normalized = _normalized_text(text_clean)
        for existing in self._memories.values():
            if (
                self._is_live(existing)
                and existing.owner == owner
                and existing.scope == scope
                and existing.project_id == project_id
            ):
                if _normalized_text(existing.text) == normalized:
                    # Update uses and timestamp staged
                    staged = dict(self._memories)
                    updated_entry = VersionedMemoryEntry(
                        id=existing.id,
                        text=existing.text,
                        memory_type=existing.memory_type,
                        scope=existing.scope,
                        owner=existing.owner,
                        provenance=existing.provenance,
                        project_id=existing.project_id,
                        version=existing.version,
                        status=existing.status,
                        supersedes_id=existing.supersedes_id,
                        superseded_by=existing.superseded_by,
                        conflicting_ids=list(existing.conflicting_ids),
                        tombstone_info=existing.tombstone_info,
                        pinned=existing.pinned,
                        uses=existing.uses + 1,
                        metadata=dict(existing.metadata),
                        created_at=existing.created_at,
                        updated_at=time.time(),
                    )
                    staged[existing.id] = updated_entry
                    self._atomic_write_store(staged, self._tombstones)
                    committed = self._memories[existing.id]
                    return self._project_disputes(committed) if scoped_result else committed

        m_id = str(uuid.uuid4())
        prov = MemoryProvenance(
            source_type=source_type,
            confidence=max(0.0, min(1.0, float(confidence))),
            source_session_id=session_id,
            source_message_id=message_id,
            source_action_id=action_id,
            observed_at=time.time(),
            recorded_at=time.time(),
            evidence_text=evidence_text,
            source_actor=owner if source_type == MemorySourceType.USER_EXPLICIT else "agent",
        )
        entry = VersionedMemoryEntry(
            id=m_id,
            text=text_clean,
            memory_type=memory_type,
            scope=scope,
            owner=owner,
            project_id=project_id,
            provenance=prov,
            pinned=pinned,
            metadata=copy.deepcopy(metadata or {}),
        )

        staged = dict(self._memories)
        staged[m_id] = entry
        # Atomic disk persistence before in-memory commit
        self._atomic_write_store(staged, self._tombstones)
        return self._memories[m_id]

    @_mutating
    def correct_memory(
        self,
        existing_id: str,
        corrected_text: str,
        owner: str,
        reason: str = "User explicit correction",
        session_id: Optional[str] = None,
        message_id: Optional[str] = None,
        *,
        manual_scope: Optional[_ManualMemoryScope] = None,
    ) -> VersionedMemoryEntry:
        """Explicitly correct an existing memory; user correction outranks prior extraction."""
        if not isinstance(owner, str) or not owner:
            raise PermissionError("A trusted, non-empty owner is required to correct a memory.")
        session_id = _identity_text(session_id, "session_id")
        message_id = _identity_text(message_id, "message_id")
        existing = self._memories.get(existing_id)
        if not existing:
            raise KeyError(f"Memory {existing_id} not found.")
        if manual_scope is not None:
            manual_scope.require_access(existing, owner)
        elif existing.owner != owner:
            raise PermissionError(f"Owner {owner} cannot modify memory owned by {existing.owner}.")
        if not isinstance(corrected_text, str) or not corrected_text.strip():
            raise ValueError("Corrected memory text cannot be empty.")
        if existing.scope in (MemoryScope.GLOBAL, MemoryScope.SESSION):
            raise ValueError("GLOBAL and SESSION memory scopes are unsupported for correction.")
        if self._is_deleted(existing_id):
            raise ValueError(f"Cannot correct tombstoned memory {existing_id}.")

        new_id = str(uuid.uuid4())
        now = time.time()

        # Clone and stage existing as SUPERSEDED
        staged = dict(self._memories)
        superseded_entry = VersionedMemoryEntry(
            id=existing.id,
            text=existing.text,
            memory_type=existing.memory_type,
            scope=existing.scope,
            owner=existing.owner,
            provenance=existing.provenance,
            project_id=existing.project_id,
            version=existing.version,
            status=MemoryStatus.SUPERSEDED,
            supersedes_id=existing.supersedes_id,
            superseded_by=new_id,
            conflicting_ids=list(existing.conflicting_ids),
            tombstone_info=existing.tombstone_info,
            pinned=existing.pinned,
            uses=existing.uses,
            metadata=dict(existing.metadata),
            created_at=existing.created_at,
            updated_at=now,
        )

        # Create new version with incremented version number
        prov = MemoryProvenance(
            source_type=MemorySourceType.USER_EXPLICIT,
            confidence=1.0,  # User explicit correction is 1.0 confidence
            source_session_id=session_id,
            source_message_id=message_id,
            observed_at=now,
            recorded_at=now,
            evidence_text=f"Correction of {existing_id}: {reason}",
            source_actor=owner,
        )
        new_entry = VersionedMemoryEntry(
            id=new_id,
            text=corrected_text.strip(),
            memory_type=existing.memory_type,
            scope=existing.scope,
            owner=owner,
            project_id=existing.project_id,
            provenance=prov,
            version=existing.version + 1,
            status=MemoryStatus.ACTIVE,
            supersedes_id=existing.id,
            pinned=existing.pinned,
            metadata=dict(existing.metadata),
            created_at=now,
            updated_at=now,
        )

        staged[existing.id] = superseded_entry
        staged[new_id] = new_entry
        # Atomic write before in-memory commit
        self._atomic_write_store(staged, self._tombstones)
        return self._memories[new_id]

    @_mutating
    def record_contradiction(
        self,
        memory_id_a: str,
        memory_id_b: str,
        reason: str,
        *,
        owner: Optional[str] = None,
    ) -> Tuple[VersionedMemoryEntry, VersionedMemoryEntry]:
        """Record a contradiction between two memories in the same owner and scope."""
        if not isinstance(owner, str) or not owner:
            raise PermissionError("A trusted, non-empty owner is required to record a contradiction.")
        a = self._memories.get(memory_id_a)
        b = self._memories.get(memory_id_b)
        if not a or not b:
            raise KeyError("Both memory IDs must exist to record contradiction.")
        if a.owner != owner or b.owner != owner:
            raise PermissionError("Both memories must belong to the acting owner.")
        if memory_id_a == memory_id_b:
            raise ValueError("A contradiction requires two distinct memories.")
        if a.scope in (MemoryScope.GLOBAL, MemoryScope.SESSION) or b.scope in (MemoryScope.GLOBAL, MemoryScope.SESSION):
            raise ValueError("GLOBAL and SESSION memories cannot participate in contradictions.")
        if not _shares_memory_scope(a, b):
            raise PermissionError("Both memories must belong to the same memory scope.")
        if self._is_deleted(memory_id_a) or self._is_deleted(memory_id_b):
            raise ValueError("Cannot record a contradiction involving a tombstoned memory.")

        staged = dict(self._memories)
        new_conflicts_a = list(a.conflicting_ids)
        if memory_id_b not in new_conflicts_a:
            new_conflicts_a.append(memory_id_b)

        new_conflicts_b = list(b.conflicting_ids)
        if memory_id_a not in new_conflicts_b:
            new_conflicts_b.append(memory_id_a)

        status_a = a.status
        status_b = b.status
        conf_a = a.provenance.confidence
        conf_b = b.provenance.confidence

        # Precedence rule: User explicit outranks agent extracted
        if (
            a.provenance.source_type == MemorySourceType.USER_EXPLICIT
            and b.provenance.source_type != MemorySourceType.USER_EXPLICIT
        ):
            status_b = MemoryStatus.DISPUTED
            conf_b = min(conf_b, 0.3)
        elif (
            b.provenance.source_type == MemorySourceType.USER_EXPLICIT
            and a.provenance.source_type != MemorySourceType.USER_EXPLICIT
        ):
            status_a = MemoryStatus.DISPUTED
            conf_a = min(conf_a, 0.3)
        else:
            if status_a == MemoryStatus.ACTIVE:
                status_a = MemoryStatus.DISPUTED
            if status_b == MemoryStatus.ACTIVE:
                status_b = MemoryStatus.DISPUTED

        updated_a = VersionedMemoryEntry(
            id=a.id,
            text=a.text,
            memory_type=a.memory_type,
            scope=a.scope,
            owner=a.owner,
            provenance=MemoryProvenance(
                source_type=a.provenance.source_type,
                confidence=conf_a,
                source_session_id=a.provenance.source_session_id,
                source_message_id=a.provenance.source_message_id,
                source_action_id=a.provenance.source_action_id,
                observed_at=a.provenance.observed_at,
                recorded_at=a.provenance.recorded_at,
                evidence_text=a.provenance.evidence_text,
                source_actor=a.provenance.source_actor,
            ),
            project_id=a.project_id,
            version=a.version,
            status=status_a,
            supersedes_id=a.supersedes_id,
            superseded_by=a.superseded_by,
            conflicting_ids=new_conflicts_a,
            tombstone_info=a.tombstone_info,
            pinned=a.pinned,
            uses=a.uses,
            metadata=dict(a.metadata),
            created_at=a.created_at,
            updated_at=time.time(),
        )
        updated_b = VersionedMemoryEntry(
            id=b.id,
            text=b.text,
            memory_type=b.memory_type,
            scope=b.scope,
            owner=b.owner,
            provenance=MemoryProvenance(
                source_type=b.provenance.source_type,
                confidence=conf_b,
                source_session_id=b.provenance.source_session_id,
                source_message_id=b.provenance.source_message_id,
                source_action_id=b.provenance.source_action_id,
                observed_at=b.provenance.observed_at,
                recorded_at=b.provenance.recorded_at,
                evidence_text=b.provenance.evidence_text,
                source_actor=b.provenance.source_actor,
            ),
            project_id=b.project_id,
            version=b.version,
            status=status_b,
            supersedes_id=b.supersedes_id,
            superseded_by=b.superseded_by,
            conflicting_ids=new_conflicts_b,
            tombstone_info=b.tombstone_info,
            pinned=b.pinned,
            uses=b.uses,
            metadata=dict(b.metadata),
            created_at=b.created_at,
            updated_at=time.time(),
        )

        staged[a.id] = updated_a
        staged[b.id] = updated_b
        self._atomic_write_store(staged, self._tombstones)
        return self._memories[a.id], self._memories[b.id]

    @_mutating
    def delete_memory(
        self, memory_id: str, owner: str, reason: str = "Explicit deletion",
        *, manual_scope: Optional[_ManualMemoryScope] = None,
    ) -> bool:
        """Erase the correction lineage's payloads and persist digest tombstones.

        Repeated deletion preserves original evidence and also persists repairs
        of historical payload-bearing tombstones. ``reason`` is accepted for
        compatibility but never stored. Backups and unattached indexes are not
        erased by this primary-store operation.
        """
        if not isinstance(owner, str) or not owner:
            raise PermissionError("A trusted, non-empty owner is required to delete a memory.")
        entry = self._memories.get(memory_id)
        if not entry:
            return False
        if manual_scope is not None:
            manual_scope.require_access(entry, owner)
        elif entry.owner != owner:
            raise PermissionError(f"Owner {owner} cannot delete memory owned by {entry.owner}.")
        staged_tombstones = dict(self._tombstones)
        staged_tombstones.setdefault(memory_id, {"deleted_at": time.time(), "deleted_by": owner})
        staged_memories, staged_tombstones = _sanitize_deleted_state(self._memories, staged_tombstones)
        if (not self._deletion_scrub_required and staged_memories == self._memories
                and staged_tombstones == self._tombstones):
            return True

        # Atomic write before in-memory commit
        self._atomic_write_store(staged_memories, staged_tombstones)
        return True

    # -------------------------------------------------------------------------
    # Retrieval Pipeline: Vector Acceleration + Stale Vector Defense + Local Fallback
    # -------------------------------------------------------------------------

    @_reading
    def recall(
        self,
        query: str,
        owner: str,
        project_id: Optional[str] = None,
        memory_types: Optional[Sequence[MemoryType]] = None,
        top_k: int = 5,
        min_score: float = 0.05,
        vector_store: Optional[Any] = None,
        *,
        manual_scope: Optional[_ManualMemoryScope] = None,
    ) -> List[MemoryRecallResult]:
        """Retrieve relevant memories with strict owner isolation and stale-index defense."""
        if not _is_int(top_k):
            raise ValueError("top_k must be a non-negative integer")
        if not _is_number(min_score) or min_score < 0:
            raise ValueError("min_score must be a finite non-negative number")
        if not isinstance(query, str):
            raise ValueError("Recall query must be a string")
        query_clean = query.strip()
        if not query_clean or not owner or top_k == 0:
            return []

        hits: List[MemoryRecallResult] = []
        seen_ids: Set[str] = set()

        # Step 1: Optional vector retrieval acceleration
        if vector_store and getattr(vector_store, "healthy", False):
            try:
                raw_results = vector_store.search(query_clean, k=top_k * 2)
                for item in raw_results:
                    if not isinstance(item, dict):
                        continue
                    m_id = item.get("memory_id") or item.get("id")
                    if not m_id:
                        continue

                    # STALE VECTOR DEFENSE:
                    # Look up the actual record in primary store.
                    primary = self._memories.get(m_id)
                    if not primary:
                        # Vector index has an orphaned/deleted memory -> REJECT
                        continue
                    if self._is_deleted(m_id):
                        # Vector index returned a tombstoned entry -> REJECT
                        continue
                    if not self._is_live(primary):
                        # Not active -> REJECT
                        continue
                    if primary.owner != owner:
                        # Cross-tenant vector hit -> REJECT
                        continue
                    if primary.scope == MemoryScope.PROJECT and primary.project_id != project_id:
                        # Out-of-scope project -> REJECT
                        continue
                    if manual_scope is not None and not manual_scope.includes(primary):
                        continue
                    if memory_types and primary.memory_type not in memory_types:
                        continue

                    raw_score = item.get("score", 0.8)
                    if not _is_number(raw_score) or raw_score < min_score:
                        continue
                    score = float(raw_score)
                    if m_id not in seen_ids:
                        seen_ids.add(m_id)
                        hits.append(
                            MemoryRecallResult(
                                entry=primary,
                                score=score,
                                retrieval_lane="vector_accelerated",
                                relevance_reasons=["vector_similarity"],
                            )
                        )
                    if len(hits) >= top_k:
                        break
            except Exception as exc:
                logger.warning("Vector search failed or degraded; continuing with local fallback: %s", exc)

        # Step 2: Local keyword/lexical retrieval (zero vector dependency fallback)
        if len(hits) < top_k:
            local_matches = self._local_keyword_search(
                query=query_clean,
                owner=owner,
                project_id=project_id,
                memory_types=memory_types,
                top_k=top_k,
                min_score=min_score,
                exclude_ids=seen_ids,
                manual_scope=manual_scope,
            )
            hits.extend(local_matches)

        # Sort combined results by (pinned, score, confidence, uses, timestamp)
        hits.sort(
            key=lambda h: (
                1 if h.entry.pinned else 0,
                1 if h.entry.provenance.source_type == MemorySourceType.USER_EXPLICIT else 0,
                h.score,
                h.entry.uses,
                h.entry.created_at,
            ),
            reverse=True,
        )
        hits = hits[:top_k]
        if manual_scope is not None:
            hits = [replace(hit, entry=self._project_disputes(hit.entry)) for hit in hits]
        return hits

    def _local_keyword_search(
        self,
        query: str,
        owner: str,
        project_id: Optional[str] = None,
        memory_types: Optional[Sequence[MemoryType]] = None,
        top_k: int = 5,
        min_score: float = 0.05,
        exclude_ids: Optional[Set[str]] = None,
        *,
        manual_scope: Optional[_ManualMemoryScope] = None,
    ) -> List[MemoryRecallResult]:
        """Deterministic, 100% local lexical/keyword search."""
        exclude = exclude_ids or set()
        query_lower = query.lower()
        query_words = set(re.findall(r"\w+", query_lower))
        query_tokens = set(tokenize(query_lower))

        scored: List[Tuple[float, VersionedMemoryEntry, List[str]]] = []

        for entry in self._memories.values():
            if entry.id in exclude:
                continue
            # The tombstone ledger is authoritative over the entry's own status.
            if entry.owner != owner or not self._is_live(entry) or not entry.is_retrievable_for(owner, project_id):
                continue
            if manual_scope is not None and not manual_scope.includes(entry):
                continue
            if memory_types and entry.memory_type not in memory_types:
                continue

            text_lower = entry.text.lower()
            text_tokens = set(tokenize(text_lower))
            if not text_tokens:
                continue

            reasons: List[str] = []
            base_similarity = len(query_tokens & text_tokens) / len(query_tokens | text_tokens)
            score = base_similarity

            # Exact phrase match boost
            if query_lower in text_lower:
                score = max(score, 0.85)
                reasons.append("exact_phrase_match")

            # Keyword type boosts
            if entry.memory_type == MemoryType.USER_PROFILE and any(
                w in query_words for w in ("name", "who", "myself", "identity")
            ):
                score = max(score * 1.3, 0.6)
                reasons.append("identity_boost")
            elif entry.memory_type == MemoryType.PREFERENCE and any(
                w in query_words for w in ("like", "prefer", "want", "favorite", "dislike")
            ):
                score *= 1.3
                reasons.append("preference_boost")
            elif entry.memory_type == MemoryType.PROCEDURAL and any(
                w in query_words for w in ("how", "workflow", "rule", "convention", "step")
            ):
                score *= 1.3
                reasons.append("procedural_boost")
            elif entry.memory_type == MemoryType.PROJECT and project_id and entry.project_id == project_id:
                score *= 1.25
                reasons.append("project_scope_boost")

            if score >= min_score:
                scored.append((score, entry, reasons))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [
            MemoryRecallResult(
                entry=entry,
                score=score,
                retrieval_lane="local_keyword",
                relevance_reasons=reasons,
            )
            for score, entry, reasons in scored[:top_k]
        ]

    # -------------------------------------------------------------------------
    # Listing and Export
    # -------------------------------------------------------------------------

    @_reading
    def list_memories(
        self,
        owner: str,
        project_id: Optional[str] = None,
        memory_type: Optional[MemoryType] = None,
        status: MemoryStatus = MemoryStatus.ACTIVE,
        limit: int = 100,
        *,
        manual_scope: Optional[_ManualMemoryScope] = None,
    ) -> List[VersionedMemoryEntry]:
        """List memories matching owner and criteria."""
        if not _is_int(limit):
            raise ValueError("limit must be a non-negative integer")
        if limit == 0:
            return []
        if not isinstance(owner, str) or not owner:
            return []
        results: List[VersionedMemoryEntry] = []
        for entry in self._memories.values():
            if entry.owner != owner:
                continue
            if entry.status != status:
                continue
            if status == MemoryStatus.ACTIVE and not self._is_live(entry):
                continue
            if project_id is not None and entry.scope == MemoryScope.PROJECT and entry.project_id != project_id:
                continue
            if manual_scope is not None and not manual_scope.includes(entry):
                continue
            if memory_type is not None and entry.memory_type != memory_type:
                continue
            results.append(self._project_disputes(entry) if manual_scope is not None else entry)
            if len(results) >= limit:
                break
        return results

    @_reading
    def get_entry(self, memory_id: str, owner: Optional[str] = None) -> Optional[VersionedMemoryEntry]:
        if owner is not None and (not isinstance(owner, str) or not owner):
            return None
        entry = self._memories.get(memory_id)
        if not entry:
            return None
        if owner is not None and entry.owner != owner:
            return None
        return entry

    @_reading
    def export_memories(self, owner: str, sanitize: bool = True) -> List[Dict[str, Any]]:
        """Export memories for owner, strictly excluding tombstoned records."""
        if not isinstance(owner, str) or not owner:
            return []
        out = []
        for e in self._memories.values():
            if e.owner != owner or not self._is_live(e):
                continue
            d = e.to_dict()
            if sanitize:
                # Exclude internal debug metadata if present
                d.pop("tombstone_info", None)
            out.append(d)
        return out

    @_reading
    def reconcile_derived_index(
        self, vector_store: Any, *, owner: Optional[str] = None, reindex_active: bool = True,
        manual_scope: Optional[_ManualMemoryScope] = None,
    ) -> Dict[str, int]:
        """Purge deleted IDs before reindexing; report incomplete physical purges.

        Primary filtering remains mandatory even after a successful purge. An
        index that silently swallows its own errors cannot certify erasure.
        """
        if not vector_store:
            return {"purged_tombstones": 0, "reindexed_active": 0}

        purged = 0
        reindexed = 0
        failed = 0

        # Remove tombstoned entries from vector store
        for tombstone_id, info in self._tombstones.items():
            if owner is not None and info.get("owner", info.get("deleted_by")) != owner:
                continue
            if manual_scope is not None:
                entry = self._memories.get(tombstone_id)
                if entry is None or not manual_scope.includes(entry):
                    continue
            try:
                if not getattr(vector_store, "healthy", True):
                    raise RuntimeError("Derived index is unavailable")
                vector_store.delete(tombstone_id)
                purged += 1
            except Exception as e:
                failed += 1
                logger.debug("Failed vector purge for %s: %s", tombstone_id, e)

        # Ensure all active entries exist in vector store
        for entry in self._memories.values():
            if manual_scope is not None and not manual_scope.includes(entry):
                continue
            if reindex_active and not failed and self._is_live(entry) and (owner is None or entry.owner == owner):
                try:
                    if hasattr(vector_store, "add"):
                        vector_store.add(entry.id, entry.text)
                        reindexed += 1
                except Exception as e:
                    logger.debug("Failed vector add for %s: %s", entry.id, e)

        return {"purged_tombstones": purged, "reindexed_active": reindexed, "failed_tombstones": failed}
