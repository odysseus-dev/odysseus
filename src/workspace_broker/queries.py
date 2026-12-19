"""Broker side of read-only workspace queries (read, list, walk).

The broker owns the authoritative tree; the application sees none of it. This
answers bounded observations under the broker's serialization point: every
component is opened relative to a directory descriptor with ``O_NOFOLLOW``,
symlinks and multiply linked files are reported but never followed or read,
and ``.broker`` at the root is never visible. Policy (sensitive names, display,
regex search) stays in the application; this is mechanism only.
"""
from __future__ import annotations

import json
import os
import stat

from .protocol import (
    QUERY_ENTRY_BUDGET, QueryEntry, WorkspaceQuery, WorkspaceQueryReply, workspace_query_digest,
)

MAX_WALK_ENUMERATION = 100_000
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_HIDDEN_ROOT = ".broker"


class _Limit(Exception):
    pass


def _open_dir(workspace, relative: str) -> int:
    fd = os.open(workspace, _DIR_FLAGS)
    try:
        for part in relative.split("/") if relative else ():
            next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _entries(fd: int, prefix: str, prune: frozenset[str]):
    """Sorted entries of one open directory: (path, kind, size, executable, descend)."""
    rows = []
    with os.scandir(fd) as iterator:
        for entry in iterator:
            if not prefix and entry.name == _HIDDEN_ROOT:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                kind = "dir"
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                kind = "file"
            else:
                kind = "other"
            rows.append((f"{prefix}{entry.name}", kind, info.st_size if kind == "file" else 0,
                         kind == "file" and bool(info.st_mode & stat.S_IXUSR),
                         kind == "dir" and entry.name not in prune))
    rows.sort(key=lambda row: row[0])
    return rows


def _walk(fd: int, prefix: str, prune: frozenset[str], counter: list[int]):
    for path, kind, size, executable, descend in _entries(fd, prefix, prune):
        counter[0] += 1
        if counter[0] > MAX_WALK_ENUMERATION:
            raise _Limit
        yield path, kind, size, executable
        if descend:
            try:
                child = os.open(path.rsplit("/", 1)[-1], _DIR_FLAGS, dir_fd=fd)
            except OSError:
                continue
            try:
                yield from _walk(child, f"{path}/", prune, counter)
            finally:
                os.close(child)


def _page(rows, offset: int, length: int):
    """Entries from ``offset`` within the count and frame budget, and the continuation."""
    taken, budget, index = [], QUERY_ENTRY_BUDGET, 0
    for index, (path, kind, size, executable) in enumerate(rows):
        if index < offset:
            continue
        cost = len(json.dumps([path, kind, size, executable])) + 1
        if len(taken) >= length or cost > budget:
            return tuple(taken), index
        taken.append(QueryEntry(path, kind, size, executable))
        budget -= cost
    return tuple(taken), None


def answer(query: WorkspaceQuery, *, workspace, scope, policy_revision: str,
           blocked: bool) -> WorkspaceQueryReply:
    digest = workspace_query_digest(query)

    def reply(status, **fields):
        return WorkspaceQueryReply(query.query_id, digest, status, **fields)

    if blocked or ((query.owner, query.project, query.workspace, query.policy_revision)
                   != (scope.owner, scope.project, scope.workspace, policy_revision)):
        return reply("refused")
    try:
        if query.op == "read":
            return _read(query, workspace, reply)
        fd = _open_dir(workspace, query.path)
    except FileNotFoundError:
        return reply("not_found")
    except NotADirectoryError:
        return reply("not_directory" if query.op != "read" else "not_found")
    except OSError:
        return reply("refused")
    try:
        prefix = f"{query.path}/" if query.path else ""
        if query.op == "list":
            rows = ((p, k, s, x) for p, k, s, x, _ in _entries(fd, prefix, frozenset()))
        else:
            rows = _walk(fd, prefix, frozenset(query.prune), [0])
        entries, next_offset = _page(rows, query.offset, query.length)
        return reply("ok", entries=entries, next_offset=next_offset)
    except _Limit:
        return reply("limit")
    except OSError:
        return reply("refused")
    finally:
        os.close(fd)


def _read(query: WorkspaceQuery, workspace, reply) -> WorkspaceQueryReply:
    if not query.path:
        return reply("not_file")
    parent, leaf = query.path.rpartition("/")[::2]
    fd = _open_dir(workspace, parent)
    try:
        try:
            handle = os.open(leaf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        except OSError as error:
            if isinstance(error, FileNotFoundError):
                return reply("not_found")
            if isinstance(error, IsADirectoryError):
                return reply("not_file")
            return reply("refused")  # symlink (ELOOP), permission, device
        try:
            info = os.fstat(handle)
            if stat.S_ISDIR(info.st_mode):
                return reply("not_file")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return reply("refused")
            content = os.pread(handle, query.length, query.offset) if query.offset < info.st_size else b""
            return reply("ok", content=content, size=info.st_size,
                         eof=query.offset + len(content) >= info.st_size)
        finally:
            os.close(handle)
    finally:
        os.close(fd)
