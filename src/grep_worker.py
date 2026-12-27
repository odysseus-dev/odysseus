"""Spawn-safe, standard-library-only grep fallback implementation."""

import os
import re
import stat

MAX_MATCH_LINE = 400


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a forward-slash glob, where ``**/`` spans directories."""
    i, n, out = 0, len(pattern), []
    while i < n:
        if pattern[i:i + 3] == "**/":
            out.append("(?:[^/]+/)*")
            i += 3
        elif pattern[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def validate_descriptor(descriptor):
    """Revalidate an inert parent snapshot without inherited ContextVars."""
    path, identity, ancestors = descriptor
    if os.path.islink(path) or os.path.realpath(path) != path:
        raise ValueError("grep: resource path changed")
    for parent, observed in ancestors:
        info = os.stat(parent, follow_symlinks=False)
        if not os.path.isdir(parent) or (info.st_dev, info.st_ino) != tuple(observed):
            raise ValueError("grep: resource ancestor changed")
    info = os.stat(path, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
            or (info.st_dev, info.st_ino) != tuple(identity)):
        raise ValueError("grep: resource identity changed")


def python_grep_worker(payload: dict, output_queue) -> None:
    """Top-level spawn target, including for frozen Windows executables."""
    try:
        flags = re.IGNORECASE if payload["ignore_case"] else 0
        try:
            regex = re.compile(payload["pattern"], flags)
            glob_regex = (glob_to_regex(payload["glob"].replace("\\", "/"))
                          if payload["glob"] else None)
        except re.error as exc:
            output_queue.put(("error", f"grep: bad pattern: {exc}"))
            return

        max_hits = payload["max_hits"]
        hits = 0
        for descriptor in payload["files"]:
            if hits >= max_hits:
                break
            path, identity, ancestors = descriptor
            validate_descriptor(descriptor)
            relative = os.path.relpath(path, payload["base"]).replace(os.sep, "/")
            if glob_regex and not (glob_regex.fullmatch(relative)
                                   or glob_regex.fullmatch(os.path.basename(path))):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="strict") as handle:
                    info = os.fstat(handle.fileno())
                    if (info.st_dev, info.st_ino) != tuple(identity) or info.st_nlink > 1:
                        raise ValueError("grep: resource identity changed before read")
                    for number, line in enumerate(handle, 1):
                        if regex.search(line):
                            output_queue.put(("match", path, number, line.rstrip()[:MAX_MATCH_LINE]))
                            hits += 1
                            if hits >= max_hits:
                                break
            except UnicodeDecodeError:
                continue
            except OSError as error:
                output_queue.put(("error", f"grep: {error}"))
                return
        output_queue.put(("done",))
    except BaseException as exc:
        try:
            output_queue.put(("error", f"grep: fallback worker failed: {exc}"))
        except BaseException:
            pass
