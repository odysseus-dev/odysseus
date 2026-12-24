"""A login shell that is not POSIX, standing in for fish.

    python login_shell.py COMMAND_LINE

It runs one simple command. As in fish, ``NAME=value``, ``if`` and the like are
errors, and a backslash inside single quotes hides the next quote or backslash.
"""
import os
import re
import sys

_WORD = re.compile(r"""(?:[^\s'"\\;&|$()=]|\\.|'(?:[^'\\]|\\.)*'|"[^"$`\\]*")+""", re.DOTALL)
_PART = re.compile(r"""\\(.)|'((?:[^'\\]|\\.)*)'|"([^"]*)"|([^\\'"]+)""", re.DOTALL)


def split(line: str) -> list[str]:
    words, at = [], 0
    while at < len(line):
        if line[at].isspace():
            at += 1
            continue
        word = _WORD.match(line, at)
        if not word:
            raise SystemExit(f"login shell: unsupported use of {line[at:at + 12]!r}")
        words.append("".join(
            escaped or re.sub(r"\\(['\\])", r"\1", single) or double or plain
            for escaped, single, double, plain in _PART.findall(word.group())))
        at = word.end()
    return words


if __name__ == "__main__":
    command = split(sys.argv[1])
    if command[0] in {"if", "for", "while", "export", "."}:
        raise SystemExit(f"login shell: {command[0]} is not supported")
    os.execvp(command[0], command)
