"""
This module intentionally imports NOTHING from the project (except
src.constants which imports nothing from src). Adding a project import here
will reintroduce the circular dependency that this module exists to break.
"""

import json
import re

from src.constants import MAX_OUTPUT_CHARS

_mcp_manager = None
_upload_handler = None

# ---------------------------------------------------------------------------
# MCP Manager singleton
# ---------------------------------------------------------------------------

def set_mcp_manager(manager):
    """Set the global MCP manager instance."""
    global _mcp_manager
    _mcp_manager = manager

def load_mcp_disabled_map() -> dict[str, set]:
    """Load per-server disabled tool sets from the database."""
    from core.database import McpServer, SessionLocal
    disabled_map: dict[str, set] = {}
    db = SessionLocal()
    try:
        for srv in db.query(McpServer).all():
            if srv.disabled_tools:
                try:
                    names = json.loads(srv.disabled_tools)
                    if names:
                        disabled_map[srv.id] = set(names)
                except (json.JSONDecodeError, TypeError):
                    pass
    finally:
        db.close()
    return disabled_map


def get_mcp_manager():
    """Get the global MCP manager instance."""
    return _mcp_manager


# ---------------------------------------------------------------------------
# Shared upload lifecycle handler
# ---------------------------------------------------------------------------

def set_upload_handler(handler):
    """Register the process's UploadHandler without importing app modules."""
    global _upload_handler
    _upload_handler = handler


def get_upload_handler():
    """Return the shared UploadHandler used by route and agent writers."""
    return _upload_handler

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """
    Truncate text to *limit* characters with a suffix note.

    Callers treat the result as text, so always return a string: coerce a
    non-string (None -> "", otherwise str(...)) instead of returning it raw,
    which would just move the crash downstream.
    """
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if len(text) > limit:
        return text[:limit] + f"\n... (truncated, {len(text)} chars total)"
    return text


_LEFT_OUT = re.compile(r"\n\.\.\. \[truncated: (\d{1,18}) characters left out here\] \.\.\.\n")


def left_out_note(count: int) -> str:
    """The line that stands in for text missing from the middle of an output."""
    return f"\n... [truncated: {count} characters left out here] ...\n"


def clip_middle(text, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Fit command output in *limit* characters, keeping its start and its end.

    A log says what ran at the top and why it failed at the bottom, so the
    middle goes. The end gets the larger share. Text that was already clipped
    keeps one note with the full count.
    """
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    room = limit - len(left_out_note(10 ** 18))
    if room <= 0:
        return text[:max(limit, 0)]
    start = room * 2 // 5
    end = len(text) - (room - start)
    for note in _LEFT_OUT.finditer(text):
        if note.start() < end and note.end() > start:
            start, end = min(start, note.start()), max(end, note.end())
    gone = text[start:end]
    count = len(_LEFT_OUT.sub("", gone)) + sum(int(n) for n in _LEFT_OUT.findall(gone))
    return text[:start] + left_out_note(count) + text[end:]


def _parse_tool_args(content):
    """Parse a tool-call argument blob.

    Accepts either a JSON string or an already-decoded dict. Unwraps the
    common `{"body": {...}}` envelope that smaller models emit when they
    read tool descriptions like "Body is JSON: {...}" literally and
    pass `body` as a field name rather than treating it as a noun.

    Returns a dict on success, raises ValueError on bad JSON.
    """
    if isinstance(content, str):
        try:
            args = json.loads(content) if content.strip() else {}
            if not isinstance(args, dict):
                args = {}
        except (json.JSONDecodeError, TypeError) as e:
            raise ValueError(str(e))
    elif isinstance(content, dict):
        args = content
    else:
        args = {}
    # Unwrap {"body": {...}} envelope, but only if `body` is the sole key
    # and points at a dict. We don't want to clobber a legitimate `body`
    # field on tools where it's a real arg (e.g. send_email body text).
    if (
        isinstance(args, dict)
        and len(args) == 1
        and "body" in args
        and isinstance(args["body"], dict)
        and "action" in args["body"]  # extra safety: only unwrap if the inner dict looks like a tool call
    ):
        args = args["body"]
    return args
