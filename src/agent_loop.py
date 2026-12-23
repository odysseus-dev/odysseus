"""Compatibility entrypoint and request helpers for the canonical Harness."""

import json
import os
import re
from typing import Any, AsyncGenerator, Dict, List, Optional, Set
from src.tool_policy import WEB_TOOL_NAMES, ToolPolicy
from backend.agent.prompt_tools import TOOL_SECTIONS, _DOMAIN_TOOL_MAP
from src.tool_approvals import ExactToolApproval
from contextlib import aclosing
from src.agent_tools import MAX_AGENT_ROUNDS
from src.tool_utils import load_mcp_disabled_map as _load_mcp_disabled_map


_BARE_WEB_DOMAIN_RE = (
    r"(?<![@\w./-])\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\."
    r"(?:com|org|net|edu|gov|mil|int|io|ai|app|dev|co|uk|de|fr|jp|se|ch|"
    r"nl|be|ca|us|au|nz|in|me|tv|info|biz|tech|cloud|online|site|shop|store)\b"
)


def _looks_like_explicit_browser_interaction(text: str) -> bool:
    value = str(text or "")
    if re.search(
        rf"https?://|www\.|{_BARE_WEB_DOMAIN_RE}",
        value,
        re.IGNORECASE,
    ):
        return True
    if re.search(r"\b(?:go\s+to|visit|browse|navigate\s+to)\b", value, re.IGNORECASE):
        return True
    if re.search(
        r"\bopen\b[^?\n.]{0,100}\b(?:web\s+player|web\s+app|website|web\s*site|web\s*page|site|page)\b",
        value,
        re.IGNORECASE,
    ):
        return True
    if re.search(
        r"\bopen\b[^?\n.]{1,100}\b(?:and|then)\b[^?\n.]{0,80}\b(?:search|find|look\s+for|compare|check)\b",
        value,
        re.IGNORECASE,
    ):
        return True
    return bool(
        re.search(
            r"\b(?:open|click|interact\s+with|fill|submit|screenshot|snapshot|evaluate|find\s+(?:the\s+)?visible\s+text)\b"
            r"[^?\n.]{0,100}\b(?:url|link|site|website|web\s*page|page|form|button)\b",
            value,
            re.IGNORECASE,
        )
    )


_WORKSPACE_AGENT_TOOLS = (
    _DOMAIN_TOOL_MAP["files"]
    | {"manage_skills", "ask_teacher", "web_search", "web_fetch", "ask_user", "update_plan"}
)


_BACKEND_LOCAL_COMPUTER_TOOLS = {
    "bash",
    "python",
    "read_file",
    "write_file",
    "edit_file",
    "apply_patch",
    "grep",
    "glob",
    "ls",
    "get_workspace",
    "manage_bg_jobs",
}


_SFT_WORKSPACE_DISABLED_ENV = "ODYSSEUS_SFT_DISABLE_WORKSPACE_TOOLS"


_SFT_DISABLED_WORKSPACE_TOOLS = (
    (set(_WORKSPACE_AGENT_TOOLS) | set(_BACKEND_LOCAL_COMPUTER_TOOLS))
    - set(WEB_TOOL_NAMES)
    # Skills are a private backend registry, not a filesystem/workspace tool.
    # Keep it available in synthetic SFT sessions so a retrieval miss cannot
    # turn an explicit skill request into a context-only answer.
    - {"ask_user", "update_plan", "manage_skills", "ask_teacher", "bash"}
)


def _workspace_tools_disabled_for_owner(owner: Optional[str]) -> bool:
    """Keep synthetic personal-assistant fixtures out of TUI workspace mode."""
    flag = os.getenv(_SFT_WORKSPACE_DISABLED_ENV, "1").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    return str(owner or "").strip().startswith("sft_")


def _extract_last_user_message(messages: List[Dict]) -> str:
    """Return the most recent real user message as plain text."""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            metadata = msg.get("metadata")
            if isinstance(metadata, dict) and metadata.get("trusted") is False:
                continue
            content = msg.get("content", "")
            if isinstance(content, list):
                content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
            return content
    return ""


def _completion_verifier_request(
    original_user_request: str,
    routed_messages: List[Dict],
) -> str:
    """Keep verifier scope anchored to the request that entered the turn.

    Routing may append synthetic user-role context (for example the current
    date/time) for model compatibility. Re-extracting the last user message
    after routing can therefore replace the actual task with that context and
    make the completion verifier reject valid work. Only fall back to routed
    messages when no original request was captured.
    """
    original = str(original_user_request or "").strip()
    if original:
        return original
    return _extract_last_user_message(routed_messages)


_WORKSPACE_CODE_ACTION_RE = re.compile(
    r"\b(?:fix|debug|implement|add|remove|change|update|refactor|write|create|edit|code|program|wire|hook|"
    r"test|verify|run|build|lint|compile|commit|branch|merge|review|"
    r"download|save|rename|move|copy|extract|convert|open|inspect|read)\b",
    re.IGNORECASE,
)


_WORKSPACE_CODE_TARGET_RE = re.compile(
    r"\b(?:repo|project|codebase|app|frontend|backend|ui|css|js|javascript|"
    r"typescript|python|route|api|component|module|function|class|file|tests?|"
    r"parser|parsing|bug|error|traceback|regression|failing|failure|branch|commit|folder|"
    r"directory|path|movie|video|subtitle|subtitles|srt|vtt|ass|ffmpeg)\b"
    r"|(?:~?/[^\"'\s`<>]+)",
    re.IGNORECASE,
)


_WORKSPACE_FILE_TARGET_RE = re.compile(
    r"\b[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.[A-Za-z0-9]{1,12}\b",
    re.IGNORECASE,
)


_EXPLICIT_WORKSPACE_REFERENCE_RE = re.compile(
    r"\b(?:in|inside|within|from|this|current|active)\s+(?:the\s+)?workspace\b"
    r"|\b(?:this|current|active)\s+(?:workspace|repo|project)\b",
    re.IGNORECASE,
)


def _looks_like_workspace_coding_request(text: str) -> bool:
    """Best-effort signal for when an active workspace should become code mode.

    Tool retrieval is intentionally selective, but a bound workspace is a strong
    signal that requests like "fix the failing test" or "wire this button" mean
    "work in this repo". This guard only runs when a workspace is active.
    """
    text = str(text or "")
    if not text.strip():
        return False
    if re.match(
        r"^\s*(?:how\s+(?:do|can)\s+i|can\s+you\s+explain|what\s+is|"
        r"why\s+(?:does|is|are))\b",
        text,
        re.IGNORECASE,
    ):
        return False
    if _looks_like_explicit_browser_interaction(text):
        return False
    if re.search(r"\b(?:pull request|pr|diff|patch)\b", text, re.IGNORECASE):
        return True
    action = _WORKSPACE_CODE_ACTION_RE.search(text)
    if not action:
        return False
    if _EXPLICIT_WORKSPACE_REFERENCE_RE.search(text):
        return True
    target_matches = list(_WORKSPACE_CODE_TARGET_RE.finditer(text))
    target_matches.extend(_WORKSPACE_FILE_TARGET_RE.finditer(text))
    # Do not let a word serve as both the action and its own target: this keeps
    # fragments such as "test now" out of the workspace agent path.
    return any(
        match.end() <= action.start() or match.start() >= action.end()
        for match in target_matches
    )


def _local_media_needs_browser_render(text: str) -> bool:
    """Keep the native browser for local HTML-to-image deliverables.

    A local reference image can coexist with a requested HTML screenshot. In
    that case the image inspector is needed for the input, but browser
    automation is needed for the output. This is deliberately narrower than
    general browser intent so ordinary local image/video analysis continues to
    avoid an unnecessary web-tool surface.
    """
    value = str(text or "")
    render_terms = r"(?:render|screenshot|screen\s*shot|capture|rasteri[sz]e|take\s+(?:a\s+)?(?:screen\s*shot|snapshot))"
    page_terms = r"(?:html|web\s*page|webpage|browser\s+page|local\s+page)"
    image_terms = r"(?:image|png|jpe?g|webp|output\s*\.\s*(?:png|jpe?g|webp))"
    return bool(
        re.search(
            rf"{render_terms}[\s\S]{{0,180}}(?:{page_terms}|{image_terms})|"
            rf"(?:{page_terms})[\s\S]{{0,180}}{render_terms}[\s\S]{{0,120}}(?:{image_terms})",
            value,
            re.IGNORECASE,
        )
    )
from src.agent_runtime.authority import MISSING_AUTHORITY, with_request_authority


@with_request_authority
async def stream_agent_loop(
    endpoint_url: str,
    model: str,
    messages: List[Dict],
    headers: Optional[Dict] = None,
    temperature: float = 0.3,
    max_tokens: int = 4096,
    prompt_type: Optional[str] = None,
    max_rounds: Optional[int] = MAX_AGENT_ROUNDS,
    max_tool_calls: int = 0,
    context_length: int = 0,
    active_document=None,
    active_email: Optional[Dict[str, str]] = None,
    session_id: Optional[str] = None,
    disabled_tools: Optional[Set[str]] = None,
    owner: Optional[str] = None,
    relevant_tools: Optional[Set[str]] = None,
    fallbacks: Optional[List[tuple]] = None,
    route_descriptors: Optional[List[dict]] = None,
    fallback_statuses: Optional[Set[int]] = None,
    fallback_on_empty: bool = True,
    plan_mode: bool = False,
    approved_plan: Optional[str] = None,
    tool_policy: Optional[ToolPolicy] = None,
    workspace: Optional[str] = None,
    cwd: Optional[str] = None,
    forced_tools: Optional[Set[str]] = None,
    turn_contract=None,
    uploaded_files: Optional[List[Dict]] = None,
    workload: str = "foreground",
    external_untrusted_context_seen: bool = False,
    # Whether that taint came from outside the bound workspace; None treats
    # any taint passed here as external.
    external_origin_seen: Optional[bool] = None,
    delegated_credential: bool = False,
    exact_approval: Optional[ExactToolApproval] = None,
    client_runtime_context: Optional[Dict[str, Any]] = None,
    _is_teacher_run: bool = False,
    history_session=None,
    # True when messages were already built from history_session.
    messages_hold_history: bool = False,
    defer_context_shaping: bool = False,
    external_tool_schemas: Optional[List[Dict[str, Any]]] = None,
    force_textual_tool_transport: bool = False,
    thinking_mode: Optional[str] = None,
    suppress_skills: bool = False,
    reasoning_effort: Optional[str] = None,
    _parent_run_id: Optional[str] = None,
    request_authority=MISSING_AUTHORITY,
    context_resolution=None,
) -> AsyncGenerator[str, None]:
    """Forward the supported Python streaming signature to the canonical engine."""
    options = dict(locals())
    from src.agent_runtime.canonical_adapter import stream_application_turn

    async with aclosing(stream_application_turn(**options)) as stream:
        async for chunk in stream:
            yield chunk
