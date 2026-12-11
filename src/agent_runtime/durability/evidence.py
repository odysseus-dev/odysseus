"""Strict JSONL v1 inspection and explicit synchronization receipts.

Uses the existing typed effects/history validators, never another effect truth
reducer. Inspection neither constructs EffectLog nor imports application DBs.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import stat

from src.agent_runtime.effects import (
    CleanupState, EffectClaim, EffectOutcome, EffectHistory, EffectVerdict, Observation, assess,
)
from .contracts import EvidenceError, HEX_ID, SHA256, digest

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

_TYPES = {"claim": EffectClaim, "outcome": EffectOutcome, "observation": Observation}
PRESENT = "validated_present"
SYNCED = "adapter_file_and_directory_fsynced"


@dataclass(frozen=True)
class FencedEvidenceToken:
    root_effect_log_id: str
    expected_dev: int
    expected_ino: int
    complete_byte_boundary: int
    prefix_digest: str
    record_digest: str
    record_start: int

    def __post_init__(self):
        if (not isinstance(self.root_effect_log_id, str) or not HEX_ID.fullmatch(self.root_effect_log_id)
                or any(type(value) is not int or value < 0 for value in
                       (self.expected_dev, self.expected_ino, self.record_start, self.complete_byte_boundary))
                or self.record_start >= self.complete_byte_boundary
                or any(not isinstance(value, str) or not SHA256.fullmatch(value)
                       for value in (self.prefix_digest, self.record_digest))):
            raise EvidenceError("Invalid evidence fence token")


@dataclass(frozen=True)
class DurableEffectReferenceV1:
    root_effect_log_id: str
    claim_journal_invocation_id: str | None
    action_id: str | None
    effect_id: str | None
    record_kind: str
    sequence: int
    record_digest: str
    complete_byte_boundary: int
    prefix_digest: str
    sync_disposition: str = PRESENT
    format_version: int = 1
    source_action_id: str | None = None
    action_dispatch_id: str | None = None
    observation_id: str | None = None

    def __post_init__(self):
        if (not HEX_ID.fullmatch(self.root_effect_log_id)
                or (self.record_kind != "observation" and
                    (not self.claim_journal_invocation_id or not self.action_id or not self.effect_id))
                or self.record_kind not in _TYPES
                or type(self.sequence) is not int or self.sequence < 0
                or type(self.complete_byte_boundary) is not int or self.complete_byte_boundary <= 0
                or not SHA256.fullmatch(self.record_digest) or not SHA256.fullmatch(self.prefix_digest)
                or self.sync_disposition not in (PRESENT, SYNCED) or type(self.format_version) is not int
                or self.format_version != 1):
            raise ValueError("Invalid durable effect reference v1")


@dataclass(frozen=True)
class DurableEffectView:
    root_effect_log_id: str
    history: EffectHistory
    references: tuple[DurableEffectReferenceV1, ...]
    complete_byte_boundary: int
    prefix_digest: str

    def reference(self, kind, sequence, *, effect_id=None):
        matches = [r for r in self.references if r.record_kind == kind and r.sequence == sequence
                   and (effect_id is None or r.effect_id == effect_id)]
        if len(matches) != 1:
            raise EvidenceError("Exact effect record unavailable or observation association ambiguous")
        return matches[0]


@dataclass(frozen=True)
class EffectResultV1:
    result_ref: str
    references: tuple[DurableEffectReferenceV1, ...]


RESULT_PREFIX = "effect-result:v1:"


def effect_result(view, *, effect_id, action_id, dispatch_id, outcome_sequence, through_sequence=None):
    """Resolve verified local effect evidence, using the canonical reducer.

    The producer's resource owner must have supplied admitted post-state
    observations of this very dispatch. Other actions' readbacks remain useful
    for semantic assessment but cannot stand in for this operation's result.
    """
    history = view.history
    if through_sequence is not None:
        history = EffectHistory(*(tuple(record for record in records if record.sequence <= through_sequence)
                                  for records in (history.claims, history.outcomes, history.observations)))
    claim = history.claim(effect_id)
    outcome = history.latest_outcome(effect_id)
    if (claim is None or claim.action_id != action_id or claim.external or outcome is None
            or outcome.execution_id != dispatch_id or outcome.sequence != outcome_sequence
            or outcome.cleanup not in (CleanupState.VERIFIED, CleanupState.NOT_APPLICABLE)):
        raise EvidenceError("Exact local effect result unavailable")
    assessment = assess(claim, history)
    if assessment.verdict is not EffectVerdict.VERIFIED or not assessment.observation_ids:
        raise EvidenceError("Verified local effect result unavailable")
    observations = sorted((ref for ref in view.references if ref.record_kind == "observation"
                           and ref.observation_id in assessment.observation_ids), key=lambda ref: ref.sequence)
    if (len(observations) != len(assessment.observation_ids) or any(
            (ref.source_action_id, ref.action_dispatch_id) != (action_id, dispatch_id) for ref in observations)):
        raise EvidenceError("Result observations belong to another dispatch")
    refs = (view.reference("outcome", outcome_sequence, effect_id=effect_id), *observations)
    return EffectResultV1(effect_result_key(refs), refs)


def effect_result_key(refs):
    # The same locator identifies these exact bytes in a read-only restart view.
    return RESULT_PREFIX + digest([reference_dict(replace(ref, sync_disposition=PRESENT)) for ref in refs])


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("Nonfinite JSON constant")


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _validated_bytes(root_id, data):
    if not data or not data.endswith(b"\n"):
        raise EvidenceError("missing_or_torn: no fully trusted view published")
    records = {k: [] for k in _TYPES}
    parsed, last, prefix, boundary = [], -1, hashlib.sha256(), 0
    try:
        for fragment in data.split(b"\n")[:-1]:
            line = fragment + b"\n"
            # JSONL uses LF, not splitlines' additional Unicode/CR boundaries.
            if not line.endswith(b"\n"):
                raise ValueError("Incomplete record")
            entry = json.loads(line.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
            if not isinstance(entry, dict) or set(entry) != {"v", "type", "record"}:
                raise ValueError("Malformed envelope")
            if type(entry["v"]) is not int or entry["v"] != 1 or entry["type"] not in _TYPES:
                raise EvidenceError("unsupported: effect envelope version/kind")
            kind = entry["type"]
            record = _TYPES[kind].from_dict(entry["record"])
            if record.sequence <= last:
                raise ValueError("Records are not strictly append ordered")
            last = record.sequence
            records[kind].append(record)
            prefix.update(line)
            boundary += len(line)
            parsed.append((kind, record, hashlib.sha256(line).hexdigest(), boundary, prefix.hexdigest()))
        history = EffectHistory(tuple(records["claim"]), tuple(records["outcome"]), tuple(records["observation"]))
        refs = []
        for kind, record, record_hash, end, prefix_hash in parsed:
            if kind == "claim":
                claims = [record]
            elif kind == "outcome":
                claims = [history.claim(record.effect_id)]
            else:
                # Observation v1 does not identify a claim/effect. Preserve
                # actual read correlations without inferring an association.
                refs.append(DurableEffectReferenceV1(root_id, None, None, None, kind,
                    record.sequence, record_hash, end, prefix_hash,
                    source_action_id=record.source_action_id,
                    action_dispatch_id=record.source_execution_id,
                    observation_id=record.observation_id))
                continue
            for claim in claims:
                refs.append(DurableEffectReferenceV1(root_id, claim.run_id, claim.action_id,
                            claim.effect_id, kind, record.sequence, record_hash, end, prefix_hash,
                            action_dispatch_id=record.execution_id if kind == "outcome" else None))
        return DurableEffectView(root_id, history, tuple(refs), boundary, prefix.hexdigest())
    except EvidenceError:
        raise
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
        raise EvidenceError("corrupt: invalid complete JSONL history") from error


class EffectEvidence:
    """Explicit root directory; no live registration, repair or discovery writes."""

    def __init__(self, directory, *, max_bytes=64 * 1024 * 1024):
        self.directory = Path(directory).absolute()
        self.max_bytes = max_bytes
        self._acknowledged = {}
        self._ancestors_synced = False

    def _open(self, root_id, *, writable=False):
        if not isinstance(root_id, str) or not HEX_ID.fullmatch(root_id):
            raise EvidenceError("Invalid root effect log identity")
        if self.directory.resolve() != self.directory:
            raise EvidenceError("Effect directory is aliased")
        flags = ((os.O_RDWR if writable else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
        fd = os.open(self.directory / f"{root_id}.jsonl", flags)
        if fcntl is None:
            os.close(fd)
            raise EvidenceError("No qualified cooperative JSONL locking adapter")
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if writable else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _read(self, fd, root_id):
        before = self._file_info(fd, root_id)
        os.lseek(fd, 0, os.SEEK_SET)
        data = bytearray()
        while len(data) < before.st_size:
            chunk = os.read(fd, min(65536, before.st_size - len(data)))
            if not chunk:
                raise EvidenceError("Effect log shortened while reading")
            data.extend(chunk)
        result = _validated_bytes(root_id, bytes(data))
        if _signature(before) != _signature(self._file_info(fd, root_id)):
            raise EvidenceError("Effect log changed during inspection")
        return result

    def _file_info(self, fd, root_id):
        info = os.fstat(fd)
        named = os.stat(self.directory / f"{root_id}.jsonl", follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or _signature(info) != _signature(named) or info.st_size > self.max_bytes):
            raise EvidenceError("Effect log aliased/replaced or inspection limit exceeded")
        return info

    @contextmanager
    def locked_view(self, root_id, *, allow_missing=False):
        """Keep the exact parsed inode shared-locked through the caller's barrier.

        EffectLog append and repair take an exclusive flock on this inode.
        The check detects observed out-of-band changes in the held local domain.
        """
        try:
            fd = self._open(root_id)
        except FileNotFoundError as error:
            if not allow_missing:
                raise EvidenceError("missing_or_unavailable: effect log") from error
            def check_missing():
                try:
                    (self.directory / f"{root_id}.jsonl").lstat()
                except FileNotFoundError:
                    return
                except OSError as error:
                    raise EvidenceError("Cannot verify absent effect log") from error
                raise EvidenceError("Effect log appeared during validation")
            yield None, check_missing
            return
        except OSError as error:
            raise EvidenceError("missing_or_unavailable: effect log") from error

        try:
            try:
                signature = _signature(self._file_info(fd, root_id))
                view = self._read(fd, root_id)
            except OSError as error:
                raise EvidenceError("missing_or_unavailable: effect log") from error

            def check():
                try:
                    if _signature(self._file_info(fd, root_id)) != signature:
                        raise EvidenceError("Effect log changed after validation")
                except OSError as error:
                    raise EvidenceError("Effect log unavailable after validation") from error

            check()
            yield view, check
        finally:
            os.close(fd)

    def inspect(self, root_id) -> DurableEffectView:
        """All-or-error validation of the entire current tail. Never fsync/repair."""
        with self.locked_view(root_id) as (view, _):
            return view

    def synchronize(self, root_id, ownership) -> DurableEffectView:
        """Attest *current adapter-time* fsync, not historical writer success.

        Requires an already durable directory hierarchy. Sync all ancestors so
        receipts also cover a recently created control-directory entry.
        """
        from .ownership import LocalDomainOwnership
        if not isinstance(ownership, LocalDomainOwnership):
            raise EvidenceError("A live held-domain ownership proof is required")
        ownership.check()
        if self.directory != ownership.path.parent:
            raise EvidenceError("Evidence outside the held control domain")
        try:
            fd = self._open(root_id, writable=True)
            try:
                view = self._read(fd, root_id)
                os.fsync(fd)
                if not self._ancestors_synced:
                    for directory in (self.directory, *self.directory.parents):
                        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
                        try:
                            os.fsync(dir_fd)
                        finally:
                            os.close(dir_fd)
                    self._ancestors_synced = True
                else:
                    dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                ownership.check()
                if self._read(fd, root_id) != view:
                    raise EvidenceError("Effect lineage changed during synchronization")
                result = replace(view, references=tuple(replace(r, sync_disposition=SYNCED) for r in view.references))
                for ref in result.references:
                    self._acknowledged[id(ref)] = ref
                return result
            finally:
                os.close(fd)
        except OSError as error:
            raise EvidenceError("Effect synchronization unacknowledged") from error

    def validate(self, reference: DurableEffectReferenceV1, *, require_sync=False):
        if require_sync and reference.sync_disposition != SYNCED:
            raise EvidenceError("A present-byte inspection is not a sync acknowledgment")
        view = self.inspect(reference.root_effect_log_id)
        wanted = replace(reference, sync_disposition=PRESENT)
        if wanted not in view.references:
            raise EvidenceError("Referenced prefix/record identity changed or disappeared")
        return view

    def require_acknowledgment(self, reference):
        if self._acknowledged.get(id(reference)) is not reference or reference.sync_disposition != SYNCED:
            raise EvidenceError("Reference is a description, not this adapter's live sync acknowledgment")

    def resolve_effect_result(self, receipt, ownership):
        """Synchronize exact JSONL evidence after R-A1 notification returns."""
        from ..journal import dispatch_identity
        from .contracts import SettlementV1

        if (type(receipt) is not SettlementV1 or receipt.entry_disposition != "ENTERED_OUTCOME"
                or receipt.append_disposition != "RECORDED" or receipt.outcome_sequence is None
                or receipt.journal is None or receipt.action is None
                or not any(action is receipt.action for action in receipt.journal.actions)
                or receipt.dispatch_id != receipt.action.execution_id
                or receipt.dispatch_id != dispatch_identity(receipt.action.action_id)
                or receipt.capture is None or receipt.capture.claim is None):
            raise EvidenceError("Exact entered operation receipt required")
        claim = receipt.capture.claim
        if claim.run_id != receipt.journal.run_id:
            raise EvidenceError("Receipt claim belongs to another journal")
        view = self.synchronize(receipt.journal.effects.run_id, ownership)
        if view.history.claim(claim.effect_id) != claim:
            raise EvidenceError("Canonical claim differs from the live receipt")
        return effect_result(view, effect_id=claim.effect_id, action_id=receipt.action.action_id,
                             dispatch_id=receipt.dispatch_id, outcome_sequence=receipt.outcome_sequence)

    def acknowledged(self, reference):
        """Only this live writer adapter can issue a new sync acknowledgment."""
        self.require_acknowledgment(reference)
        return self.validate(reference, require_sync=True)

    def fenced_check_token(self, reference: DurableEffectReferenceV1) -> FencedEvidenceToken:
        """Capture an immutable fence token after validating the reference."""
        root_id = reference.root_effect_log_id
        wanted = replace(reference, sync_disposition=PRESENT)
        with self._locked_file(root_id) as fd:
            info = self._file_info(fd, root_id)
            view = self._read(fd, root_id)
            start = 0
            for actual in view.references:
                if actual == wanted:
                    if _signature(info) != _signature(self._file_info(fd, root_id)):
                        raise EvidenceError("Effect log changed while issuing fence token")
                    return FencedEvidenceToken(root_id, info.st_dev, info.st_ino,
                                               actual.complete_byte_boundary, actual.prefix_digest,
                                               actual.record_digest, start)
                start = actual.complete_byte_boundary
            raise EvidenceError("Referenced prefix/record identity changed or disappeared")

    @contextmanager
    def _locked_file(self, root_id):
        try:
            fd = self._open(root_id)
            try:
                yield fd
            finally:
                os.close(fd)
        except OSError as error:
            raise EvidenceError("Effect log unavailable during fence check") from error

    def verify_fence(self, token: FencedEvidenceToken) -> bool:
        """Hash the exact prefix and record; a stable metadata signature alone is insufficient."""
        if not isinstance(token, FencedEvidenceToken) or token.complete_byte_boundary > self.max_bytes:
            raise EvidenceError("Invalid evidence fence token")
        root_id = token.root_effect_log_id
        with self._locked_file(root_id) as fd:
            before = self._file_info(fd, root_id)
            if (before.st_dev, before.st_ino) != (token.expected_dev, token.expected_ino):
                raise EvidenceError("Effect log file replaced or inode changed")
            if before.st_size < token.complete_byte_boundary:
                raise EvidenceError("Effect log file truncated after validation")
            prefix, record, offset = hashlib.sha256(), hashlib.sha256(), 0
            while offset < token.complete_byte_boundary:
                chunk = os.read(fd, min(65536, token.complete_byte_boundary - offset))
                if not chunk:
                    raise EvidenceError("Effect log short read during fence verification")
                prefix.update(chunk)
                record.update(chunk[max(0, token.record_start - offset):])
                offset += len(chunk)
            if (prefix.hexdigest(), record.hexdigest()) != (token.prefix_digest, token.record_digest):
                raise EvidenceError("Effect log prefix or record bytes modified after validation")
            if _signature(before) != _signature(self._file_info(fd, root_id)):
                raise EvidenceError("Effect log changed during fence verification")
        return True

    def prune(self, root_id: str | None = None) -> None:
        """Prune acknowledged references from memory."""
        if root_id is None:
            self._acknowledged.clear()
        else:
            for key, ref in self._acknowledged.copy().items():
                if ref.root_effect_log_id == root_id:
                    self._acknowledged.pop(key, None)


def reference_dict(reference):
    return asdict(reference)
