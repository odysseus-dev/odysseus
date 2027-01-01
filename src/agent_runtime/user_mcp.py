"""The tools of MCP servers that the user added.

The server decides what such a tool does, so a request never grants one. The
model can propose a call, and each one waits for the user's exact approval.
The exception is a server that an administrator trusts in Settings: its
reading tools run without asking.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable, Mapping

logger = logging.getLogger(__name__)

# Schemas are part of every request. A large catalogue is reduced to the tools
# that fit the conversation best.
MAX_TOOLS = 30
MAX_SCHEMA_CHARS = 40_000

# What providers accept as a function name. One bad name fails the whole request.
_FUNCTION_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_WORD = re.compile(r"[^\W_]{3,}")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _words(text: Any) -> set[str]:
    return {word.casefold().rstrip("s") for word in _WORD.findall(_CAMEL.sub(" ", str(text or "")))}


def _recent_requests(request_text: str, history: Iterable[Any]) -> str:
    texts = []
    for message in history or ():
        role, content = ((message.get("role"), message.get("content")) if isinstance(message, Mapping)
                         else (getattr(message, "role", None), getattr(message, "content", None)))
        if role == "user" and isinstance(content, str):
            texts.append(content)
    return "\n".join([*texts[-3:], request_text])


def describe(tool_name: Any) -> dict[str, str] | None:
    """The tool and its server as the user knows them, or None for any other tool."""
    from src.mcp_manager import McpManager
    from src.tool_utils import get_mcp_manager

    parts = str(tool_name or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp" or McpManager.is_builtin(parts[1]):
        return None
    manager = get_mcp_manager()
    status = manager.get_server_status(parts[1]) if manager is not None else {}
    return {"tool": parts[2], "server": str(status.get("name") or parts[1])}


def only_looks_up(tool_name: Any) -> bool:
    """Whether a call to the user's tool has no change to report. Decides wording only, never permission."""
    from src.mcp_manager import mcp_tool_declares_reading, mcp_tool_is_readonly
    from src.tool_utils import get_mcp_manager

    if describe(tool_name) is None:
        return False
    _, server, name = str(tool_name).split("__", 2)
    rows = getattr(get_mcp_manager(), "_tools", None)
    row = next((row for row in (rows.get(server) or () if isinstance(rows, dict) else ()) if row.get("name") == name), None)
    if row is None:
        return False
    changes = {"and", "or", "add", "create", "delete", "edit", "insert", "mark", "move", "remove", "replace", "run",
               "send", "set", "update", "write"}
    words = set(re.findall(r"[a-z]+", _CAMEL.sub(" ", name).casefold()))
    return mcp_tool_declares_reading(row) or mcp_tool_is_readonly(row) and not words & changes


def trusted_reads(names: Iterable[str]) -> frozenset[str]:
    """Those of *names* that read from a server that the administrator trusts."""
    from src.tool_capabilities import _is_trusted_mcp_read_tool

    return frozenset(name for name in names if _is_trusted_mcp_read_tool(name))


def named_servers(request_text: str, history: Iterable[Any] = ()) -> frozenset[str]:
    """Connected user servers whose names appear in this request or a recent one."""
    from src.tool_utils import get_mcp_manager

    manager = get_mcp_manager()
    connections = getattr(manager, "_connections", None)
    if not isinstance(connections, dict):
        return frozenset()
    text = _recent_requests(request_text, history).casefold()
    named = set()
    for server, connection in connections.items():
        if manager.is_builtin(server):
            continue
        name = str((connection or {}).get("name") or "").strip()
        if name and re.search(r"(?<!\w)" + re.escape(name.casefold()) + r"(?!\w)", text):
            named.add(server)
    return frozenset(named)


def proposable_tools(request_text: str, history: Iterable[Any] = (), *, read_only: bool = False) -> frozenset[str]:
    """Names of the user's MCP tools that this turn may propose.

    *read_only* keeps the tools that their server declares as reading, for a
    request that asks for no changes.
    """
    from src.mcp_manager import mcp_tool_is_readonly
    from src.tool_utils import get_mcp_manager, load_mcp_disabled_map

    manager = get_mcp_manager()
    discovered = getattr(manager, "_tools", None)
    if not isinstance(discovered, dict):
        return frozenset()
    rows = {f"mcp__{server}__{row.get('name')}": row for server, tools in discovered.items()
            if not manager.is_builtin(server) for row in tools}
    if not rows:
        return frozenset()

    found = {}
    for schema in manager.get_all_openai_schemas(load_mcp_disabled_map()):
        function = schema["function"]
        name = function["name"]
        if name not in rows or read_only and not mcp_tool_is_readonly(rows[name]):
            continue
        if not _FUNCTION_NAME.fullmatch(name):
            logger.warning("MCP tool %s is not offered: providers do not accept its name", name)
            continue
        found[name] = function
    sizes = {name: len(json.dumps(function, ensure_ascii=False)) for name, function in found.items()}
    if len(found) <= MAX_TOOLS and sum(sizes.values()) <= MAX_SCHEMA_CHARS:
        return frozenset(found)

    asked = _words(_recent_requests(request_text, history))

    def fit(name: str) -> int:
        server = (manager.get_server_status(name.split("__", 2)[1]) or {}).get("name")
        return (3 * len(asked & _words(server)) + 2 * len(asked & _words(rows[name].get("name")))
                + len(asked & _words(rows[name].get("description"))))

    chosen, used = [], 0
    for name in sorted(found, key=lambda name: (-fit(name), name)):
        if len(chosen) == MAX_TOOLS:
            break
        if used + sizes[name] <= MAX_SCHEMA_CHARS:
            chosen.append(name)
            used += sizes[name]
    return frozenset(chosen)
