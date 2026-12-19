"""Confinement and identity checks for indexed account-deletion obligations.

Historical names are accepted only for cleanup, not for download or new uploads.
An index row is not permission to unlink a different file or traverse a symlink.
"""
from __future__ import annotations

import contextlib
import hashlib
import ntpath
import os
import re
import stat
from pathlib import Path


class UploadCleanupSafetyError(RuntimeError):
    """Cleanup cannot prove that destructive work is safe."""


# Before #1756, the upload writer appended splitext(secure_filename)[1]
# directly to a UUID hex string. secure_filename retained ASCII "_" and "-".
_LEGACY_ID = r"[0-9a-fA-F]{32}(?:\.[A-Za-z0-9_-]{0,222})?"
_LEGACY_ID_RE = re.compile(_LEGACY_ID)
_LEGACY_REF_RE = re.compile(
    rf"(?<![0-9a-fA-F])({_LEGACY_ID})(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])"
)


def is_deletion_upload_id(value: str) -> bool:
    return isinstance(value, str) and _LEGACY_ID_RE.fullmatch(value) is not None


def legacy_reference_at(value: str, start: int):
    """Expand a canonical reference match to its historical filename, if any."""
    match = _LEGACY_REF_RE.match(value, start)
    return match.group(1) if match else None


def _stat(path):
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _is_link(path, status):
    # Python 3.10/3.11 lack os.path.isjunction; Windows reparse attributes
    # still let us reject junctions and other parent reparse points.
    return (stat.S_ISLNK(status.st_mode)
            or bool(getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
            or getattr(os.path, "isjunction", lambda _: False)(path))


def _relative_to_root(root, path):
    """Accept the configured root alias, not aliases below that root."""
    absolute = os.path.abspath(path)
    for base in (os.path.abspath(root), os.path.realpath(root)):
        try:
            relative = os.path.relpath(absolute, base)
        except ValueError:
            continue
        if relative != "." and relative != ".." and not relative.startswith(".." + os.sep):
            return relative
    return None


def _check_path(root, relative):
    """Return a canonical-parent entry path, including an unfollowed leaf link."""
    parts = Path(relative).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise UploadCleanupSafetyError("owned upload path cannot be safely confined")
    path = os.path.realpath(root)
    for part in parts[:-1]:
        path = os.path.join(path, part)
        status = _stat(path)
        if status is not None and (_is_link(path, status) or not stat.S_ISDIR(status.st_mode)):
            raise UploadCleanupSafetyError("owned upload parent cannot be safely confined")
    path = os.path.join(path, parts[-1])
    status = _stat(path)
    if status is not None and not (stat.S_ISREG(status.st_mode) or stat.S_ISLNK(status.st_mode)):
        raise UploadCleanupSafetyError("owned upload is not a regular file or leaf symlink")
    return path, status


@contextlib.contextmanager
def _open_parent(root, relative):
    """Pin each POSIX directory without following links; close on every exit."""
    parts = Path(relative).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        fd = os.open(os.path.realpath(root), flags)
        stack.callback(os.close, fd)
        for part in parts[:-1]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd, parts[-1]


def _supports_dirfd():
    return os.name == "posix" and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd


def _check_checksum(root, path, info):
    expected = info.get("checksum_sha256") or info.get("hash")
    if not isinstance(expected, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
        raise UploadCleanupSafetyError("relocated or backup-only upload requires a verified checksum")
    relative = _relative_to_root(root, path)
    if relative is None:
        raise UploadCleanupSafetyError("relocated upload cannot be safely confined")
    path, status = _check_path(root, relative)
    if status is None or not stat.S_ISREG(status.st_mode):
        raise UploadCleanupSafetyError("relocated upload is not a verified regular file")
    digest = hashlib.sha256()
    if _supports_dirfd():
        with _open_parent(root, relative) as (parent, leaf):
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise UploadCleanupSafetyError("relocated upload is not a verified regular file")
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
    else:
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    if digest.hexdigest() != expected.lower():
        raise UploadCleanupSafetyError("relocated or backup-only upload checksum does not match")


class DeletionPaths:
    """Resolve historical rows and lazily discover displaced files once."""

    def __init__(self, root):
        self.root = root
        self._locations = None

    def _find(self, uid):
        if self._locations is None:
            self._locations = {}

            def raise_error(exc):
                raise exc

            # Never follow a directory link/junction. Hidden directories are
            # application internals, not historical upload storage.
            for parent, dirs, files in os.walk(os.path.realpath(self.root), followlinks=False, onerror=raise_error):
                dirs[:] = [
                    name for name in dirs
                    if not name.startswith(".") and not _is_link(
                        os.path.join(parent, name), os.lstat(os.path.join(parent, name))
                    )
                ]
                for name in files:
                    if is_deletion_upload_id(name):
                        self._locations.setdefault(os.path.normcase(name), []).append(os.path.join(parent, name))
        return self._locations.get(os.path.normcase(uid), [])

    def resolve(self, info, *, verify_checksum=False):
        """Return (entry path or None, repaired stored path or None).

        Missing *confined* indexed paths are idempotent on retry, after checking
        for a displaced copy. A missing external path alone proves nothing.
        A displaced file must have the exact historical ID and recorded digest.
        """
        uid = info.get("id")
        stored = info.get("path")
        if not is_deletion_upload_id(uid):
            raise UploadCleanupSafetyError("owned upload has an unrecognized historical identity")
        if os.name == "nt" and uid.endswith("."):
            raise UploadCleanupSafetyError("historical trailing-dot upload requires operator recovery")
        if not isinstance(stored, str) or not stored or any(ch in stored for ch in ("\x00", "\r", "\n")):
            raise UploadCleanupSafetyError("owned upload has no usable stored path")
        if ".." in Path(stored).parts or ".." in stored.replace("\\", "/").split("/"):
            raise UploadCleanupSafetyError("owned upload path cannot be safely confined")
        if os.path.normcase(ntpath.basename(stored)) != os.path.normcase(uid):
            raise UploadCleanupSafetyError("owned upload path identity does not match its index")
        relative = _relative_to_root(self.root, stored)
        if relative is not None:
            if os.path.normcase(os.path.basename(relative)) != os.path.normcase(uid):
                raise UploadCleanupSafetyError("owned upload native path identity does not match its index")
            candidate, status = _check_path(self.root, relative)
            if status is not None:
                if verify_checksum:
                    _check_checksum(self.root, candidate, info)
                return candidate, None
        elif _stat(stored) is not None:
            raise UploadCleanupSafetyError("owned upload path cannot be safely confined")
        matches = self._find(uid)
        if len(matches) > 1:
            raise UploadCleanupSafetyError("owned upload has multiple possible relocated paths")
        if not matches:
            if relative is not None:
                return None, None
            raise UploadCleanupSafetyError("missing external upload path requires operator recovery")
        repaired = matches[0]
        _check_checksum(self.root, repaired, info)
        return repaired, repaired


def unlink_confined_upload(root, path):
    """Unlink only a verified in-root entry, never a link target.

    POSIX uses directory-relative unlink to prevent parent symlink substitution
    between validation and deletion. Windows rejects links/junctions in the
    parent chain immediately before unlink; native platform testing is needed.
    """
    relative = _relative_to_root(root, path)
    if relative is None:
        raise UploadCleanupSafetyError("owned upload path cannot be safely confined")
    path, status = _check_path(root, relative)
    if status is None:
        return
    try:
        if _supports_dirfd():
            with _open_parent(root, relative) as (parent, leaf):
                status = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                if not (stat.S_ISREG(status.st_mode) or stat.S_ISLNK(status.st_mode)):
                    raise UploadCleanupSafetyError("owned upload changed to an unsafe entry")
                os.unlink(leaf, dir_fd=parent)
                os.fsync(parent)
        else:
            os.unlink(path)
    except FileNotFoundError:
        return
