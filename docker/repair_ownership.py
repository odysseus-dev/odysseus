#!/usr/bin/env python3
"""Confined, symlink-safe container ownership repair for docker/entrypoint.sh.

Operates via file descriptors (O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC) and
dir_fd-relative fstatat/fchownat calls so privileged root initialization cannot
follow untrusted symlinks, traverse parent symlinks, cross nested mount points
(including same-filesystem bind mounts), or be redirected by concurrent path
substitution.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
from pathlib import Path

BROAD_MOUNT_ROOTS = frozenset({
    "/",
    "/home",
    "/srv",
    "/var",
    "/usr",
    "/opt",
    "/tmp",
    "/mnt",
    "/media",
})

APP_EXCLUDED_SUBTREES = frozenset({
    "/app/data",
    "/app/logs",
    "/app/.ssh",
    "/app/.cache",
    "/app/.local",
})

SINGLE_DIR_REPAIRS = (
    "/app/.cache",
    "/app/.cache/huggingface",
)

BIND_MOUNT_REPAIRS = (
    "/app/data",
    "/app/logs",
    "/app/.ssh",
    "/app/.local",
)

_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | os.O_DIRECTORY
    | os.O_NOFOLLOW
    | getattr(os, "O_CLOEXEC", 0)
)


def _unescape_mountinfo(field: str) -> str:
    return _OCTAL_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), field)


def _normalize_mount_path(path: str) -> str:
    cleaned = os.path.normpath(path)
    return cleaned if cleaned else "/"


def parse_mountinfo(text: str) -> dict[str, str]:
    """Return mapping of mount_point -> mount_root from /proc/self/mountinfo."""
    mounts: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split(" ")
        if len(parts) < 5:
            continue
        mount_root = _normalize_mount_path(_unescape_mountinfo(parts[3]))
        mount_point = _normalize_mount_path(_unescape_mountinfo(parts[4]))
        mounts[mount_point] = mount_root
    return mounts


def load_mountinfo(path: str = "/proc/self/mountinfo") -> dict[str, str]:
    try:
        return parse_mountinfo(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return {}


def is_broad_mount_root(mount_root: str | None) -> bool:
    if not mount_root:
        return False
    return _normalize_mount_path(mount_root) in BROAD_MOUNT_ROOTS


def open_dir_nofollow(path: str) -> int | None:
    """Open an absolute directory path verifying every component is non-symlink."""
    if not path or not os.path.isabs(path):
        return None
    parts = [p for p in path.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return None

    try:
        cur_fd = os.open("/", _DIR_OPEN_FLAGS)
    except OSError:
        return None

    for part in parts:
        try:
            next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
        except OSError:
            os.close(cur_fd)
            return None
        os.close(cur_fd)
        cur_fd = next_fd
    return cur_fd


def _fchown_if_needed(fd: int, st: os.stat_result, uid: int, gid: int) -> None:
    if st.st_uid != uid or st.st_gid != gid:
        try:
            os.fchown(fd, uid, gid)
        except OSError:
            pass


def _fchownat_nofollow_if_needed(
    dir_fd: int, name: str, st: os.stat_result, uid: int, gid: int
) -> None:
    if st.st_uid != uid or st.st_gid != gid:
        try:
            os.chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            pass


def repair_single_dir(path: str, uid: int, gid: int) -> bool:
    """Repair ownership of a single directory without dereferencing symlinks."""
    fd = open_dir_nofollow(path)
    if fd is None:
        return False
    try:
        st = os.fstat(fd)
        _fchown_if_needed(fd, st, uid, gid)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def repair_tree(
    root_path: str,
    uid: int,
    gid: int,
    *,
    exclude_paths: frozenset[str] = frozenset(),
    mount_points: frozenset[str] = frozenset(),
) -> bool:
    """Recursively repair ownership within root_path without crossing mounts or symlinks."""
    norm_root = _normalize_mount_path(root_path)
    norm_excludes = frozenset(_normalize_mount_path(p) for p in exclude_paths)
    norm_mounts = frozenset(_normalize_mount_path(p) for p in mount_points)

    root_fd = open_dir_nofollow(norm_root)
    if root_fd is None:
        return False

    try:
        root_st = os.fstat(root_fd)
        root_dev = root_st.st_dev
        _fchown_if_needed(root_fd, root_st, uid, gid)
    except OSError:
        os.close(root_fd)
        return False

    stack: list[tuple[int, str]] = [(root_fd, norm_root)]
    try:
        while stack:
            cur_fd, cur_path = stack.pop()
            try:
                try:
                    entries = list(os.scandir(cur_fd))
                except OSError:
                    continue

                for entry in entries:
                    name = entry.name
                    child_path = (
                        f"/{name}" if cur_path == "/" else f"{cur_path}/{name}"
                    )
                    if child_path in norm_excludes or child_path in norm_mounts:
                        continue

                    try:
                        st = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                    except OSError:
                        continue

                    mode = st.st_mode
                    if stat.S_ISLNK(mode):
                        # Update only the symlink inode itself; never dereference target.
                        _fchownat_nofollow_if_needed(cur_fd, name, st, uid, gid)
                        continue

                    if stat.S_ISDIR(mode):
                        try:
                            child_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                        except OSError:
                            continue
                        try:
                            child_st = os.fstat(child_fd)
                        except OSError:
                            os.close(child_fd)
                            continue
                        if child_st.st_dev != root_dev:
                            os.close(child_fd)
                            continue
                        _fchown_if_needed(child_fd, child_st, uid, gid)
                        stack.append((child_fd, child_path))
                        continue

                    _fchownat_nofollow_if_needed(cur_fd, name, st, uid, gid)
            finally:
                os.close(cur_fd)
    finally:
        for leftover_fd, _ in stack:
            try:
                os.close(leftover_fd)
            except OSError:
                pass
    return True


def repair_bind_mount(
    path: str, uid: int, gid: int, mounts: dict[str, str]
) -> bool:
    norm_path = _normalize_mount_path(path)
    mount_root = mounts.get(norm_path)
    if is_broad_mount_root(mount_root):
        print(
            f"Skipping recursive ownership repair for {norm_path} because it maps to broad host path {mount_root}",
            file=sys.stderr,
        )
        return repair_single_dir(norm_path, uid, gid)

    return repair_tree(
        norm_path,
        uid,
        gid,
        mount_points=frozenset(mounts.keys()),
    )


def repair_container_paths(
    uid: int, gid: int, *, mountinfo_path: str = "/proc/self/mountinfo"
) -> None:
    mounts = load_mountinfo(mountinfo_path)
    mount_points = frozenset(mounts.keys())

    repair_tree(
        "/app",
        uid,
        gid,
        exclude_paths=APP_EXCLUDED_SUBTREES,
        mount_points=mount_points,
    )
    for single_dir in SINGLE_DIR_REPAIRS:
        repair_single_dir(single_dir, uid, gid)
    for bind_dir in BIND_MOUNT_REPAIRS:
        repair_bind_mount(bind_dir, uid, gid, mounts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", type=int, required=True)
    parser.add_argument("--gid", type=int, required=True)
    args = parser.parse_args(argv)
    if args.uid <= 0 or args.gid <= 0:
        print("Refusing ownership repair for non-positive UID/GID", file=sys.stderr)
        return 1
    repair_container_paths(args.uid, args.gid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
