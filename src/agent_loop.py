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


_GOOGLE_MAPS_MENTION_RE = re.compile(
    r"\b(?:google\s+maps?|apple\s+maps?|maps\.google\.[a-z.]+|"
    r"google\.[a-z.]+/maps\b|maps\.app\.goo\.gl|goo\.gl/maps)\b",
    re.IGNORECASE,
)
_BROWSER_VERIFICATION_RE = re.compile(
    r"\b(?:use|using|with|via|through|open)\s+(?:the\s+|your\s+)?"
    r"(?:private\s+)?browser\b|"
    r"\bbrowser\s+to\s+(?:verify|check|open|look|find|search|compare|confirm|browse)\b|"
    r"\b(?:verify|check|confirm)\b[^?\n.]{0,80}\b(?:in|with|using)\s+"
    r"(?:the\s+)?browser\b",
    re.IGNORECASE,
)
_EXPLICIT_BROWSER_REFUSAL_RE = re.compile(
    r"\b(?:do\s+not|don'?t|dont|without|no)\s+(?:use|using|open|opening|call|calling)?\s*"
    r"(?:the\s+)?(?:private\s+)?browser\b",
    re.IGNORECASE,
)


def _mentions_google_maps(text: str) -> bool:
    """Recognize map/place lookups even when no navigation verb is present."""
    return bool(_GOOGLE_MAPS_MENTION_RE.search(str(text or "")))


def _is_browser_verification_request(text: str) -> bool:
    """Recognize the explicit ``Use Browser`` follow-up chip wording."""
    return bool(_BROWSER_VERIFICATION_RE.search(str(text or "")))


def _first_http_url(text: str) -> str:
    match = re.search(r"https?://[^\s<>'\x22)]+", str(text or ""), re.IGNORECASE)
    return match.group(0).rstrip(".,;)\"'") if match else ""


def _recent_browser_context_target(
    messages: Sequence[Mapping[str, Any]], current_text: str
) -> str:
    """Find the URL or topic a bare browser-verification follow-up refers to."""
    current = str(current_text or "").strip()
    for message in reversed(messages or []):
        if not isinstance(message, Mapping):
            continue
        content = _message_content_text(dict(message)).strip()
        if not content or content == current:
            continue
        url = _first_http_url(content)
        if url:
            return url
        if message.get("role") == "user":
            topic = re.sub(r"\s+", " ", content).strip(" \t\r\n.,!?;:")
            if (
                topic
                and len(topic.split()) >= 2
                and not _is_browser_verification_request(topic)
            ):
                return topic[:240]
    return ""


def _maps_query_from_text(text: str) -> str:
    """Reduce a natural-language map request to a Maps search query."""
    value = re.sub(r"https?://\S+", " ", str(text or ""))
    value = re.sub(r"\b(?:google|apple)\s+maps?\b", " ", value, flags=re.IGNORECASE)
    value = re.sub(
        r"\b(?:please\s+)?(?:can\s+you\s+)?(?:use|open|browse|check|show|"
        r"find|look\s+up|search|navigate\s+to|go\s+to|verify)\b",
        " ",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(r"\b(?:and|then)\b", " ", value, flags=re.IGNORECASE)
    value = re.sub(r"\b(?:for|near|around|to|from)\b", " ", value, flags=re.IGNORECASE)
    value = re.sub(r"\s+", " ", value).strip(" \t\r\n.,!?;:")
    return value[:240]


def _forced_private_browser_block(
    user_text: str,
    messages: Sequence[Mapping[str, Any]],
) -> Optional[ToolBlock]:
    """Deterministically seed the browser for explicit chip/Maps requests.

    Small models can answer these requests with prose or a web_search fallback
    even when private_browser is offered. The harness owns the first browser
    action so an explicit request is never silently downgraded.
    """
    text = str(user_text or "").strip()
    if not text or _EXPLICIT_BROWSER_REFUSAL_RE.search(text):
        return None
    parsed = _parse_explicit_private_browser_inspection(text)
    if parsed:
        return ToolBlock(*parsed)

    recent_target = _recent_browser_context_target(messages, text)
    combined = f"{recent_target} {text}".strip()
    maps_request = _mentions_google_maps(text) or _mentions_google_maps(recent_target)
    if not maps_request and _looks_like_map_browser_request(combined):
        # Do not treat source-code "routes" or "maps" as map lookups.
        maps_request = not re.search(
            r"\b(?:code|function|method|handler|file|repo|repository|"
            r"workspace|router|endpoint|database|schema)\b",
            combined,
            re.IGNORECASE,
        )
    verify_request = _is_browser_verification_request(text)
    if not (maps_request or verify_request):
        return None

    url = _first_http_url(text) or _first_http_url(recent_target)
    if maps_request:
        if url and re.search(r"maps", url, re.IGNORECASE):
            return ToolBlock(
                "private_browser",
                json.dumps({"action": "open", "url": url}),
            )
        query = _maps_query_from_text(combined)
        if not query:
            return None
        maps_url = (
            "https://www.google.com/maps/search/?api=1&query="
            + quote(query, safe="")
        )
        return ToolBlock(
            "private_browser",
            json.dumps({"action": "open", "url": maps_url}),
        )
    if url:
        return ToolBlock(
            "private_browser",
            json.dumps({"action": "open", "url": url}),
        )
    topic = recent_target or text
    if _is_browser_verification_request(topic):
        topic = ""
    topic = re.sub(r"\s+", " ", topic).strip(" \t\r\n.,!?;:")
    if not topic:
        return None
    return ToolBlock(
        "private_browser",
        json.dumps({
            "action": "open",
            "url": "https://www.google.com/search?q=" + quote(topic[:240], safe=""),
        }),
    )


def _looks_like_explicit_browser_interaction(text: str) -> bool:
    value = str(text or "")
    if _is_browser_verification_request(value) or _mentions_google_maps(value):
        return True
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


def _small_context_trim_clamp_applies(candidate_context: int) -> bool:
    """Apply small-local-model headroom only when the window is known and small.

    ``budget_context_for_model`` reports an unknown window as 0. Treating 0 as
    a small 8K model forced every newly added API model down to a 1200-token
    request budget, silently dropping the conversation history after a model
    switch. Unknown windows should use the conservative configured budget.
    """
    try:
        context = int(candidate_context or 0)
    except (TypeError, ValueError):
        return False
    return 0 < context <= 8192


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
    # Names of the text that this taint comes from. Empty counts as outside text.
    inherited_sources: tuple[str, ...] = (),
    own_data_read: bool = False,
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
