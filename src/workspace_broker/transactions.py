"""Durable, broker-owned patch transactions for a protected workspace.

The caller must provision the workspace and state directory under a credential
that untrusted application-UID processes cannot use. This module never grants
that OS boundary itself. All mutation happens under one broker process lock.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
from typing import Callable

from .storage import acquire_storage


class TransactionError(RuntimeError):
    pass


class RecoveryRequired(TransactionError):
    pass


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _persist(path: Path, value: dict) -> None:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    temporary = path.with_name(path.name + ".writing")
    with open(temporary, "xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _sync_dir(path.parent)


def _check_write_directory(fd):
    from src.agent_runtime.path_policy import git_metadata_directory

    if git_metadata_directory(dir_fd=fd):
        raise TransactionError("Protected patches cannot modify Git metadata")


def _relative(value: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise ValueError("Invalid workspace-relative target")
    parts = value.split("/")
    if (value.startswith("/") or parts[0] == ".broker" or any(p in {"", ".", ".."} for p in parts)
            or any("\n" in p or "\r" in p for p in parts)):
        raise ValueError("Invalid workspace-relative target")
    return tuple(parts)


@dataclass(frozen=True)
class Mutation:
    path: str
    kind: str
    expected_sha256: str | None
    content: bytes | None

    def __post_init__(self) -> None:
        _relative(self.path)
        if self.kind not in {"add", "update", "delete"}:
            raise ValueError("Unknown mutation")
        if self.kind == "add":
            if self.expected_sha256 is not None or not isinstance(self.content, bytes):
                raise ValueError("Add requires bytes and no prior identity")
        elif (not isinstance(self.expected_sha256, str)
              or len(self.expected_sha256) != 64
              or any(c not in "0123456789abcdef" for c in self.expected_sha256)
              or (self.kind == "delete" and self.content is not None)
              or (self.kind == "update" and not isinstance(self.content, bytes))):
            raise ValueError("Invalid existing-resource mutation")


class WorkspaceTransactions:
    """One protected workspace, with rollback-before-readiness recovery.

    ``workspace`` and ``state`` must be private broker-owned directories on the
    same filesystem. The broker bootstrap must verify those facts before use.
    """

    def __init__(self, workspace: Path, state: Path, *,
                 expected_broker_uid: int, expected_application_uid: int):
        self.workspace = Path(workspace)
        self.state = Path(state)
        self.journal = self.state / "journal"
        self.stage = self.state / "stage"
        self.backup = self.state / "backup"
        if (type(expected_broker_uid) is not int or type(expected_application_uid) is not int
                or expected_broker_uid == expected_application_uid
                or os.geteuid() != expected_broker_uid):
            raise TransactionError("Broker credential is not separate from application")
        for directory in (self.workspace, self.state, self.journal, self.stage, self.backup):
            info = directory.lstat()
            if (not directory.is_dir() or directory.is_symlink()
                    or info.st_uid != expected_broker_uid or info.st_mode & 0o077):
                raise TransactionError("Broker directory is not private to its credential")
        if len({os.stat(p).st_dev for p in (self.workspace, self.state, self.stage, self.backup)}) != 1:
            raise TransactionError("Broker storage spans filesystems")
        self._mutex = threading.RLock()
        self._storage = acquire_storage(self.workspace, self.state, application_uid=expected_application_uid)
        self._blocked = False
        try:
            self.recover()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._storage.close()

    def _parent(self, relative: str, *, create: bool = False, writing: bool = False) -> tuple[int, str, Path]:
        parts = _relative(relative)
        fd = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        parent = self.workspace
        try:
            if writing:
                _check_write_directory(fd)
            for part in parts[:-1]:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                os.close(fd)
                fd = next_fd
                if writing:
                    _check_write_directory(fd)
                parent = parent / part
            return fd, parts[-1], parent
        except BaseException:
            os.close(fd)
            raise

    def _missing_parents(self, relative: str) -> tuple[str, ...]:
        parts = _relative(relative)[:-1]
        fd = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        missing = False
        result = []
        try:
            _check_write_directory(fd)
            for index, part in enumerate(parts):
                if missing:
                    result.append("/".join(parts[:index + 1]))
                    continue
                try:
                    next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                      dir_fd=fd)
                except FileNotFoundError:
                    missing = True
                    result.append("/".join(parts[:index + 1]))
                    continue
                os.close(fd)
                fd = next_fd
                _check_write_directory(fd)
            return tuple(result)
        finally:
            os.close(fd)

    @staticmethod
    def _identity(fd: int, leaf: str, *, staged_link: bool = False) -> tuple[int, int, str] | None:
        try:
            info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink not in ({1, 2} if staged_link else {1}):
            raise TransactionError("Target is linked or not a private regular file")
        handle = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            observed = os.fstat(handle)
            if (observed.st_dev, observed.st_ino) != (info.st_dev, info.st_ino):
                raise TransactionError("Target changed during identity read")
            hasher = hashlib.sha256()
            while chunk := os.read(handle, 1024 * 1024):
                hasher.update(chunk)
            return observed.st_dev, observed.st_ino, hasher.hexdigest()
        finally:
            os.close(handle)

    def read_sealed(self, path: str, identity: tuple[int, int, str], offset: int,
                    length: int) -> tuple[bytes, bool]:
        """Read a slice while checking the exact sealed object under broker serialization."""
        fd, leaf, _ = self._parent(path)
        try:
            handle = os.open(leaf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                before = os.fstat(handle)
                if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                        or (before.st_dev, before.st_ino) != identity[:2] or offset > before.st_size):
                    raise TransactionError("Target read differs from its sealed identity")
                content = os.pread(handle, length, offset)
                hasher = hashlib.sha256()
                while chunk := os.read(handle, 1024 * 1024):
                    hasher.update(chunk)
                after = os.fstat(handle)
                if ((before.st_ctime_ns, before.st_size) != (after.st_ctime_ns, after.st_size)
                        or hasher.hexdigest() != identity[2]
                        or len(content) != min(length, before.st_size - offset)):
                    raise TransactionError("Target read differs from its sealed bytes")
                return content, offset + len(content) == before.st_size
            finally:
                os.close(handle)
        finally:
            os.close(fd)

    def _record_path(self, operation_id: str) -> Path:
        if (not isinstance(operation_id, str) or not operation_id
                or len(operation_id) > 128
                or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in operation_id)):
            raise ValueError("Invalid operation ID")
        return self.journal / (operation_id + ".json")

    def status(self, operation_id: str, operation_digest: str, dispatch_id: str | None = None) -> dict | None:
        path = self._record_path(operation_id)
        if not path.exists():
            return None
        record = json.loads(path.read_text())
        if record["operation_digest"] != operation_digest:
            raise TransactionError("Operation ID replay with altered material")
        if dispatch_id is not None and record.get("dispatch_id") != dispatch_id:
            raise TransactionError("Operation ID replay with altered dispatch")
        return record

    def refuse(self, operation_id: str, operation_digest: str, dispatch_id: str) -> dict:
        """Durably consume a well-formed dispatch that cannot enter mutation."""
        with self._mutex:
            prior = self.status(operation_id, operation_digest, dispatch_id)
            if prior is not None:
                return prior
            record = {"operation_id": operation_id, "operation_digest": operation_digest,
                      "dispatch_id": dispatch_id, "phase": "refused_before_entry",
                      "mutation_attempted": False, "entries": []}
            _persist(self._record_path(operation_id), record)
            return record

    def execute(self, operation_id: str, operation_digest: str,
                mutations: tuple[Mutation, ...], *,
                checkpoint: Callable[[str], None] | None = None,
                dispatch_id: str = "") -> dict:
        """Reserve once, stage, mutate, verify, then durably settle.

        An identical replay returns its recorded status and never re-enters.
        A caller may use ``checkpoint`` to inject a failure in isolated tests.
        """
        with self._mutex:
            if self._blocked:
                raise RecoveryRequired("Unresolved transaction blocks this workspace")
            prior = self.status(operation_id, operation_digest, dispatch_id or None)
            if prior is not None:
                return prior
            if not mutations or len(mutations) > 4096:
                raise ValueError("Invalid mutation count")
            paths = [m.path for m in mutations]
            if len(paths) != len(set(paths)):
                raise ValueError("Duplicate mutation target")
            if any(a.startswith(b + "/") for a in paths for b in paths if a != b):
                raise ValueError("Nested mutation targets")
            record_path = self._record_path(operation_id)
            entries = []
            record = {"operation_id": operation_id, "operation_digest": operation_digest,
                      "dispatch_id": dispatch_id,
                      "phase": "reserved", "mutation_attempted": False,
                      "entries": entries, "created_dirs": []}
            _persist(record_path, record)
            try:
                for index, mutation in enumerate(mutations):
                    absent_parents = self._missing_parents(mutation.path)
                    if absent_parents:
                        if mutation.kind != "add":
                            raise TransactionError("Existing target parent is absent")
                        identity = None
                        record["created_dirs"].extend(absent_parents)
                    else:
                        parent_fd, leaf, parent = self._parent(mutation.path)
                        try:
                            identity = self._identity(parent_fd, leaf)
                            prior_mode = (os.stat(leaf, dir_fd=parent_fd,
                                                  follow_symlinks=False).st_mode & 0o777) if identity else None
                        finally:
                            os.close(parent_fd)
                    if absent_parents:
                        prior_mode = None
                    if mutation.kind == "add":
                        if identity is not None:
                            raise TransactionError("Add target already exists")
                    elif identity is None or identity[2] != mutation.expected_sha256:
                        raise TransactionError("Existing target identity mismatch")
                    entry = {"path": mutation.path, "kind": mutation.kind,
                             "prior": list(identity) if identity else None,
                             "prior_mode": prior_mode,
                             "after_sha256": _digest(mutation.content) if mutation.content is not None else None,
                             "stage": f"{operation_id}-{index}", "backup": f"{operation_id}-{index}"}
                    if (self.stage / entry["stage"]).exists() or (self.backup / entry["backup"]).exists():
                        raise RecoveryRequired("Orphan transaction material requires inspection")
                    entries.append(entry)
                    if mutation.content is not None:
                        stage_path = self.stage / entry["stage"]
                        handle = os.open(stage_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o600)
                        with os.fdopen(handle, "wb") as stream:
                            stream.write(mutation.content)
                            stream.flush()
                            if prior_mode is not None:
                                os.fchmod(stream.fileno(), prior_mode)
                            os.fsync(stream.fileno())
                        staged = os.stat(stage_path, follow_symlinks=False)
                        entry["staged_identity"] = [staged.st_dev, staged.st_ino]
                _sync_dir(self.stage)
                record["created_dirs"] = sorted(set(record["created_dirs"]),
                                                key=lambda p: (p.count("/"), p))
                record["phase"] = "prepared"
                _persist(record_path, record)
                if checkpoint:
                    checkpoint("prepared")
                record["phase"] = "entered"
                record["mutation_attempted"] = True
                _persist(record_path, record)
                for entry in entries:
                    parent_fd, leaf, parent = self._parent(
                        entry["path"], create=entry["kind"] == "add", writing=True)
                    try:
                        current = self._identity(parent_fd, leaf)
                        prior_identity = tuple(entry["prior"]) if entry["prior"] else None
                        if current != prior_identity:
                            raise TransactionError("Target changed before commit")
                        if prior_identity:
                            backup_fd = self._dir_fd(self.backup)
                            try:
                                os.rename(leaf, entry["backup"], src_dir_fd=parent_fd,
                                          dst_dir_fd=backup_fd)
                            finally:
                                os.close(backup_fd)
                        if entry["kind"] != "delete":
                            stage_fd = self._dir_fd(self.stage)
                            try:
                                if entry["kind"] == "add":
                                    os.link(entry["stage"], leaf, src_dir_fd=stage_fd, dst_dir_fd=parent_fd,
                                            follow_symlinks=False)
                                    os.unlink(entry["stage"], dir_fd=stage_fd)
                                else:
                                    os.rename(entry["stage"], leaf, src_dir_fd=stage_fd, dst_dir_fd=parent_fd)
                            finally:
                                os.close(stage_fd)
                        os.fsync(parent_fd)
                    finally:
                        os.close(parent_fd)
                    if checkpoint:
                        checkpoint("mutated:" + entry["path"])
                _sync_dir(self.backup)
                _sync_dir(self.stage)
                observed = []
                for entry in entries:
                    fd, leaf, _ = self._parent(entry["path"])
                    try:
                        current = self._identity(fd, leaf)
                    finally:
                        os.close(fd)
                    if ((entry["kind"] == "delete" and current is not None)
                            or (entry["kind"] != "delete" and (current is None or current[2] != entry["after_sha256"]))):
                        raise TransactionError("Post-state mismatch")
                    observed.append({"path": entry["path"], "kind": entry["kind"],
                                     "sha256": current[2] if current else None})
                record["phase"] = "verified_commit"
                record["post_state"] = observed
                _persist(record_path, record)
                self._cleanup(entries)
                return record
            except BaseException:
                if record_path.exists():
                    record = json.loads(record_path.read_text())
                    if record["phase"] not in {"verified_commit", "verified_rollback", "refused_before_entry"}:
                        try:
                            self._rollback(record)
                            record["phase"] = ("verified_rollback" if record["mutation_attempted"]
                                               else "refused_before_entry")
                            _persist(record_path, record)
                            self._cleanup(entries)
                        except BaseException:
                            record["phase"] = "uncertain_partial"
                            _persist(record_path, record)
                            self._blocked = True
                    return record
                self._cleanup(entries)
                raise

    @staticmethod
    def _dir_fd(path: Path) -> int:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)

    def _rollback(self, record: dict) -> None:
        for entry in reversed(record["entries"]):
            try:
                fd, leaf, _ = self._parent(entry["path"])
            except FileNotFoundError:
                if entry["prior"] is None:
                    continue
                raise
            backup_fd = self._dir_fd(self.backup)
            try:
                current = self._identity(fd, leaf, staged_link=True)
                prior = tuple(entry["prior"]) if entry["prior"] else None
                backup = self._identity(backup_fd, entry["backup"])
                if backup is not None:
                    if prior is None or backup != prior:
                        raise TransactionError("Backup identity mismatch")
                    if current is not None:
                        if current[:2] != tuple(entry["staged_identity"]) or current[2] != entry["after_sha256"]:
                            raise TransactionError("Rollback target was substituted")
                        os.unlink(leaf, dir_fd=fd)
                    os.rename(entry["backup"], leaf, src_dir_fd=backup_fd, dst_dir_fd=fd)
                elif prior is None:
                    if current is not None:
                        if current[:2] != tuple(entry["staged_identity"]) or current[2] != entry["after_sha256"]:
                            raise TransactionError("Rollback target was substituted")
                        os.unlink(leaf, dir_fd=fd)
                elif current != prior:
                    raise TransactionError("Original target unavailable for rollback")
                os.fsync(fd)
            finally:
                os.close(backup_fd)
                os.close(fd)
        for directory in sorted(record.get("created_dirs", ()), key=lambda p: (-p.count("/"), p)):
            try:
                parent_fd, leaf, _ = self._parent(directory)
            except FileNotFoundError:
                continue
            try:
                os.rmdir(leaf, dir_fd=parent_fd)
                os.fsync(parent_fd)
            except FileNotFoundError:
                pass
            finally:
                os.close(parent_fd)
        for entry in record["entries"]:
            try:
                fd, leaf, _ = self._parent(entry["path"])
            except FileNotFoundError:
                if entry["prior"] is None:
                    continue
                raise
            try:
                current = self._identity(fd, leaf)
                prior = tuple(entry["prior"]) if entry["prior"] else None
                if current != prior:
                    raise TransactionError("Rollback post-state mismatch")
            finally:
                os.close(fd)
        _sync_dir(self.backup)

    def _cleanup(self, entries: list[dict]) -> None:
        for entry in entries:
            for directory, name in ((self.stage, entry["stage"]), (self.backup, entry["backup"])):
                try:
                    (directory / name).unlink()
                except FileNotFoundError:
                    pass
        _sync_dir(self.stage)
        _sync_dir(self.backup)

    def recover(self) -> None:
        with self._mutex:
            for temporary in self.journal.glob("*.json.writing"):
                # The durable record is either its old value or absent. No
                # mutation starts before the first record rename and fsync.
                temporary.unlink()
            _sync_dir(self.journal)
            for path in sorted(self.journal.glob("*.json")):
                record = json.loads(path.read_text())
                if record["phase"] in {"verified_commit", "verified_rollback", "refused_before_entry"}:
                    self._cleanup(record["entries"])
                    continue
                if record["phase"] == "uncertain_partial":
                    self._blocked = True
                    continue
                try:
                    self._rollback(record)
                    record["phase"] = ("verified_rollback" if record["mutation_attempted"]
                                       else "refused_before_entry")
                    _persist(path, record)
                    self._cleanup(record["entries"])
                except BaseException:
                    record["phase"] = "uncertain_partial"
                    _persist(path, record)
                    self._blocked = True
