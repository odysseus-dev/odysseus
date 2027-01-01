"""Per-turn tool policy composition for agent execution."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Iterable, Mapping, Optional, Set, Tuple


GUIDE_ONLY_DIRECTIVE = (
    "## GUIDE-ONLY MODE - TOOL POLICY\n"
    "The latest user turn explicitly forbids tool use. Do not call tools, do not "
    "run shell commands, and do not inspect local files or the environment. "
    "Respond in normal text by guiding the user or asking them to paste the "
    "output they will produce locally."
)

WEB_TOOL_NAMES = frozenset({"web_search", "web_fetch", "get_weather"})
WEB_ACCESS_TOOL_NAMES = frozenset({
    *WEB_TOOL_NAMES,
    "private_browser",
    "youtube_tool",
})


def tool_toggle_enabled(value: object) -> bool:
    """Return true only for explicit true-like tool toggle values."""

    return str(value).lower() == "true"


def tool_toggle_explicitly_denied(value: object) -> bool:
    """Return true when a caller explicitly supplied a non-true toggle value."""

    return value is not None and not tool_toggle_enabled(value)


def is_web_search_explicitly_denied(allow_web_search: object) -> bool:
    """Whether the web-search agent toggle was explicitly set to false."""

    return tool_toggle_explicitly_denied(allow_web_search)


def web_search_enabled_for_turn(allow_web_search: object, use_web: object = None) -> bool:
    """Return true only when this request explicitly enables web search.

    Agent mode sends ``allow_web_search``; chat-mode pre-search sends
    ``use_web``. If both are present, an explicit ``allow_web_search=false``
    wins so a stale or conflicting intent path cannot re-enable web tools.
    """

    if is_web_search_explicitly_denied(allow_web_search):
        return False
    return tool_toggle_enabled(allow_web_search) or tool_toggle_enabled(use_web)


def web_intent_may_enable_for_turn(
    allow_web_search: object,
    *,
    message_denies_lookup: bool = False,
) -> bool:
    """Whether prompt intent may turn on web tools for this request.

    Prompt classification can supply a missing preference, but it must never
    overwrite an explicit caller denial.  This keeps API, TUI, and WebUI
    permission semantics identical.
    """
    return (
        not is_web_search_explicitly_denied(allow_web_search)
        and not message_denies_lookup
    )


# A negated lookup only forbids the web when it names the web (or a URL) or
# stands alone ("don't search, just answer"). Naming another source narrows the
# lookup instead: "don't search my notes, search the web for ..." and "find the
# news without searching twitter" both still need web_search. Bare "from memory"
# is just as often content ("learning piano from memory") as an instruction.
_LOOKUP_OBJECT = r"(?:\s+(?:for\s+)?(?:it|this|that|them|anything))?"
_NEGATED_LOOKUP = (
    r"\b(?:do\s+not|don['’]?t|never|no\s+need\s+to)\s+"
    r"(?:search|google|browse|look\s+(?:it|this|that|them)\s+up|look\s+up)"
    r"(?:\s+(?:or|and)\s+(?:fetch|open|browse|search|google))?"
    + _LOOKUP_OBJECT
)
_WITHOUT_LOOKUP = (
    r"\bwithout\s+(?:searching|googling|looking\s+(?:it|this|that|them)\s+up)"
    + _LOOKUP_OBJECT
)
_WEB_OR_ALONE = (
    r"(?:\s+(?:on\s+|in\s+)?(?:the\s+)?(?:web|internet|online)\b|\s+https?://"
    r"|(?=\s*(?:[,.;:!?)]|$)|\s+(?:just|only|please|instead)\b))"
)
_NO_WEB_LOOKUP_RE = re.compile(
    rf"(?:{_NEGATED_LOOKUP}|{_WITHOUT_LOOKUP}){_WEB_OR_ALONE}"
    r"|\bno\s+(?:web|internet|online)\s+(?:search(?:es|ing)?|look\s*-?ups?|access|browsing)\b"
    r"|\bno\s+(?:web|internet)(?=\s*(?:[,.;:!?)]|$)|\s+please\b)"
    r"|(?<!not\s)(?<!n't\s)(?<!never\s)\banswer\s+(?:\w+\s+){0,2}from\s+(?:your\s+)?memory\b"
    r"|\b(?:just|only|purely)\s+from\s+(?:your\s+)?memory\b"
    r"|\bfrom\s+(?:your\s+)?memory\s+only\b"
    r"|(?:^|[.!?]\s+)from\s+(?:your\s+)?memory\s*[,:]"
    r"|,\s*from\s+(?:your\s+)?memory\s*[.?!]*\s*$"
)


def explicitly_avoids_web_lookup(text: str) -> bool:
    """Whether the message itself refuses a web lookup for this turn."""

    return bool(_NO_WEB_LOOKUP_RE.search(str(text or "").lower().strip()))


_COMMON_TOOL_NAMES = {
    "api_call",
    "app_api",
    "archive_email",
    "ask_teacher",
    "ask_user",
    "bash",
    "bulk_email",
    "builtin_browser",
    "cancel_download",
    "chat_with_model",
    "create_document",
    "create_session",
    "delete_email",
    "download_model",
    "edit_document",
    "edit_file",
    "edit_image",
    "generate_image",
    "generate_video",
    "glob",
    "grep",
    "host_shell",
    "list_cached_models",
    "list_cookbook_servers",
    "list_downloads",
    "list_emails",
    "list_models",
    "list_serve_presets",
    "list_served_models",
    "list_sessions",
    "ls",
    "manage_calendar",
    "manage_contact",
    "manage_documents",
    "manage_endpoints",
    "manage_mcp",
    "manage_memory",
    "manage_notes",
    "manage_research",
    "manage_session",
    "manage_settings",
    "manage_skills",
    "manage_tasks",
    "manage_tokens",
    "manage_webhooks",
    "mark_email_read",
    "pipeline",
    "private_browser",
    "python",
    "download_attachment",
    "read_email",
    "read_file",
    "reply_to_email",
    "resolve_contact",
    "search_chats",
    "search_hf_models",
    "send_email",
    "send_to_session",
    "serve_model",
    "serve_preset",
    "stop_served_model",
    "suggest_document",
    "trigger_research",
    "ui_control",
    "update_document",
    "update_plan",
    "vault_get",
    "vault_search",
    "vault_unlock",
    "web_fetch",
    "web_search",
    "youtube_tool",
    "write_file",
}


_GUIDE_ONLY_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), reason)
    for pattern, reason in (
        (r"\bguide[-\s]?only mode\b", "guide-only mode requested"),
        (r"\bno[-\s]?tools? mode\b", "no-tools mode requested"),
        (r"\bdo not use (?:any )?tools?\b", "user forbade tool use"),
        (r"\bdon'?t use (?:any )?tools?\b", "user forbade tool use"),
        (r"\bnot allowed to use (?:any )?tools?\b", "user forbade tool use"),
        (r"\bnot allowed to:?.{0,120}\buse (?:any )?tools?\b", "user forbade tool use"),
        (r"\bask (?:me )?(?:for confirmation )?before using tools?\b", "user requested confirmation before tools"),
    )
)


@dataclass(frozen=True)
class ToolPolicy:
    """Effective tool behavior for one agent turn."""

    disabled_tools: frozenset[str] = frozenset()
    hidden_tools: frozenset[str] = frozenset()
    reasons: Mapping[str, str] = field(default_factory=dict)
    mode: str = "normal"
    block_all_tool_calls: bool = False
    disable_mcp: bool = False

    def all_disabled_names(self) -> Set[str]:
        return set(self.disabled_tools) | set(self.hidden_tools)

    def blocks(self, tool_name: Optional[str]) -> bool:
        if not tool_name:
            return False
        return self.block_all_tool_calls or tool_name in self.disabled_tools or tool_name in self.hidden_tools

    def reason_for(self, tool_name: Optional[str]) -> str:
        if tool_name and tool_name in self.reasons:
            return self.reasons[tool_name]
        if self.block_all_tool_calls and self.mode == "guide_only":
            return "Tool use is disabled for this guide-only turn."
        return "Tool use is disabled by the current request policy."


def detect_guide_only_turn(message: object) -> Optional[str]:
    """Return a reason when the latest user turn strongly requests no tools."""

    if not isinstance(message, str) or not message.strip():
        return None
    text = re.sub(r"\s+", " ", message.strip())
    for pattern, reason in _GUIDE_ONLY_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def known_tool_names() -> Set[str]:
    """Best-effort set of native tool names for prompt hiding and denylisting."""

    names = set(_COMMON_TOOL_NAMES)
    try:
        from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

        for schema in FUNCTION_TOOL_SCHEMAS:
            name = (schema.get("function") or {}).get("name") or schema.get("name")
            if name:
                names.add(name)
    except Exception:
        pass
    try:
        from backend.agent.prompt_tools import TOOL_SECTIONS

        names.update(TOOL_SECTIONS.keys())
    except Exception:
        pass
    try:
        from src.tool_security import PLAN_MODE_READONLY_TOOLS, _PLAN_MODE_KNOWN_MUTATORS

        names.update(PLAN_MODE_READONLY_TOOLS)
        names.update(_PLAN_MODE_KNOWN_MUTATORS)
    except Exception:
        pass
    return names


def build_effective_tool_policy(
    *,
    disabled_tools: Optional[Iterable[str]] = None,
    last_user_message: object = "",
) -> ToolPolicy:
    """Compose the effective policy for one agent turn.

    Existing callers still provide the already-composed disabled-tool denylist.
    This function adds higher-level turn policy on top so enforcement is not
    delegated to prompt compliance.
    """

    disabled = {str(t) for t in (disabled_tools or []) if t}
    hidden: Set[str] = set()
    reasons = {tool: "Tool is disabled for this request." for tool in disabled}

    guide_reason = detect_guide_only_turn(last_user_message)
    if guide_reason:
        all_tools = known_tool_names()
        disabled.update(all_tools)
        hidden.update(all_tools)
        reasons.update({tool: f"{guide_reason}." for tool in all_tools})
        return ToolPolicy(
            disabled_tools=frozenset(disabled),
            hidden_tools=frozenset(hidden),
            reasons=MappingProxyType(dict(reasons)),
            mode="guide_only",
            block_all_tool_calls=True,
            disable_mcp=True,
        )

    from src.tool_security import PLAN_MODE_UNQUALIFIED_DENY

    return ToolPolicy(
        disabled_tools=frozenset(disabled),
        hidden_tools=frozenset(hidden),
        reasons=MappingProxyType(dict(reasons)),
        disable_mcp=PLAN_MODE_UNQUALIFIED_DENY in disabled,
    )
