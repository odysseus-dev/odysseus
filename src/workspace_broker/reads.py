"""Workspace reads in a protected workspace, mediated by the broker (SEC-01).

``read_file``, ``ls``, ``glob``, ``grep`` and ``get_workspace`` keep working
when the authoritative tree is broker-owned and invisible to this process.
Each observation is a bounded ``WorkspaceQuery`` on the mount's serialized
channel; the broker never follows a symlink or reads a linked file. Policy is
applied here, as for the ordinary tools: sensitive names are hidden and
refused, binary artifacts are refused, and output is bounded. Regular
expressions run in a killable child process so a pathological pattern cannot
stall the application.

Results are workspace observations: untrusted data that arms the external
context gate exactly like the ordinary read tools.
"""
from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import posixpath
import re
from uuid import uuid4

from .client import BrokerOutcomeUnknown, BrokerUnavailable
from .protocol import MAX_QUERY_ENTRIES, MAX_TARGET_READ_BYTES, ProtocolError, WorkspaceQuery

PROTECTED_READ_TOOLS = frozenset({"read_file", "ls", "glob", "grep", "get_workspace"})
DISPLAY_ROOT = "/workspace"
MAX_FILE_BYTES = 1024 * 1024
MAX_GREP_BYTES = 16 * 1024 * 1024
MAX_HITS = 200
GREP_TIMEOUT_S = 20.0


class ReadRefused(Exception):
    pass


def _skip_dirs() -> tuple[str, ...]:
    from src.agent_runtime.path_policy import CODENAV_SKIP_DIRS
    return tuple(sorted(CODENAV_SKIP_DIRS))


def _sensitive(relative: str) -> bool:
    from src.agent_runtime.path_policy import _is_sensitive_path
    return bool(relative) and _is_sensitive_path(relative.replace("/", os.sep))


def _display(relative: str) -> str:
    return f"{DISPLAY_ROOT}/{relative}" if relative else DISPLAY_ROOT


def relative_path(mount, raw) -> str:
    """The workspace-relative form of a model path, or ReadRefused."""
    value = str(raw or "").strip()
    if any(c in value for c in "\r\n\x00\\"):
        raise ReadRefused("path must be a single-line POSIX path")
    for root in (mount.scope.app_path, DISPLAY_ROOT):
        if value == root:
            return ""
        if value.startswith(root.rstrip("/") + "/"):
            value = value[len(root.rstrip("/")) + 1:]
            break
    else:
        if value.startswith("/"):
            raise ReadRefused(f"path '{value}' is outside the protected workspace")
    normalized = posixpath.normpath(value) if value else ""
    if normalized in (".", ""):
        return ""
    if normalized.startswith("../") or normalized == ".." or normalized.split("/")[0] == ".broker":
        raise ReadRefused(f"path '{value}' escaped the workspace")
    return normalized


async def _query(mount, authority, op: str, path: str, *, offset: int = 0, length: int,
                 prune: tuple[str, ...] = ()):
    async with mount.lock:
        return await query_locked(mount, authority, op, path, offset=offset, length=length, prune=prune)


def require_workspace_scope(mount, authority) -> None:
    from src.agent_runtime.resources import FilesystemScope

    scope = mount.scope
    if (authority is None or not authority.bound_to(owner=scope.owner, session_id=authority.session_id,
            workspace=scope.app_path) or not authority.project_scope_known or authority.project_id != scope.project_id):
        raise ReadRefused("the protected workspace belongs to another owner, workspace or project")
    for root in authority.resource_roots:
        if (root.scope is FilesystemScope.WORKSPACE
                and os.path.commonpath((scope.app_path, root.path)) == root.path):
            try:
                root.validate()
            except (OSError, ValueError):
                continue
            return
    raise ReadRefused("the protected workspace requires a current root covering the full workspace")


async def query_locked(mount, authority, op: str, path: str, *, offset: int = 0, length: int,
                       prune: tuple[str, ...] = ()):
    """One query while the caller holds ``mount.lock``."""
    require_workspace_scope(mount, authority)
    scope = mount.scope
    query = WorkspaceQuery(uuid4().hex, scope.owner, scope.project_id, scope.workspace_id,
                           mount.policy_revision, op, path, offset, length, prune)
    if not mount.available:
        raise ReadRefused("the protected workspace broker channel is unavailable")
    try:
        return await mount.client.query_workspace(query)
    except (BrokerUnavailable, BrokerOutcomeUnknown, ProtocolError) as error:
        # A read carries no effect, but the channel is closed: fail closed.
        mount.poisoned = True
        raise ReadRefused("the protected workspace broker could not answer") from error


async def _read_bytes(mount, authority, path: str, cap: int) -> tuple[bytes, int]:
    data, offset = bytearray(), 0
    while True:
        reply = await _query(mount, authority, "read", path, offset=offset,
                             length=min(MAX_TARGET_READ_BYTES, max(1, cap + 1 - offset)))
        if reply.status != "ok":
            raise ReadRefused({"not_found": "not found", "not_file": "is a directory (use ls)"}.get(
                reply.status, "cannot be read (link, special file or refused)"))
        data += reply.content or b""
        offset += len(reply.content or b"")
        if reply.eof or offset > cap:
            return bytes(data), reply.size


async def _walk(mount, authority, path: str):
    offset = 0
    while True:
        reply = await _query(mount, authority, "walk", path, offset=offset, length=MAX_QUERY_ENTRIES,
                             prune=_skip_dirs())
        if reply.status == "not_found":
            raise ReadRefused("not found")
        if reply.status == "not_directory":
            raise ReadRefused("not a directory")
        if reply.status != "ok":
            raise ReadRefused("the workspace is too large to enumerate" if reply.status == "limit"
                              else "the broker refused the enumeration")
        for entry in reply.entries:
            yield entry
        if reply.next_offset is None:
            return
        offset = reply.next_offset


def _args(content: str) -> dict:
    text = (content or "").strip()
    if text.startswith("{"):
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            raise ReadRefused("expected valid JSON arguments")
        if not isinstance(value, dict):
            raise ReadRefused("expected a JSON object")
        return value
    return {"_raw": text.split("\n", 1)[0].strip()}


async def _read_file(mount, authority, args) -> dict:
    from src.agent_tools.filesystem_tools import _BINARY_ARTIFACT_SUFFIXES
    from src.constants import MAX_READ_CHARS

    path = relative_path(mount, args.get("path", args.get("_raw")))
    offset, limit = args.get("offset") or 0, args.get("limit") or 0
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (offset, limit)):
        raise ReadRefused("offset and limit must be non-negative integers")
    if not path:
        raise ReadRefused("path required")
    if _sensitive(path):
        raise ReadRefused(f"{_display(path)}: access to sensitive files is denied")
    if posixpath.splitext(path)[1].casefold() in _BINARY_ARTIFACT_SUFFIXES:
        raise ReadRefused(f"cannot read binary artifact path {_display(path)} as text")
    try:
        raw, _ = await _read_bytes(mount, authority, path, MAX_FILE_BYTES)
    except ReadRefused as error:
        raise ReadRefused(f"{_display(path)}: {error}")
    if b"\x00" in raw[:8192]:
        raise ReadRefused(f"cannot read binary file {_display(path)} as text")
    text = raw[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    if offset > 0 or limit > 0:
        lines = text.splitlines(keepends=True)
        start = max(offset, 1) - 1
        text = "".join(lines[start:start + limit if limit > 0 else None])
    if len(text) > MAX_READ_CHARS:
        text = text[:MAX_READ_CHARS] + f"\n... [truncated at {MAX_READ_CHARS} chars]"
    return {"output": text, "exit_code": 0}


async def _ls(mount, authority, args) -> dict:
    path = relative_path(mount, args.get("path", args.get("_raw")))
    if _sensitive(path):
        raise ReadRefused(f"{_display(path)}: access to sensitive files is denied")
    reply = await _query(mount, authority, "list", path, length=MAX_QUERY_ENTRIES)
    if reply.status != "ok":
        raise ReadRefused(f"{_display(path)}: not a directory")
    rows = [e for e in reply.entries if not posixpath.basename(e.path).startswith(".") and not _sensitive(e.path)]
    rows.sort(key=lambda e: (e.kind != "dir", posixpath.basename(e.path).lower()))
    lines = [f"{_display(path)}:"]
    for entry in rows[:MAX_HITS]:
        name = posixpath.basename(entry.path)
        if entry.kind == "dir":
            lines.append(f"  {name}/")
        elif entry.kind == "file":
            lines.append(f"  {name}  ({entry.size} B)")
        else:
            lines.append(f"  {name}  (link or special file)")
    if len(rows) > MAX_HITS or reply.next_offset is not None:
        lines.append("  ... [more entries]")
    if not rows:
        lines.append("  (empty)")
    return {"output": "\n".join(lines), "exit_code": 0}


async def _glob(mount, authority, args) -> dict:
    from src.grep_worker import glob_to_regex

    pattern = str(args.get("pattern", args.get("_raw")) or "").strip().replace("\\", "/")
    if not pattern:
        raise ReadRefused("pattern is required")
    base = relative_path(mount, args.get("path", ""))
    regex = glob_to_regex(pattern)
    prefix = f"{base}/" if base else ""
    found = []
    async for entry in _walk(mount, authority, base):
        if _sensitive(entry.path):
            continue
        rel = entry.path[len(prefix):]
        if regex.fullmatch(rel) or regex.fullmatch(posixpath.basename(rel)):
            found.append(entry.path)
            if len(found) >= MAX_HITS:
                break
    if not found:
        return {"output": f"No files matching {pattern!r} under {_display(base)}", "exit_code": 0}
    out = "\n".join(_display(p) for p in found)
    if len(found) >= MAX_HITS:
        out += f"\n... [capped at {MAX_HITS} files]"
    return {"output": out, "exit_code": 0}


def _match_worker(pattern: str, flags: int, items, max_hits: int, connection) -> None:
    from src.grep_worker import MAX_MATCH_LINE

    try:
        regex = re.compile(pattern, flags)
    except re.error as error:
        connection.send(("error", f"invalid regular expression: {error}"))
        return
    hits = []
    for path, text in items:
        for number, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                hits.append((path, number, line[:MAX_MATCH_LINE]))
                if len(hits) >= max_hits:
                    connection.send(("ok", hits))
                    return
    connection.send(("ok", hits))


async def _match(pattern: str, flags: int, items, max_hits: int):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_match_worker, args=(pattern, flags, items, max_hits, sender), daemon=True)
    process.start()
    sender.close()
    try:
        ready = await asyncio.to_thread(receiver.poll, GREP_TIMEOUT_S)
        if not ready:
            raise ReadRefused("grep: timed out")
        status, value = receiver.recv()
    except EOFError:
        raise ReadRefused("grep: the search worker failed")
    finally:
        if process.is_alive():
            process.kill()
        await asyncio.to_thread(process.join, 5)
        receiver.close()
    if status != "ok":
        raise ReadRefused(f"grep: {value}")
    return value


async def _grep(mount, authority, args) -> dict:
    from src.grep_worker import glob_to_regex

    pattern = str(args.get("pattern", args.get("_raw")) or "").strip()
    if not pattern:
        raise ReadRefused("pattern is required")
    try:
        max_hits = max(1, min(int(args.get("max_results") or MAX_HITS), MAX_HITS))
    except (TypeError, ValueError):
        max_hits = MAX_HITS
    file_filter = glob_to_regex(str(args.get("glob") or "").strip()) if args.get("glob") else None
    base = relative_path(mount, args.get("path", ""))
    if _sensitive(base):
        raise ReadRefused(f"{_display(base)}: access to sensitive files is denied")
    root = await _query(mount, authority, "read", base, length=1) if base else None
    candidates = [base] if root is not None and root.status == "ok" else None
    if candidates is None:
        candidates = [e.path async for e in _walk(mount, authority, base)
                      if e.kind == "file" and not _sensitive(e.path)
                      and (file_filter is None or file_filter.fullmatch(posixpath.basename(e.path)))]
    items, total = [], 0
    for path in candidates:
        try:
            raw, size = await _read_bytes(mount, authority, path, MAX_FILE_BYTES)
        except ReadRefused:
            continue
        if size > MAX_FILE_BYTES or b"\x00" in raw[:8192]:
            continue
        total += len(raw)
        if total > MAX_GREP_BYTES:
            break
        items.append((path, raw.decode("utf-8", errors="replace")))
    hits = await _match(pattern, re.IGNORECASE if args.get("ignore_case") else 0, items, max_hits)
    if not hits:
        return {"output": f"No matches for {pattern!r} under {_display(base)}", "exit_code": 0}
    out = "\n".join(f"{_display(path)}:{number}: {line}" for path, number, line in hits)
    if len(hits) >= max_hits:
        out += f"\n... [capped at {max_hits} matches]"
    if total > MAX_GREP_BYTES:
        out += "\n... [search stopped at the size limit; results are incomplete]"
    return {"output": out, "exit_code": 0}


async def run_protected_read(mount, tool: str, content: str, *, authority) -> dict:
    """Execute one read tool against the broker-owned workspace."""
    try:
        if tool == "get_workspace":
            require_workspace_scope(mount, authority)
            return {"output": f"{DISPLAY_ROOT}\n(Protected workspace: files are read through the "
                              "workspace broker and changed only with apply_patch.)", "exit_code": 0}
        handler = {"read_file": _read_file, "ls": _ls, "glob": _glob, "grep": _grep}[tool]
        return await handler(mount, authority, _args(content))
    except ReadRefused as error:
        return {"error": f"{tool}: {error}", "exit_code": 1}
