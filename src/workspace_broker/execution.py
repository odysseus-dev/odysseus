"""Contained execution in a protected workspace (SEC-01), over a disposable view.

The authoritative tree belongs to the broker and the application never gets a
writable bind of it. ``bash`` and ``python`` instead run, inside the normal
bubblewrap boundary, over a private copy exported through bounded broker
queries while the mount's channel is held, so the copy is one consistent
snapshot. The command sees the logical workspace path; only the mount table
maps it to the copy (``containment.workspace_view``).

Nothing the command does reaches the workspace. When it exits, the copy is
compared with the snapshot and every representable change is returned as one
exact ``apply_patch`` proposal. Keeping the changes is then an ordinary
``apply_patch`` call: Gate08, request authority or the exact card or the
chat's execution policy, the durable reservation and broker admission with
preimage checks all apply, exactly as for a patch the model wrote itself.
The copy is deleted in every case.

Not representable as a patch, and so reported and discarded: binary or
non-UTF-8 content, carriage returns, links and special files, mode-only
changes, sensitive names, and anything under cache, dependency and VCS
directories (``.git`` included: git reads work, git writes are not kept).
"""
from __future__ import annotations

import difflib
import hashlib
import os
import shutil
import stat
import tempfile

from .reads import ReadRefused, _sensitive, _skip_dirs, query_locked
from .protocol import MAX_QUERY_ENTRIES, MAX_TARGET_READ_BYTES

PROTECTED_EXEC_TOOLS = frozenset({"bash", "python"})
MAX_VIEW_FILES = 20_000
MAX_VIEW_BYTES = 128 * 1024 * 1024
MAX_PROPOSAL_CHARS = 5_000
MAX_DIFF_BYTES = 128 * 1024
CONTEXT_LINES = 2


class ViewUnavailable(RuntimeError):
    pass


def _write(root: str, relative: str, data: bytes, executable: bool) -> None:
    target = os.path.join(root, relative)
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o700 if executable else 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


async def export_view(mount, authority, root: str) -> dict[str, tuple[str, bool]]:
    """Copy one consistent snapshot into ``root/view`` and ``root/base``.

    Returns ``{relative path: (sha256, executable)}`` for every exported file.
    """
    manifest: dict[str, tuple[str, bool]] = {}
    total = 0
    view, base = os.path.join(root, "view"), os.path.join(root, "base")
    os.mkdir(view, 0o700)
    os.mkdir(base, 0o700)
    async with mount.lock:
        offset, entries = 0, []
        while True:
            reply = await query_locked(mount, authority, "walk", "", offset=offset,
                                       length=MAX_QUERY_ENTRIES, prune=())
            if reply.status != "ok":
                raise ViewUnavailable("the workspace could not be enumerated"
                                      + (" (too large)" if reply.status == "limit" else ""))
            entries.extend(reply.entries)
            if len(entries) > MAX_VIEW_FILES:
                raise ViewUnavailable(f"the workspace has more than {MAX_VIEW_FILES} entries")
            if reply.next_offset is None:
                break
            offset = reply.next_offset
        for entry in entries:
            if _sensitive(entry.path):
                continue
            if entry.kind == "dir":
                os.makedirs(os.path.join(view, entry.path), mode=0o700, exist_ok=True)
                os.makedirs(os.path.join(base, entry.path), mode=0o700, exist_ok=True)
                continue
            if entry.kind != "file":
                continue
            total += entry.size
            if total > MAX_VIEW_BYTES:
                raise ViewUnavailable("the workspace is larger than the execution view limit")
            data = bytearray()
            while True:
                reply = await query_locked(mount, authority, "read", entry.path, offset=len(data),
                                           length=MAX_TARGET_READ_BYTES)
                if reply.status != "ok":
                    raise ViewUnavailable(f"{entry.path} changed while the view was exported")
                data += reply.content or b""
                if reply.eof:
                    break
                if len(data) > entry.size or len(data) > MAX_VIEW_BYTES:
                    raise ViewUnavailable(f"{entry.path} changed while the view was exported")
            if len(data) != entry.size:
                raise ViewUnavailable(f"{entry.path} changed while the view was exported")
            _write(view, entry.path, bytes(data), entry.executable)
            _write(base, entry.path, bytes(data), entry.executable)
            manifest[entry.path] = (hashlib.sha256(data).hexdigest(), entry.executable)
    return manifest


def _ignored(relative: str) -> bool:
    from src.constants import AGENT_ISOLATED_TMP_DIRNAME

    skip = {*_skip_dirs(), AGENT_ISOLATED_TMP_DIRNAME}
    return any(part in skip for part in relative.split("/")) or _sensitive(relative)


def _scan(view: str):
    """Regular files and everything else in the view, never following links."""
    files, other, directories = {}, set(), set()
    for directory, dirs, names in os.walk(view, followlinks=False):
        for name in [*names, *dirs]:
            full = os.path.join(directory, name)
            relative = os.path.relpath(full, view).replace(os.sep, "/")
            info = os.lstat(full)
            if stat.S_ISDIR(info.st_mode):
                directories.add(relative)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                files[relative] = full
            else:
                other.add(relative)
    return files, other, directories


def _sha(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text(data: bytes) -> str | None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if "\r" in text or "\x00" in text else text


def _hunks(old: str, new: str) -> list[list[str]]:
    a, b = old.split("\n"), new.split("\n")
    hunks = []
    for group in difflib.SequenceMatcher(None, a, b).get_grouped_opcodes(CONTEXT_LINES):
        lines = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines += [" " + line for line in a[i1:i2]]
                continue
            lines += ["-" + line for line in a[i1:i2]]
            lines += ["+" + line for line in b[j1:j2]]
        hunks.append(lines)
    return hunks


def _update(path: str, old: str, new: str) -> list[str] | None:
    """Patch lines for one update that provably reproduce ``new`` exactly."""
    from .authority import _apply_hunks

    whole = [["-" + line for line in old.split("\n")] + ["+" + line for line in new.split("\n")]]
    for hunks in (_hunks(old, new), whole):
        try:
            if _apply_hunks(old, hunks, path) != new:
                continue
        except ValueError:
            continue
        lines = [f"*** Update File: {path}"]
        for hunk in hunks:
            lines += ["@@", *hunk]
        return lines
    return None


def propose_changes(root: str, manifest: dict[str, tuple[str, bool]]) -> dict:
    """The exact ``apply_patch`` proposal for what the command changed."""
    from .authority import parse_patch, protected_patch_path

    view, base = os.path.join(root, "view"), os.path.join(root, "base")
    files, other, directories = _scan(view)
    _, _, initial_directories = _scan(base)
    body, changed, skipped, discarded = [], [], [], 0
    for relative in sorted(set(files) | set(manifest)):
        if _ignored(relative):
            if (relative not in manifest or relative not in files
                    or os.stat(files[relative]).st_size > MAX_VIEW_BYTES
                    or _sha(files[relative]) != manifest[relative][0]):
                if ".git" in relative.split("/") or _sensitive(relative):
                    skipped.append((relative, "sensitive or Git metadata change"))
                else:
                    discarded += 1
            continue
        try:
            if relative != relative.strip():
                raise ValueError("leading or trailing whitespace")
            protected_patch_path(relative)
        except ValueError:
            skipped.append((relative, "path cannot be represented in a protected patch"))
            continue
        if relative not in files:
            if relative in other or relative in directories:
                skipped.append((relative, "file replaced by a link, special file or directory"))
                continue
            old = os.path.join(base, relative)
            with open(old, "rb") as stream:
                before = stream.read(MAX_DIFF_BYTES + 1)
            if len(before) > MAX_DIFF_BYTES or _text(before) is None:
                skipped.append((relative, "binary, CRLF or oversized file deletion"))
                continue
            body += [f"*** Delete File: {relative}", f"*** Expected SHA256: {manifest[relative][0]}"]
            changed.append(("delete", relative))
            continue
        info = os.lstat(files[relative])
        mode = stat.S_IMODE(info.st_mode)
        digest, was_executable = manifest.get(relative, (None, False))
        if ((digest is not None and mode != (0o700 if was_executable else 0o600))
                or (digest is None and mode & 0o111)):
            skipped.append((relative, "mode change or new executable file"))
            continue
        if info.st_size > MAX_DIFF_BYTES:
            if (digest is None or info.st_size != os.stat(os.path.join(base, relative)).st_size
                    or _sha(files[relative]) != digest):
                skipped.append((relative, "file exceeds the patch comparison limit"))
            continue
        with open(files[relative], "rb") as stream:
            data = stream.read()
        if digest is not None:
            if hashlib.sha256(data).hexdigest() == digest:
                continue
            old = os.path.join(base, relative)
            with open(old, "rb") as stream:
                old_text = _text(stream.read(MAX_DIFF_BYTES + 1)) if os.stat(old).st_size <= MAX_DIFF_BYTES else None
            new_text = _text(data)
            lines = _update(relative, old_text, new_text) if old_text is not None and new_text is not None else None
            if lines is None:
                skipped.append((relative, "binary, non-UTF-8 or not expressible as a patch"))
                continue
            body += [lines[0], f"*** Expected SHA256: {digest}", *lines[1:]]
            changed.append(("update", relative))
        else:
            text = _text(data)
            if text is None or (text and not text.endswith("\n")):
                skipped.append((relative, "binary, non-UTF-8 or no final newline"))
                continue
            body += [f"*** Add File: {relative}", *("+" + line for line in text.split("\n")[:-1])]
            changed.append(("add", relative))
    for relative in sorted(other - manifest.keys()):
        if _ignored(relative):
            discarded += 1
        else:
            skipped.append((relative, "link or special file"))
    added_parents = {os.path.dirname(path) for kind, path in changed if kind == "add"}
    for relative in sorted(initial_directories ^ directories):
        if not _ignored(relative) and not any(path == relative or path.startswith(relative + "/") for path in added_parents):
            skipped.append((relative, "directory change"))
    patch = "\n".join(["*** Begin Patch", *body, "*** End Patch"]) if body else ""
    if patch:
        parse_patch(patch)  # the proposal must be exactly what apply_patch accepts
    return {"patch": patch, "changed": changed, "skipped": skipped, "discarded": discarded}


def _summary(proposal: dict) -> str:
    lines = ["[protected workspace] This command ran on a disposable copy of the workspace. "
                 "Nothing was written to the workspace."]
    if proposal["skipped"]:
        lines.append("Not kept: " + "; ".join(f"{path} ({why})" for path, why in proposal["skipped"][:20]))
    if proposal["discarded"]:
        lines.append(f"Discarded {proposal['discarded']} cache or dependency change(s).")
    if proposal["changed"]:
        lines.append("Changed files: " + ", ".join(f"{kind} {path}" for kind, path in proposal["changed"][:20]))
        if len(proposal["patch"]) <= MAX_PROPOSAL_CHARS:
            lines += ["To keep these changes, call apply_patch with exactly this patch_text:", proposal["patch"]]
        else:
            lines.append("The changes are too large to propose as one patch; apply them with smaller "
                         "apply_patch calls.")
    else:
        lines.append("The command made no changes that can be kept.")
    return "\n".join(lines)


async def run_in_view(mount, authority, execute):
    """Run ``execute()`` over a private copy of the protected workspace."""
    from src import containment

    root = tempfile.mkdtemp(prefix="odysseus-view-")
    try:
        try:
            manifest = await export_view(mount, authority, root)
        except (ReadRefused, ViewUnavailable, OSError) as error:
            return None, {"error": f"The protected workspace view is unavailable: {error}", "exit_code": 1,
                          "failure_kind": "protected_view_unavailable",
                          "operation_settlement": "refused_before_entry"}
        with containment.workspace_view(mount.scope.app_path, os.path.join(root, "view")):
            header, result = await execute()
        if not isinstance(result, dict):
            return header, result
        boundary = result.get("containment")
        if isinstance(boundary, dict) and boundary.get("executed") is False:
            return header, result
        try:
            proposal = propose_changes(root, manifest)
        except (OSError, ValueError) as error:
            proposal = {"patch": "", "changed": [], "skipped": [("*", f"view comparison failed: {error}")],
                        "discarded": 0}
        result = dict(result)
        result["workspace_view"] = {
            "applied": False, "changed": [list(item) for item in proposal["changed"]],
            "skipped": [list(item) for item in proposal["skipped"]], "discarded": proposal["discarded"],
            **({"proposed_patch": proposal["patch"]} if proposal["patch"] else {}),
        }
        if proposal["skipped"] or len(proposal["patch"]) > MAX_PROPOSAL_CHARS:
            result.update(backend_reported_exit_code=result.get("exit_code"), exit_code=1,
                          success=False, failure_kind="protected_changes_not_representable")
        key = "output" if "output" in result or "error" not in result else "error"
        result[key] = f"{_summary(proposal)}\n\n{result.get(key) or result.get('stdout') or ''}"
        return header, result
    finally:
        shutil.rmtree(root, ignore_errors=True)
