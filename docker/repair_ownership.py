#!/usr/bin/env python3
"""Align fixed writable directory roots without walking persisted content."""

import argparse
import errno
import os
import re
import sys
from contextlib import ExitStack
from pathlib import Path

IMAGE_DIRS = (".cache", ".npm", "bin", ".config", "llama.cpp", "services/cache/search")
VOLUME_DIRS = ("data", "logs", ".ssh", ".local", ".cache/huggingface")
BROAD_ROOTS = frozenset({
    "/", "/home", "/srv", "/var", "/usr", "/opt", "/tmp", "/mnt", "/media",
    "/etc", "/root", "/run", "/dev", "/proc", "/sys",
})
DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY
# These failures may reflect the volume filesystem or server-side ownership policy.
DEFERRED_CHOWN_ERRORS = frozenset({errno.EPERM, errno.EACCES, errno.EROFS, errno.EOPNOTSUPP})


def load_mounts():
    """Read the kernel mount IDs and published mount roots in this namespace."""
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text(
        encoding="utf-8", errors="surrogateescape"
    ).splitlines():
        fields = line.split()
        if len(fields) < 10 or "-" not in fields[6:]:
            raise ValueError("malformed mount information")
        root, target = (
            re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), field)
            for field in fields[3:5]
        )
        mounts[int(fields[0])] = (root, target)
    if not mounts:
        raise ValueError("empty mount information")
    return mounts


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("kernel did not report the directory descriptor's mount ID")


def open_dir(path, stack, parent=None):
    fd = os.open(path, DIR_FLAGS, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def trusted_parent(fd, app_mount, path):
    info = os.fstat(fd)
    if mount_id(fd) != app_mount or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f"{path}: expected an image-owned parent directory writable only by root")


def plan_repairs(stack, uid, gid):
    mounts = load_mounts()
    root = open_dir("/", stack)
    app_mount = mount_id(root)
    if mounts.get(app_mount, (None, None))[1] != "/":
        raise ValueError("could not verify the container root mount")
    app = open_dir("app", stack, root)
    trusted_parent(app, app_mount, "/app")
    services = open_dir("services", stack, app)
    trusted_parent(services, app_mount, "/app/services")
    search_parent = open_dir("cache", stack, services)
    trusted_parent(search_parent, app_mount, "/app/services/cache")
    cache = open_dir(".cache", stack, app)

    planned = []
    for path in (*IMAGE_DIRS, *VOLUME_DIRS):
        try:
            if path == ".cache":
                fd = cache
            elif path == "services/cache/search":
                fd = open_dir("search", stack, search_parent)
            elif path == ".cache/huggingface":
                # Never open a relocatable cache child as root unless the kernel
                # reports a dedicated mount at this exact target.
                if not any(target == "/app/.cache/huggingface" for _, target in mounts.values()):
                    continue
                fd = open_dir("huggingface", stack, cache)
            else:
                fd = open_dir(path, stack, app)

            fd_mount = mount_id(fd)
            source = None
            if fd_mount == app_mount:
                if path == ".cache/huggingface":
                    # The cache is writable after the drop. Never change a
                    # relocatable child of that directory as root.
                    continue
            else:
                # The fixed writable roots may also be operator-provisioned
                # volumes; code and image-owned parents remain protected.
                source, target = mounts.get(fd_mount, (None, None))
                if target != f"/app/{path}" or not source:
                    raise ValueError("expected a dedicated application volume at this mount")

            if path == ".cache/huggingface" and os.fstatvfs(fd).f_flag & os.ST_RDONLY:
                continue
            info = os.fstat(fd)
            if (info.st_uid, info.st_gid) == (uid, gid):
                continue
            # The mount root is relative to its filesystem, so a dedicated disk
            # or dataset reports "/" just like a bind of the host root. Only
            # refuse once a root ownership change would actually be made.
            if source in BROAD_ROOTS:
                raise ValueError("expected a dedicated application volume at this mount")
            if (info.st_uid, info.st_gid) != (0, 0) and info.st_uid != 1000:
                if source is not None:
                    # Do not change another owner's volume. Non-root setup
                    # must prove it can actually use this directory.
                    continue
                raise ValueError(f"requires operator migration from UID/GID {info.st_uid}:{info.st_gid}")
            planned.append((path, fd, info.st_uid, info.st_gid, source is not None))
        except (OSError, ValueError) as error:
            raise ValueError(f"/app/{path}: {error}") from error
    return planned


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", type=int, required=True)
    parser.add_argument("--gid", type=int, required=True)
    args = parser.parse_args()
    if not (1 <= args.uid <= 2147483647 and 1 <= args.gid <= 2147483647):
        parser.error("UID and GID must be in 1..2147483647")

    changed = []
    try:
        with ExitStack() as stack:
            for path, fd, old_uid, old_gid, mounted in plan_repairs(stack, args.uid, args.gid):
                info = os.fstat(fd)
                if (info.st_uid, info.st_gid) != (old_uid, old_gid):
                    raise ValueError(f"/app/{path}: directory ownership changed during initialization")
                try:
                    os.fchown(fd, args.uid, args.gid)
                except OSError as error:
                    if mounted and error.errno in DEFERRED_CHOWN_ERRORS:
                        print(
                            f"/app/{path}: ownership alignment unavailable; "
                            "requiring service-user access check before startup.",
                            file=sys.stderr,
                        )
                        continue
                    raise ValueError(f"/app/{path}: {error}") from error
                changed.append(f"/app/{path} ({old_uid}:{old_gid} to {args.uid}:{args.gid})")
    except (OSError, ValueError) as error:
        print(f"Volume initialization refused: {error}", file=sys.stderr)
        if changed:
            print("Directory roots already changed: " + ", ".join(changed), file=sys.stderr)
        print(
            "Stop other writers and check the mount and numeric ownership. Prepare dedicated "
            "application paths offline, then retry. See docs/container-startup.md.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
