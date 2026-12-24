"""Bind a private backing tree to exactly one transaction store before recovery.

The provisioner still owns mounts, immutable ancestry and exclusion of raw
writers. A copied or rolled-back disk is not an authenticated migration.
"""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import stat
from uuid import uuid4


class StorageBindingError(RuntimeError):
    pass


def _create_marker(path, binding):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), 'w', encoding='ascii') as marker:
        json.dump(binding, marker, sort_keys=True)
        marker.flush()
        os.fsync(marker.fileno())
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _read_marker(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as marker:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > 512):
            raise StorageBindingError('Invalid broker storage marker')
        value = json.load(marker)
        if not isinstance(value, dict):
            raise StorageBindingError('Invalid broker storage binding')
        return value


def acquire_storage(workspace: Path, state: Path, *, application_uid: int) -> ExitStack:
    """Lock both identities, verify the pairing, then permit journal replay.

    Never initialize over prior journal/staging data, an ambiguous half-pair
    or an older store. Those require offline recovery, not an automatic reset.
    """
    workspace, state = workspace.resolve(strict=True), state.resolve(strict=True)
    if state.is_relative_to(workspace) or workspace.is_relative_to(state):
        raise StorageBindingError('Workspace and broker state must be disjoint roots')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_DIRECTORY
    with ExitStack() as locks:
        root_fd = os.open(workspace, flags)
        locks.callback(os.close, root_fd)
        fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Respect the pre-existing single-state writer lock during migration.
        fd = os.open(state / 'workspace.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        locks.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
            raise StorageBindingError('Invalid workspace lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        left, right = workspace / '.broker', state / 'binding.json'
        a, b = _read_marker(left), _read_marker(right)
        fields = dict(version=1, application_uid=application_uid, workspace_inode=os.fstat(root_fd).st_ino,
                      state_inode=state.stat().st_ino)
        if a is None and b is None:
            expected = {'workspace.lock', 'journal', 'stage', 'backup'}
            if ({p.name for p in state.iterdir()} != expected or
                    any(any((state / d).iterdir()) for d in ('journal', 'stage', 'backup'))):
                raise StorageBindingError('Unbound nonempty broker store requires offline migration')
            binding = dict(fields, identity=uuid4().hex)
            _create_marker(left, binding)
            _create_marker(right, binding)
        elif (a is None or a != b or set(a) != {*fields, 'identity'}
              or not isinstance(a['identity'], str) or len(a['identity']) != 32
              or any(a.get(k) != v for k, v in fields.items())):
            raise StorageBindingError('Broker state does not belong to this workspace')
        return locks.pop_all()
