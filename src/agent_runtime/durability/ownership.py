"""Explicit POSIX local-domain experiment, never installed as startup policy.

The caller supplies a protected, existing control directory. This module cannot
protect that directory from privileged/in-process writers or qualify storage.
Acquired descriptors are retained until process exit, including on timeouts.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import threading
from uuid import uuid4

from .contracts import Conflict, Disabled, text

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

_OWNERS: list["LocalDomainOwnership"] = []
_REGISTRY_LOCK = threading.Lock()


def _lock_restore_parent(parent, *, exclusive):
    """Lock a stable directory outside the data tree that restore replaces."""
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def exclude_live_restore(parent):
    """Hold the same parent fence that a qualified executor holds shared."""
    if fcntl is None:
        yield  # LocalDomainOwnership is unavailable on this platform.
        return
    fd = _lock_restore_parent(parent, exclusive=True)
    try:
        yield
    finally:
        os.close(fd)


class LocalDomainOwnership:
    """Non-serializable held-lock proof for one canonical database path.

    No close/release API is offered. Hostile lock replacement cannot be fenced
    by flock: bootstrap/tool-path protection is an activation prerequisite.
    """

    def __init__(self):
        raise TypeError("Use explicit acquire")

    @classmethod
    def acquire(cls, database_path, control_directory, *, enabled=False):
        if not enabled:
            raise Disabled("Local ownership experiment is disabled")
        if os.name != "posix" or fcntl is None:
            raise Conflict("No qualified local ownership adapter")
        database = Path(database_path).absolute()
        directory = Path(control_directory).absolute()
        # Reject aliases, including symlinked parents. Do not create paths.
        if database.resolve() != database or directory.resolve() != directory or not directory.is_dir():
            raise Conflict("Ownership requires canonical unaliased paths")
        if directory != database.parent / "effects":
            raise Conflict("One local persistence domain requires its canonical sibling effects directory")
        if database.exists() and (not database.is_file() or database.stat().st_nlink != 1):
            raise Conflict("Database is aliased or not a regular file")
        lock_path = directory / ".executor.lock"
        with _REGISTRY_LOCK:
            if any(o.pid == os.getpid() and (o.database_path == database or o.path == lock_path)
                   for o in _OWNERS):
                raise Conflict("Domain already owned in this process")
            restore_fd = _lock_restore_parent(database.parent.parent, exclusive=False)
            fd = None
            owner = None
            try:
                fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise Conflict("Ownership lock is aliased")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                owner = object.__new__(cls)
                owner.database_path, owner.path = database, lock_path
                owner.fd, owner.restore_fd, owner.pid = fd, restore_fd, os.getpid()
                owner.identity = (info.st_dev, info.st_ino)
                db_info = database.stat() if database.exists() else None
                owner.database_identity = (db_info.st_dev, db_info.st_ino) if db_info else None
                owner.proof_ref = uuid4().hex
                _OWNERS.append(owner)
                owner.check()
            except BaseException:
                if owner in _OWNERS:
                    _OWNERS.remove(owner)
                if fd is not None:
                    os.close(fd)
                os.close(restore_fd)
                raise
            return owner

    def check(self):
        if not any(owner is self for owner in _OWNERS) or self.pid != os.getpid() or self.fd is None:
            raise Conflict("Ownership proof belongs to another process")
        try:
            info, named = os.fstat(self.fd), os.stat(self.path, follow_symlinks=False)
            if (not stat.S_ISREG(named.st_mode) or info.st_nlink != 1 or named.st_nlink != 1
                    or (info.st_dev, info.st_ino) != self.identity
                    or (named.st_dev, named.st_ino) != self.identity
                    or os.get_inheritable(self.fd)):
                raise Conflict("Ownership lock identity changed")
            restore_parent = os.stat(self.database_path.parent.parent, follow_symlinks=False)
            restore_fd = os.fstat(self.restore_fd)
            if (restore_parent.st_dev, restore_parent.st_ino) != (restore_fd.st_dev, restore_fd.st_ino):
                raise Conflict("Restore coordination directory changed")
            if self.database_path.exists():
                database = os.stat(self.database_path, follow_symlinks=False)
                identity = (database.st_dev, database.st_ino)
                if not stat.S_ISREG(database.st_mode) or database.st_nlink != 1:
                    raise Conflict("Database domain is aliased")
                if self.database_identity is None:
                    self.database_identity = identity
                elif self.database_identity != identity:
                    raise Conflict("Database identity changed within the held domain")
            elif self.database_identity is not None:
                raise Conflict("Owned database disappeared")
        except OSError as error:
            raise Conflict("Ownership descriptor is unavailable") from error
        return text(self.proof_ref, "ownership reference")


def _close_descriptors():
    # No LOCK_UN: a fork child shares the parent's open-file description.
    for owner in _OWNERS:
        if owner.fd is not None:
            os.close(owner.fd)
            owner.fd = None
            os.close(owner.restore_fd)
            owner.restore_fd = None


def _after_fork():
    global _REGISTRY_LOCK
    _close_descriptors()
    _OWNERS.clear()
    _REGISTRY_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
# No atexit release. CPython runs atexit handlers while daemon threads (for
# example a B5-L-S caller-loop worker still inside a writer after an incomplete
# drain) can still run and commit. Closing these descriptors there let another
# process acquire the domain and the restore fence before the old writer was
# gone. The kernel releases both flocks when the process is torn down, after
# every thread has stopped.
