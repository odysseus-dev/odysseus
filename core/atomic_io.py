"""Atomic JSON file writes.

Use this everywhere a JSON config file is persisted. A plain `open("w") +
json.dump` truncates the file on first write and only fills it with new
content afterwards — a kill -9 / power loss / OOM in between produces a
truncated or empty file. For password DBs (`auth.json`) and live state
(`sessions.json`, `settings.json`, `integrations.json`, `cookbook_state.json`),
that's a data-loss event.

`atomic_write_json` writes to a sibling tmp file, fsyncs, then `os.replace`s
into place. On POSIX `os.replace` is atomic on the same filesystem.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import functools
import threading
import time
from typing import Any, Optional


_STORE_LOCKS: dict[str, threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
_STORE_ACTIVE_PATHS = threading.local()

# msvcrt.locking(LK_LOCK) gives up after ten one-second retries, while POSIX
# flock(LOCK_EX) waits. Poll the non-blocking form instead so a Windows writer
# waits for a slow holder (an account purge, say) like it does on POSIX.
WINDOWS_LOCK_POLL_SECONDS = 0.05
_WINDOWS_LOCK_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK})


def lock_windows_first_byte(fd: int) -> None:
    """Block until byte 0 of ``fd`` is locked (callers seek to 0 first)."""
    import msvcrt

    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in _WINDOWS_LOCK_BUSY_ERRNOS:
                raise
            time.sleep(WINDOWS_LOCK_POLL_SECONDS)


def store_transaction(path_factory):
    """Serialize a JSON read/modify/write across runtime threads and processes."""
    def decorate(function):
        @functools.wraps(function)
        def locked(*args, **kwargs):
            path = os.path.abspath(str(path_factory())) + ".lock"
            with _STORE_LOCKS_GUARD:
                lock = _STORE_LOCKS.setdefault(path, threading.RLock())
            with lock:
                active = getattr(_STORE_ACTIVE_PATHS, "paths", None)
                if active is None:
                    active = set()
                    _STORE_ACTIVE_PATHS.paths = active
                if path in active:
                    return function(*args, **kwargs)
                active.add(path)
                try:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "a+b") as handle:
                        if os.name == "nt":
                            import msvcrt
                            if os.fstat(handle.fileno()).st_size == 0:
                                handle.write(b"0")
                                handle.flush()
                            handle.seek(0)
                            lock_windows_first_byte(handle.fileno())
                        else:
                            import fcntl
                            fcntl.flock(handle, fcntl.LOCK_EX)
                        try:
                            return function(*args, **kwargs)
                        finally:
                            if os.name == "nt":
                                handle.seek(0)
                                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                            else:
                                fcntl.flock(handle, fcntl.LOCK_UN)
                finally:
                    active.discard(path)
        return locked
    return decorate


def _open_atomic_tmp(tmp: str, *, mode: Optional[int], binary: bool):
    """Create a fresh temporary file exclusively, enforcing POSIX mode from open."""
    if mode is None:
        return open(tmp, "wb" if binary else "w", encoding=None if binary else "utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    if binary and hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(tmp, flags, mode)
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        return os.fdopen(fd, "wb" if binary else "w", encoding=None if binary else "utf-8")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _check_destination_symlink(path: str, reject_symlink: bool) -> None:
    if reject_symlink and os.path.islink(path):
        raise ValueError(f"Refusing to write through symlink destination: {path}")


def atomic_write_json(
    path: str,
    data: Any,
    *,
    indent: Optional[int] = None,
    mode: Optional[int] = None,
    reject_symlink: bool = False,
) -> None:
    """Atomically persist `data` as JSON at `path`.

    The temp file uses a random suffix so two concurrent writers saving the
    same file don't collide on the rename target. A PID suffix does not do
    this: the PID is constant for the life of a process, so two writers on
    the same path within one process (or one single-process container, where
    the PID never changes at all) still race for the same temp file.
    """
    _check_destination_symlink(path, reject_symlink)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{secrets.token_hex(8)}"

    try:
        with _open_atomic_tmp(tmp, mode=mode, binary=False) as f:
            json.dump(data, f, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        # Directly unlink to avoid a check-then-act race condition.
        # Swallows FileNotFoundError (on success path) and other cleanup OSErrors.
        try:
            os.unlink(tmp)
        except OSError:
            pass


def atomic_write_text(
    path: str,
    text: str,
    *,
    mode: Optional[int] = None,
    reject_symlink: bool = False,
) -> None:
    if not isinstance(text, str):
        raise TypeError("atomic_write_text expects a string")
    _check_destination_symlink(path, reject_symlink)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{secrets.token_hex(8)}"

    try:
        with _open_atomic_tmp(tmp, mode=mode, binary=False) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        # Directly unlink to avoid a check-then-act race condition.
        # Swallows FileNotFoundError (on success path) and other cleanup OSErrors.
        try:
            os.unlink(tmp)
        except OSError:
            pass


def atomic_write_bytes(
    path: str,
    payload: bytes,
    *,
    mode: Optional[int] = None,
    reject_symlink: bool = False,
) -> None:
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError("atomic_write_bytes expects bytes")
    _check_destination_symlink(path, reject_symlink)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{secrets.token_hex(8)}"

    try:
        with _open_atomic_tmp(tmp, mode=mode, binary=True) as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
