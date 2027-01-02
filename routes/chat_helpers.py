"""Shared helpers for chat routes — context building, post-response tasks, auth resolution."""

import asyncio
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Optional

from core.models import ChatMessage
from core.database import SessionLocal
from core.database import Session as DBSession, ModelEndpoint
from src.llm_core import normalize_model_id
from src.endpoint_resolver import normalize_base
from src.context_compactor import maybe_compact, start_with_user_message, trim_for_context
from src.owner_identity import is_local_operator
from src.model_context import estimate_tokens, get_context_length
from src.auth_helpers import effective_user
from src.prompt_layout import retrieved_context_beside_latest_turn, with_time_context
from src.prompt_security import untrusted_context_message
from src.stopped_answers import with_resumed_draft
from src.tool_history import project_tool_history, replay_enabled
from src.attachment_refs import attachment_ref
from routes.prefs_routes import _load_for_user as load_prefs_for_user

from fastapi import HTTPException

logger = logging.getLogger(__name__)

_INVISIBLE_RESPONSE_CHARS = "\u2063\u200b\u200c\u200d\ufeff"


def youtube_prefetch_sources(message: str, transcripts: list) -> list[dict[str, str]]:
    """Expose successful automatic YouTube acquisition as answer provenance."""
    evidence = "\n".join(str(item or "") for item in transcripts)
    has_transcript = "[YOUTUBE VIDEO TRANSCRIPT]" in evidence
    has_comments = "[YOUTUBE VIDEO COMMENTS" in evidence
    if not (has_transcript or has_comments):
        return []
    title_match = re.search(r"(?m)^Title:\s*(.+?)\s*$", evidence)
    sources = []
    for raw in re.findall(r"https?://[^\s<>\"']+", str(message or ""), re.I):
        url = raw.rstrip(".,;:!?)]}")
        if not re.match(r"https?://(?:www\.)?(?:youtube\.com|youtu\.be)(?:/|$)", url, re.I):
            continue
        if any(source["url"] == url for source in sources):
            continue
        sources.append({
            "url": url,
            "title": title_match.group(1).strip() if title_match else "YouTube video",
            "acquisition": "automatic_youtube_context",
            "evidence": "transcript+comments" if has_transcript and has_comments
                        else "transcript" if has_transcript else "comments",
        })
    return sources


def _skill_run_is_complex(agent_rounds: int, agent_tool_calls: int) -> bool:
    """Keep one-off TUI edit loops out of automatic skill extraction."""
    return agent_tool_calls >= 4 or (agent_rounds >= 5 and agent_tool_calls >= 3)


def clean_repeated_assistant_content(text: object) -> str:
    """Collapse repeated terminal assistant prose before history/SFT storage."""
    value = str(text or "")
    for char in _INVISIBLE_RESPONSE_CHARS:
        value = value.replace(char, "")
    value = value.strip()
    if not value:
        return ""

    # Stream rejoin/finalization races can concatenate the same complete
    # answer without separators. Collapse only exact 2-4x repetitions.
    for copies in range(4, 1, -1):
        if len(value) % copies == 0:
            width = len(value) // copies
            unit = value[:width]
            if unit and unit * copies == value:
                value = unit.strip()
                break

    # Interrupted/rejoined streams can leave a short suffix before a closing
    # think tag at the edge of visible prose, e.g. "ls.\n</think>\n\nHere's...".
    edge_close_re = re.compile(r"(?is)^(?!<\s*think\b)[^<\r\n]{0,120}(?:\r?\n[ \t]*)*</\s*think\s*>")
    while True:
        cleaned = edge_close_re.sub("", value, count=1).strip()
        if cleaned == value:
            break
        value = cleaned

    first_line = next((line.strip() for line in value.splitlines() if line.strip()), "")
    if 8 <= len(first_line) <= 180:
        matches = list(re.finditer(r"(?m)^" + re.escape(first_line) + r"\s*$", value))
        if len(matches) >= 2:
            value = value[matches[0].start():matches[1].start()].strip()

    value = re.sub(
        r"(?is)(?<=[.!?])(?:[a-z]{1,12}\.)\s*</\s*think\s*>\s*$",
        "",
        value,
    ).strip()
    # No leading `\s*`: .strip() removes that whitespace anyway, and scanning
    # it from every offset of a long whitespace run was quadratic (ReDoS).
    value = re.sub(r"(?is)</\s*think\s*>\s*$", "", value).strip()
    return value

_CASUAL_OPENING_RE = re.compile(
    r"^\s*(?:h+i+|hey+|hello+|yo+|sup+|what'?s up|wass?up|hiya|howdy|"
    r"lol|lmao|haha+|hehe+|thanks?|thank you|ty|idk|dunno|meh|bruh|bro)\b(?P<tail>.*)$",
    re.IGNORECASE,
)
_CASUAL_BLOCKLIST_RE = re.compile(
    r"\b(?:cookbook|serve|serving|launch|start|vllm|sglang|llama\.?cpp|ollama|"
    r"download|model|email|document|doc|note|calendar|task|search|web|research|"
    r"file|folder|repo|git|settings?|endpoint|api|token|mcp)\b",
    re.IGNORECASE,
)
_PERSONAL_TOOL_CONTEXT_RE = re.compile(
    r"\b(?:"
    r"email|emails|mail|inbox|gmail|"
    r"calendar|events?|meetings?|appointments?|schedule|"
    r"notes?|todo|checklist|reminders?|tasks?"
    r")\b",
    re.IGNORECASE,
)


def _is_casual_low_signal(text: str) -> bool:
    """Short greetings/slang should not pull memory, skills, RAG, or docs."""
    s = str(text or "").strip()
    m = _CASUAL_OPENING_RE.match(s)
    if not m:
        return False
    tail = m.group("tail") or ""
    if _CASUAL_BLOCKLIST_RE.search(tail):
        return False
    tail_words = re.findall(r"[A-Za-z0-9_'-]+", tail)
    return len(tail_words) <= 2


def _truthy_request_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


# Strong references to in-flight fire-and-forget tasks scheduled from this
# module. asyncio only keeps weak references to tasks created via
# create_task, so without this the GC can collect a task mid-execution and
# the background work (extraction, auto-naming) silently never runs.
# Mirrors WebhookManager._spawn_tracked from src/webhook_manager.py.
_BG_TASKS: set[asyncio.Task] = set()
_INCOGNITO_CONTEXTS: dict[str, dict[str, Any]] = {}
_INCOGNITO_CONTEXT_TTL_SECONDS = 6 * 60 * 60
_INCOGNITO_CONTEXT_MAX_MESSAGES = 80
_SFT_TRACE_CAPTURE_ENV = "ODYSSEUS_SFT_TRACE_CAPTURE"
_SFT_TRACE_DIR_ENV = "ODYSSEUS_SFT_TRACE_DIR"
_RUNTIME_REVISION_ENV = "ODYSSEUS_RUNTIME_REVISION"


def _sft_trace_capture_enabled(owner: str | None) -> bool:
    flag = os.getenv(_SFT_TRACE_CAPTURE_ENV, "1").strip().lower()
    return flag not in {"0", "false", "no", "off"} and str(owner or "").startswith("sft_")


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        return str(value)


def _last_user_message_for_trace(sess) -> str:
    for msg in reversed(getattr(sess, "history", []) or []):
        if getattr(msg, "role", None) == "user":
            return str(getattr(msg, "content", "") or "").strip()
    return ""


def _append_sft_trace_record(
    *,
    owner: str | None,
    session_id: str,
    sess,
    assistant_content: str,
    metadata: dict,
    message_id: Any = None,
) -> None:
    """Append one training-ready trace record for synthetic SFT users."""
    if not _sft_trace_capture_enabled(owner):
        return
    try:
        from src.constants import DATA_DIR

        trace_dir = os.getenv(_SFT_TRACE_DIR_ENV) or os.path.join(DATA_DIR, "sft_traces")
        os.makedirs(trace_dir, exist_ok=True)
        path = os.path.join(trace_dir, f"{owner}.jsonl")
        runtime_revision = os.getenv(_RUNTIME_REVISION_ENV, "").strip()
        record = {
            "format": "odysseus_sft_trace_turn_v1",
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "owner": owner,
            "session_id": session_id,
            "session_name": getattr(sess, "name", "") or "",
            "message_id": message_id,
            "user": _last_user_message_for_trace(sess),
            "assistant": str(assistant_content or "").strip(),
            "thinking": str((metadata or {}).get("thinking") or "").strip(),
            "tool_events": _json_safe((metadata or {}).get("tool_events") or []),
            "round_texts": _json_safe((metadata or {}).get("round_texts") or []),
            "runtime_revision": runtime_revision,
            "metadata": {
                "model": (metadata or {}).get("model"),
                "requested_model": (metadata or {}).get("requested_model"),
                "endpoint_label": (metadata or {}).get("endpoint_label"),
                "endpoint_id": (metadata or {}).get("endpoint_id"),
                "response_time": (metadata or {}).get("response_time"),
                "input_tokens": (metadata or {}).get("input_tokens"),
                "output_tokens": (metadata or {}).get("output_tokens"),
                "usage_buckets": _json_safe((metadata or {}).get("usage_buckets") or []),
                "runtime_revision": runtime_revision,
            },
        }
        _prune_sft_retry_rows_before_append(path, record)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.warning("Failed to append SFT trace record for %s/%s: %s", owner, session_id, exc)


def remove_session_sft_trace_rows(owner: str | None, session_id: str) -> int:
    """Remove every captured training row for a deleted synthetic session."""
    if not _sft_trace_capture_enabled(owner) or not str(session_id or "").strip():
        return 0
    try:
        from src.constants import DATA_DIR

        trace_dir = os.getenv(_SFT_TRACE_DIR_ENV) or os.path.join(DATA_DIR, "sft_traces")
        path = os.path.join(trace_dir, f"{owner}.jsonl")
        if not os.path.exists(path):
            return 0
        kept: list[str] = []
        removed: list[str] = []
        with open(path, "r", encoding="utf-8") as source:
            for line in source:
                raw = line.rstrip("\n")
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    kept.append(raw)
                    continue
                if str(row.get("session_id") or "") != session_id:
                    kept.append(raw)
                    continue
                row["deleted_from_training"] = True
                removed.append(json.dumps(row, ensure_ascii=False))
        if not removed:
            return 0
        tmp_path = f"{path}.{os.getpid()}.{time.time_ns()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as target:
            for raw in kept:
                target.write(raw + "\n")
        os.replace(tmp_path, path)
        with open(path + ".trash", "a", encoding="utf-8") as trash:
            for raw in removed:
                trash.write(raw + "\n")
        logger.info("Removed %d SFT trace row(s) for deleted session %s", len(removed), session_id)
        return len(removed)
    except Exception as exc:
        logger.warning("Failed to remove SFT trace rows for session %s: %s", session_id, exc)
        return 0


def _prune_sft_retry_rows_before_append(path: str, record: dict[str, Any]) -> None:
    """For SFT traces, keep only the latest retry for a repeated user send.

    The browser resend flow can append a second identical user turn without
    first calling the delete endpoint. Training wants the final attempt, not
    both sends, so remove prior trailing rows in the same session with the same
    user prompt before appending the replacement.
    """
    current_session = str(record.get("session_id") or "")
    current_user = str(record.get("user") or "").strip()
    if not current_session or not current_user or not os.path.exists(path):
        return
    kept: list[str] = []
    parsed: list[tuple[str, dict | None]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                raw = line.rstrip("\n")
                if not raw.strip():
                    continue
                try:
                    parsed.append((raw, json.loads(raw)))
                except json.JSONDecodeError:
                    parsed.append((raw, None))

        last_different_same_session = -1
        for idx, (_raw, row) in enumerate(parsed):
            if not isinstance(row, dict) or row.get("session_id") != current_session:
                continue
            if str(row.get("user") or "").strip() != current_user:
                last_different_same_session = idx

        removed: list[str] = []
        for idx, (raw, row) in enumerate(parsed):
            should_remove = (
                idx > last_different_same_session
                and isinstance(row, dict)
                and row.get("session_id") == current_session
                and str(row.get("user") or "").strip() == current_user
            )
            if should_remove:
                tombstone = dict(row)
                tombstone["deleted_from_training"] = True
                tombstone["delete_reason"] = "sft_retry_replaced"
                removed.append(json.dumps(tombstone, ensure_ascii=False))
            else:
                kept.append(raw)

        if not removed:
            return
        with open(path, "w", encoding="utf-8") as f:
            for raw in kept:
                f.write(raw + "\n")
        with open(path + ".trash", "a", encoding="utf-8") as f:
            for raw in removed:
                f.write(raw + "\n")
        logger.info(
            "Removed %d prior SFT retry row(s) before appending replacement for session %s",
            len(removed),
            current_session,
        )
    except Exception as exc:
        logger.warning("Failed to prune prior SFT retry rows for %s: %s", current_session, exc)


_LOCAL_CONTEXT_OPEN = re.compile(r"<local_context\b", re.IGNORECASE)
_LOCAL_CONTEXT_CLOSE = re.compile(r"</local_context>", re.IGNORECASE)


def strip_tui_local_context(content: Any) -> Any:
    """Remove client-only workspace metadata before persistence/display."""
    if not isinstance(content, str):
        return content
    # Scan forward once. Trim the visible spans, not every possible prefix
    # of whitespace, and leave an incomplete final block in the message.
    visible = []
    start = 0
    while opening := _LOCAL_CONTEXT_OPEN.search(content, start):
        tag_end = content.find(">", opening.end())
        if tag_end < 0:
            break
        closing = _LOCAL_CONTEXT_CLOSE.search(content, tag_end + 1)
        if closing is None:
            break
        visible.append(content[start:opening.start()].strip())
        start = closing.end()
    visible.append(content[start:].strip())
    return "".join(visible)


def _spawn_bg(coro, *, name):
    """Own optional post-turn tasks until they settle or shutdown joins them."""
    from src.shutdown import is_shutting_down

    if is_shutting_down():
        coro.close()
        return
    task = asyncio.create_task(coro, name=name)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


def chat_tasks_for_shutdown():
    return tuple(_BG_TASKS)


def _prune_incognito_contexts(now: float | None = None):
    now = now or time.time()
    stale = [
        sid for sid, bundle in _INCOGNITO_CONTEXTS.items()
        if now - float(bundle.get("updated_at") or 0) > _INCOGNITO_CONTEXT_TTL_SECONDS
    ]
    for sid in stale:
        _INCOGNITO_CONTEXTS.pop(sid, None)


def _incognito_messages(session_id: str) -> list[dict[str, Any]]:
    _prune_incognito_contexts()
    bundle = _INCOGNITO_CONTEXTS.get(str(session_id or ""))
    if not bundle:
        return []
    return [dict(m) for m in bundle.get("messages", []) if isinstance(m, dict)]


def _append_incognito_message(session_id: str, role: str, content: Any, metadata: dict | None = None):
    sid = str(session_id or "").strip()
    if not sid:
        return
    _prune_incognito_contexts()
    bundle = _INCOGNITO_CONTEXTS.setdefault(sid, {"messages": [], "updated_at": time.time()})
    msg: dict[str, Any] = {"role": role, "content": content}
    if metadata:
        msg["metadata"] = dict(metadata)
    messages = bundle.setdefault("messages", [])
    messages.append(msg)
    if len(messages) > _INCOGNITO_CONTEXT_MAX_MESSAGES:
        del messages[:-_INCOGNITO_CONTEXT_MAX_MESSAGES]
    bundle["updated_at"] = time.time()


# ── Data containers ────────────────────────────────────────────────────── #

@dataclass
class PresetInfo:
    """Extracted preset parameters."""
    temperature: Optional[float]
    max_tokens: Optional[int]
    system_prompt: Optional[str]
    character_name: Optional[str]
    persona_memory: Optional[str] = None
    persona_memory_schema: str = "general"


@dataclass
class PreprocessedMessage:
    """Result of chat_handler.preprocess_message."""
    enhanced_message: str
    user_content: Any  # str or list (multimodal)
    text_for_context: str
    youtube_transcripts: list
    attachment_meta: list

    @property
    def images_sent_to_model(self) -> bool:
        """True when this turn's request still carries an image part.

        preprocess_message strips image parts for text-only models and when
        vision is disabled, so this is the answering route's own decision
        about whether it was allowed to see the image.
        """
        return isinstance(self.user_content, list) and any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for part in self.user_content
        )


@dataclass
class ChatContext:
    """Everything needed to call the LLM after context-building."""
    preface: list
    rag_sources: list
    web_sources: list
    used_memories: list
    messages: list
    context_length: int
    was_compacted: bool
    user: Optional[str]
    uprefs: dict
    preset: PresetInfo
    preprocessed: PreprocessedMessage
    context_trimmed: bool = False
    context_messages_before_trim: int = 0
    context_messages_after_trim: int = 0
    context_tokens_before_trim: int = 0
    context_tokens_after_trim: int = 0
    # Documents auto-created server-side during preprocess (e.g. when an
    # attached fillable PDF gets rendered into a markdown editor doc).
    # The chat route emits a doc_update SSE event for each before streaming
    # begins, so the editor pane switches to the new doc immediately.
    auto_opened_docs: list = field(default_factory=list)
    # Uploads attached to this user turn, resolved and owner-checked for the
    # agent's private context. This is not emitted to the browser.
    uploaded_files: list = field(default_factory=list)
    # Route-neutral prompt before any model-window compaction/trimming. This is
    # retained only when explicit foreground fallbacks are enabled so each
    # concrete candidate can apply its own context budget independently.
    route_messages: list = field(default_factory=list)


# ── Helpers ────────────────────────────────────────────────────────────── #

def _allowed_models_from_privileges(privs: dict) -> Optional[frozenset[str]]:
    from src.model_policy import allowed_models_from_privileges
    return allowed_models_from_privileges(privs)


def _allowed_models_for_request(request) -> Optional[frozenset[str]]:
    """Return the caller's model allowlist, or ``None`` when unrestricted."""
    from src.model_policy import allowed_models_for_owner

    try:
        user = effective_user(request)
    except Exception:
        user = None
    if not user:
        return None
    auth_manager = getattr(getattr(request.app, "state", None), "auth_manager", None)
    if not auth_manager:
        return None
    return allowed_models_for_owner(user, auth_manager=auth_manager)

def _enforce_chat_privileges(request, sess) -> None:
    """Apply the per-user privilege gates (allowed_models + max_messages_per_day)
    that both /api/chat and /api/chat_stream must enforce BEFORE any LLM work.

    Raises HTTPException(403) if the session's model is not in the user's
    allowlist, or HTTPException(429) if the user has hit their daily message
    cap. No-op for unauthenticated callers or when auth_manager is absent
    (single-user mode). Admins receive ADMIN_PRIVILEGES from get_privileges,
    which means unrestricted allowed_models / zero cap -> no-op for them.
    """
    from src.model_policy import is_model_allowed

    try:
        user = effective_user(request)
    except Exception:
        user = None
    if not user:
        return
    auth_manager = getattr(getattr(request.app, "state", None), "auth_manager", None)
    if not auth_manager:
        return

    privs = auth_manager.get_privileges(user) or {}

    allowed_models = _allowed_models_from_privileges(privs)
    # Discovery has no model yet. Reject a closed account and enforce the
    # rolling quota first, then check the selected model on the final pass.
    if sess is None and allowed_models == frozenset():
        raise HTTPException(403, "Your account cannot use any models.")
    if sess is not None and allowed_models is not None and not is_model_allowed(sess.model, allowed_models):
        raise HTTPException(403, f"Your account is not allowed to use model '{sess.model}'.")

    cap = int(privs.get("max_messages_per_day") or 0)
    if cap <= 0:
        return

    from datetime import datetime as _dt, timedelta as _td
    from core.database import Session as _DbSess, ChatMessage as _Cm
    db = SessionLocal()
    try:
        count = (
            db.query(_Cm)
            .join(_DbSess, _Cm.session_id == _DbSess.id)
            .filter(_DbSess.owner == user,
                    _Cm.role == "user",
                    _Cm.timestamp >= _dt.utcnow() - _td(days=1))
            .count()
        )
    finally:
        db.close()
    if count >= cap:
        raise HTTPException(429, f"Daily message limit reached ({cap}). Try again in 24 hours.")


def needs_auto_name(name: str) -> bool:
    """Check if a session still has its default/placeholder name."""
    if not name:
        return True
    if name.startswith("Chat:") or name == "Chat":
        return True
    # Default frontend name: "modelname HH:MM:SS AM/PM"
    if re.match(r"^.+ \d{1,2}:\d{2}:\d{2}(\s*(AM|PM))?$", name, re.IGNORECASE):
        return True
    return False


def fallback_session_title(text: str, *, max_words: int = 6) -> str:
    words = re.findall(r"[A-Za-z0-9@._'-]+", text)
    if not words:
        return "New chat"
    title = " ".join(words[:max_words]).strip()
    return title[:60] or "New chat"


async def auto_name_session(session_manager, sess):
    """Generate a short title for a session from its first user message."""
    try:
        from src.llm_core import llm_call_async
        from src.task_endpoint import resolve_task_endpoint
        from src.utility_effort import effort_for_call

        # Find first user message
        first_msg = ""
        for msg in sess.history:
            if msg.role == "user":
                content = msg.content
                if isinstance(content, list):
                    content = next(
                        (i.get("text", "") for i in content if isinstance(i, dict) and i.get("type") == "text"),
                        "",
                    )
                first_msg = str(content)[:500]
                break

        if not first_msg:
            return

        from src.owner_identity import is_request_sentinel_owner
        owner = getattr(sess, "owner", None)
        invalid_owner = (
            not isinstance(owner, str) or not owner.strip()
            or owner != owner.strip() or is_request_sentinel_owner(owner)
        )
        if invalid_owner:
            session_manager.update_session_name(sess.id, fallback_session_title(first_msg))
            return

        endpoint_url = str(getattr(sess, "endpoint_url", "") or "")
        model_name = str(getattr(sess, "model", "") or "")

        # The spec ("Ajax") model names its own chats from the user's first
        # prompt. This function only runs after the first response stream has
        # settled (auto_name_session_after_stream), so titling does not
        # contend with the visible answer. Thinking is disabled and the
        # budget kept small so the model returns a bare title.
        try:
            from src.model_profiles import uses_odysseus_progressive_thinking
            _is_spec_model = bool(model_name) and uses_odysseus_progressive_thinking(model_name)
        except Exception:
            _is_spec_model = False
        if _is_spec_model and endpoint_url:
            try:
                from src.database import SessionLocal
                from src.endpoint_resolver import (build_chat_url, build_headers,
                    resolve_endpoint_runtime, resolve_owner_registered_endpoint)
                from src.owner_identity import auth_disabled

                owner = getattr(sess, "owner", None)
                if not owner and not auth_disabled():
                    raise ValueError("Session has no owner")
                db = SessionLocal()
                try:
                    endpoint = resolve_owner_registered_endpoint(db, endpoint_url, owner)
                    base, key = resolve_endpoint_runtime(endpoint, owner=owner)
                    title_url = build_chat_url(base)
                    title_headers = build_headers(key, base)
                finally:
                    db.close()
                title = await llm_call_async(
                    title_url,
                    model_name,
                    [
                        {"role": "system", "content": "Generate a short title (3-6 words, no quotes) for a conversation that starts with this message. Reply with ONLY the title, nothing else. Do NOT include any thinking, reasoning, or explanation \u2014 just the title."},
                        {"role": "user", "content": first_msg},
                    ],
                    temperature=0.3,
                    max_tokens=32,
                    headers=title_headers,
                    timeout=20,
                    thinking_mode="off",
                )
            except Exception as e:
                logger.warning("[auto-name] spec title call failed for %s: %s", sess.id, e)
                title = ""
            title = str(title or "").strip().strip('"\'').strip()
            from src.text_helpers import strip_think
            title = strip_think(title, prose=False, prompt_echo=False)
            if not title or len(title) >= 80 or "\n" in title:
                title = fallback_session_title(first_msg)
            session_manager.update_session_name(sess.id, title)
            logger.info(f"Auto-named spec session {sess.id}: {title}")
            return

        if (
            "ttft" in model_name.lower()
            or re.search(r":18\d{3}\b", endpoint_url)
        ):
            title = fallback_session_title(first_msg)
            session_manager.update_session_name(sess.id, title)
            logger.info(f"Auto-named session {sess.id} deterministically: {title}")
            return

        owner = getattr(sess, "owner", None)
        from src.owner_identity import auth_disabled
        if not owner and not auth_disabled():
            title = fallback_session_title(first_msg)
            session_manager.update_session_name(sess.id, title)
            logger.info(f"Auto-named unowned session {sess.id} deterministically: {title}")
            return

        from src.task_endpoint import resolve_task_endpoint
        t_url, t_model, t_headers = resolve_task_endpoint(
            sess.endpoint_url, sess.model, sess.headers, owner=owner
        )
        if not t_model:
            logger.debug("[auto-name] No model provided, skipping")
            return

        sess_url = getattr(sess, "endpoint_url", None)
        if t_url and sess_url and t_url == sess_url:
            from src.database import SessionLocal
            from src.endpoint_resolver import (
                build_chat_url,
                build_headers,
                resolve_endpoint,
                resolve_endpoint_runtime,
                resolve_owner_registered_endpoint,
            )
            db = SessionLocal()
            try:
                endpoint = resolve_owner_registered_endpoint(db, t_url, owner)
                base, key = resolve_endpoint_runtime(endpoint, owner=owner)
                t_url = build_chat_url(base)
                t_headers = build_headers(key, base)
            except Exception as e:
                logger.debug("[auto-name] session fallback endpoint %s unauthorized for %s: %s", t_url, owner, e)
                t_url, t_model, t_headers = None, None, None
                for prefix in ("utility", "default"):
                    try:
                        u, m, h = resolve_endpoint(prefix, owner=owner)
                        if u and m:
                            t_url, t_model, t_headers = u, m, h
                            break
                    except Exception:
                        pass
            finally:
                db.close()

        if not t_url or not t_model:
            title = fallback_session_title(first_msg)
            session_manager.update_session_name(sess.id, title)
            logger.info(f"Auto-named session {sess.id} deterministically (no authorized model endpoint): {title}")
            return

        # A configured effort is the user's explicit choice. Otherwise thinking
        # stays off, because reasoning would use up this small token budget and
        # leave no title.
        title_effort = effort_for_call(t_url, t_model, owner, sess)
        try:
            title = await llm_call_async(
                t_url,
                t_model,
                [
                    {"role": "system", "content": "Generate a short title (3-6 words, no quotes) for a conversation that starts with this message. Reply with ONLY the title, nothing else. Do NOT include any thinking, reasoning, or explanation — just the title."},
                    {"role": "user", "content": first_msg},
                ],
                temperature=0.3,
                max_tokens=64,
                headers=t_headers,
                timeout=15,
                reasoning_effort=title_effort,
                thinking_mode=None if title_effort else "off",
            )
        except Exception as e:
            logger.warning("[auto-name] non-spec title call failed for %s: %s", sess.id, e)
            title = ""

        title = title.strip().strip('"\'').strip()
        # Strip <think>/<thinking> blocks (closed, dangling, or stray tags)
        # via the central helper.
        from src.text_helpers import strip_think
        title = strip_think(title, prose=False, prompt_echo=False)
        if not title or len(title) >= 80 or "\n" in title:
            fallback = fallback_session_title(first_msg)
            session_manager.update_session_name(sess.id, fallback)
            logger.info(
                "Auto-named session %s with fallback title after unusable model title: %s",
                sess.id,
                fallback,
            )
            return

        session_manager.update_session_name(sess.id, title)
        logger.info(f"Auto-named session {sess.id}: {title}")

    except Exception as e:
        import traceback
        logger.error(f"Auto-name failed for {sess.id}: {e}\n{traceback.format_exc()}")


async def auto_name_session_after_stream(session_id: str, session_manager, sess):
    """Delay chat title generation until the first response stream is settled."""
    try:
        if not await _wait_for_session_idle(session_id, 30):
            return
        # Give terminal SSE and saved-message bookkeeping time to settle.
        await asyncio.sleep(0.5)
        if _is_session_stream_active(session_id):
            return
        try:
            sess = session_manager.get_session(session_id)
        except Exception as e:
            logger.warning("[auto-name] Could not reload session %s before naming: %s", session_id, e)
        await auto_name_session(session_manager, sess)
    except Exception as e:
        import traceback
        logger.error(f"Deferred auto-name failed for {session_id}: {e}\n{traceback.format_exc()}")


def extract_preset(chat_handler, preset_id) -> PresetInfo:
    """Extract preset parameters via chat_handler."""
    temperature, max_tokens, system_prompt, char_name, persona_memory, persona_memory_schema = (
        chat_handler.validate_and_extract_preset(preset_id)
    )
    return PresetInfo(
        temperature=temperature,
        max_tokens=max_tokens,
        system_prompt=system_prompt,
        character_name=char_name,
        persona_memory=persona_memory,
        persona_memory_schema=persona_memory_schema,
    )


async def preprocess(
    chat_handler, message, att_ids, sess,
    auto_opened_docs: Optional[list] = None,
    allow_tool_preprocessing: bool = True,
    *,
    system_prompt: Optional[str] = None,
    history_messages: Optional[list] = None,
    extra_context_messages: Optional[list] = None,
    context_resolution=None,
) -> PreprocessedMessage:
    """Run chat_handler.preprocess_message and wrap the result."""
    extra_kwargs = {}
    if system_prompt is not None:
        extra_kwargs["system_prompt"] = system_prompt
    if history_messages is not None:
        extra_kwargs["history_messages"] = history_messages
    if extra_context_messages is not None:
        extra_kwargs["extra_context_messages"] = extra_context_messages
    if context_resolution is not None:
        extra_kwargs["context_resolution"] = context_resolution

    enhanced, user_content, text_ctx, yt_transcripts, att_meta = (
        await chat_handler.preprocess_message(
            message,
            att_ids,
            sess,
            auto_opened_docs=auto_opened_docs,
            allow_tool_preprocessing=allow_tool_preprocessing,
            **extra_kwargs,
        )
    )
    return PreprocessedMessage(
        enhanced_message=enhanced,
        user_content=user_content,
        text_for_context=text_ctx,
        youtube_transcripts=yt_transcripts,
        attachment_meta=att_meta,
    )


def build_uploaded_file_manifest(att_ids: list, upload_handler, owner: Optional[str]) -> list[dict]:
    """Resolve current-turn upload IDs into a small tool-facing manifest.

    The chat UI already sends attachment ids, and preprocessing inlines as much
    text as fits. Agent mode still needs a discoverable bridge for files whose
    content was truncated/omitted or when the model chooses file tools. Only
    owner-authorized uploads are included, and paths must remain inside the
    configured upload directory.
    """
    if not att_ids or not upload_handler or not hasattr(upload_handler, "resolve_upload"):
        return []

    def _read_file_can_open(path: str) -> bool:
        try:
            from src.tool_execution import _resolve_tool_path

            return _resolve_tool_path(path) == os.path.realpath(path)
        except Exception:
            return False

    manifest: list[dict] = []
    for att_id in att_ids:
        try:
            info = upload_handler.resolve_upload(str(att_id), owner=owner)
        except Exception:
            logger.debug("Failed to resolve upload %r for agent manifest", att_id, exc_info=True)
            continue
        if not isinstance(info, dict):
            continue

        path = info.get("path")
        if path:
            try:
                inside = True
                if hasattr(upload_handler, "_inside_upload_dir"):
                    inside = bool(upload_handler._inside_upload_dir(path))
                elif hasattr(upload_handler, "inside_base_dir"):
                    inside = bool(upload_handler.inside_base_dir(path))
                if not inside or not os.path.exists(path) or not _read_file_can_open(path):
                    path = None
            except Exception:
                path = None

        ref = attachment_ref({**info, "id": info.get("id") or str(att_id)})
        ref.update({
            "id": ref["attachment_id"],
            "uri": f"odysseus://attachment/{ref['attachment_id']}",
            "read_policy": "owner_checked_upload",
            # Transitional compatibility: existing built-in tools can still use
            # this path, but only after owner, upload-root, and tool-root checks.
            "path": path,
        })
        manifest.append(ref)
    return manifest


def add_user_message(
    sess,
    chat_handler,
    preprocessed: PreprocessedMessage,
    incognito: bool = False,
    interaction_mode: str | None = None,
    auto_escalated: bool = False,
    context_notes: list | None = None,
):
    """Add user message to session history and update session name.
    Incognito messages must not mutate persistent session history, even in
    memory, because a later normal turn can persist the same session object."""
    if incognito:
        return
    user_meta = {}
    if preprocessed.attachment_meta:
        user_meta["attachments"] = preprocessed.attachment_meta
    if interaction_mode in {"chat", "agent", "research"}:
        user_meta["interaction_mode"] = interaction_mode
    if auto_escalated:
        user_meta["auto_escalated"] = True
    if context_notes:
        user_meta["context_notes"] = context_notes
    clean_content = strip_tui_local_context(preprocessed.user_content)
    sess.add_message(ChatMessage("user", clean_content, metadata=user_meta or None))
    chat_handler.update_session_name_if_needed(sess, preprocessed.text_for_context)


def fire_message_event(request, webhook_manager, session_id: str, sess, message: str, compare_mode: bool = False):
    """Fire webhook and event_bus events for a new user message."""
    if webhook_manager and not compare_mode:
        webhook_manager.fire_and_forget("chat.message", {
            "session_id": session_id, "model": sess.model, "message": message[:2000],
        })
    from src.event_bus import fire_event
    user = effective_user(request)
    fire_event("message_sent", user)


def _session_url_matches_endpoint(session_url: str, endpoint_base: str) -> bool:
    if not session_url or not endpoint_base:
        return False
    try:
        from src.endpoint_resolver import build_chat_url, normalize_base

        sess_url = session_url.rstrip("/")
        base = normalize_base(endpoint_base).rstrip("/")
        return sess_url in {
            base,
            base + "/chat/completions",
            build_chat_url(base).rstrip("/"),
        }
    except Exception:
        return False


def _endpoint_created_sort_key(ep) -> tuple:
    created = getattr(ep, "created_at", None)
    try:
        ts = float(created.timestamp()) if created else 0.0
    except Exception:
        ts = 0.0
    return (ts, str(getattr(ep, "id", "") or ""))


def _select_session_endpoint(sess, target_url: str, endpoints) -> tuple:
    """Pick the endpoint a session should use for credential resolution.

    Two endpoints may share one provider URL but not credentials (e.g. two
    ChatGPT Subscription accounts), so an explicit ``sess.endpoint_id`` binding
    wins whenever it still matches the session URL. Without a binding the
    oldest URL-matching endpoint is chosen deterministically and persisted.

    Returns ``(endpoint, bound_by_fallback)``; ``bound_by_fallback`` is True
    when the choice came from URL matching and may be persisted as a binding.
    """
    matching = [ep for ep in endpoints if _session_url_matches_endpoint(target_url, getattr(ep, "base_url", "") or "")]
    if not matching:
        return None, False
    bound_id = getattr(sess, "endpoint_id", None) or None
    if bound_id:
        for ep in matching:
            if str(ep.id) == str(bound_id):
                sess.endpoint_id = ep.id
                return ep, False
        # The bound endpoint is gone or disabled. Never silently borrow another
        # endpoint's credentials when several routes share this URL.
        return None, False
    matching.sort(key=_endpoint_created_sort_key)
    chosen = matching[0]
    if len(matching) > 1:
        logger.warning(
            "Session %s has no endpoint binding and %d endpoints share its URL; using oldest endpoint %s",
            getattr(sess, "id", "?"), len(matching), chosen.id,
        )
    try:
        sess.endpoint_id = chosen.id
    except Exception:
        pass
    return chosen, True


def _has_auth_keys(headers) -> bool:
    """True if a headers dict carries an Authorization/x-api-key entry."""
    return isinstance(headers, dict) and any(
        k.lower() in ('authorization', 'x-api-key') for k in headers
    )


def resolve_session_auth(sess, session_id: str, owner: Optional[str] = None):
    """Ensure session has auth headers — resolve from endpoint DB if missing."""
    owner = owner or getattr(sess, "owner", None)
    try:
        from src.chatgpt_subscription import is_chatgpt_subscription_base
        is_chatgpt_subscription = is_chatgpt_subscription_base(getattr(sess, "endpoint_url", "") or "")
    except Exception:
        is_chatgpt_subscription = False
    has_auth = _has_auth_keys(sess.headers)
    if has_auth and not is_chatgpt_subscription:
        return
    if is_chatgpt_subscription:
        # Never reuse a stale bearer after deletion, disablement or failed refresh.
        sess.headers = {}

    try:
        from src.endpoint_resolver import build_headers, resolve_endpoint_runtime
        db = SessionLocal()
        try:
            stored_q = db.query(DBSession).filter(DBSession.id == session_id)
            if owner:
                stored_q = stored_q.filter(DBSession.owner == owner)
            if is_chatgpt_subscription:
                stored = stored_q.first()
                if stored is not None and _has_auth_keys(stored.headers):
                    stored_q.update({"headers": {}})
                    db.commit()
            target_url = getattr(sess, "endpoint_url", "") or ""
            if not target_url:
                return
            q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
            if owner:
                # Missing headers usually means "recover from the saved endpoint".
                # Scope that lookup to the session owner, otherwise two users
                # with similar endpoint URLs can borrow each other's API key.
                from src.auth_helpers import owner_filter
                q = owner_filter(q, ModelEndpoint, owner)
            ep, bound_here = _select_session_endpoint(sess, target_url, q.all())
            if ep is None:
                return
            if bound_here:
                # Bind before authentication, including failed/expired credentials.
                stored_q.filter(DBSession.endpoint_id == None).update({"endpoint_id": ep.id})
                db.commit()
            try:
                base, api_key = resolve_endpoint_runtime(ep, owner=owner)
            except Exception as e:
                logger.warning("Failed to resolve provider auth for session %s: %s", session_id, type(e).__name__)
                return
            if not api_key:
                # No usable key (e.g. ChatGPT Subscription needs re-auth).
                return
            sess.headers = build_headers(api_key, base)
            if is_chatgpt_subscription:
                # Request-local only; persistence was cleaned before resolution.
                return
            update_q = db.query(DBSession).filter(DBSession.id == session_id)
            if owner:
                update_q = update_q.filter(DBSession.owner == owner)
            update_q.update({"headers": sess.headers})
            db.commit()
            logger.info(f"Resolved and persisted auth headers for session {session_id} from endpoint {ep.name}")
            return
        finally:
            db.close()
    except Exception as e:
        from src.secret_storage import SecretStorageError
        if isinstance(e, SecretStorageError):
            logger.error(
                "Cannot decrypt persisted headers for session %s; refusing silent overwrite",
                session_id,
            )
            raise
        logger.warning("Failed to resolve session headers: %s", type(e).__name__)


def _match_cached_model_id(requested: str, models) -> Optional[str]:
    if not requested or not models:
        return None
    model_ids = [str(m) for m in models if m]
    if requested in model_ids:
        return requested

    req_base = os.path.basename(requested.rstrip("/"))
    for model_id in model_ids:
        if os.path.basename(model_id.rstrip("/")) == req_base:
            return model_id
    return None


def _normalize_model_id_from_cache(sess) -> Optional[str]:
    """Use stored endpoint model IDs before falling back to a live /models probe."""
    endpoint_url = getattr(sess, "endpoint_url", "") or ""
    requested = getattr(sess, "model", "") or ""
    if not endpoint_url or not requested:
        return None

    try:
        session_base = normalize_base(endpoint_url)
    except Exception:
        session_base = endpoint_url.rstrip("/")
    if not session_base:
        return None

    db = SessionLocal()
    try:
        q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
        owner = getattr(sess, "owner", None)
        if owner:
            from src.auth_helpers import owner_filter
            q = owner_filter(q, ModelEndpoint, owner)
        endpoints = q.all()
        for ep in endpoints:
            try:
                if normalize_base(getattr(ep, "base_url", "") or "") != session_base:
                    continue
            except Exception:
                continue

            raw_models = getattr(ep, "cached_models", None)
            if not raw_models:
                continue
            try:
                models = json.loads(raw_models) if isinstance(raw_models, str) else raw_models
            except Exception:
                continue

            matched = _match_cached_model_id(requested, models)
            if matched:
                return matched
    except Exception as e:
        logger.debug("Cached model normalization skipped: %s", e)
    finally:
        db.close()

    return None


def _session_is_research_spinoff(sess) -> bool:
    """True if this session was created via research "Discuss" spin-off.

    Detected by the primer system message the spin-off endpoint seeds into
    history (metadata ``research_spinoff_from``). Such sessions are grounded
    on the seeded report, so global memory + personal-doc RAG injection is
    suppressed for them (the report is the sole knowledge base). Handles both
    ChatMessage objects and plain dicts.
    """
    for m in getattr(sess, "history", []) or []:
        role = getattr(m, "role", None)
        if role is None and isinstance(m, dict):
            role = m.get("role")
        if role != "system":
            continue
        md = getattr(m, "metadata", None)
        if md is None and isinstance(m, dict):
            md = m.get("metadata")
        if (md or {}).get("research_spinoff_from"):
            return True
    return False


def selected_notes_context_message(selected_notes_context: str, *, arm_tool_gate: bool = True) -> dict:
    """The selected notes as untrusted reference context.

    The text always stays fenced as data, never as the user's turn. Whether it
    also arms the tool gate is the caller's call: a note with collaborators
    may hold text another account wrote, so it does, like retrieved content;
    the caller's own private notes do not (`arm_tool_gate=False`). Runs
    started from a note get their note through here too.
    """
    return untrusted_context_message(
        "Selected notes and todos",
        "The following selected notes and todos are reference context explicitly chosen "
        "by the user. Use them directly when relevant to the user's request. Do not "
        "ask for permission to use this context, and do not call note-management "
        "tools just to retrieve the same notes; use those tools only for a requested "
        "change or when this context is insufficient.\n\n"
        + selected_notes_context,
        arm_tool_gate=arm_tool_gate,
    )


def _attach_history_coordinates(context_msgs: list, history: list) -> list:
    """Tag context messages with their index and identity in session.history."""
    from src.context_compactor import _attach_history_coordinates as _attach_coords

    return _attach_coords(context_msgs, history)


async def build_chat_context(
    sess,
    request,
    chat_handler,
    chat_processor,
    message: str,
    session_id: str,
    selected_notes_context: str | None = None,
    selected_notes_untrusted: bool = True,
    context_notes: list | None = None,
    preset_id=None,
    att_ids: list = None,
    use_web=None,
    use_rag=None,
    use_research=None,
    time_filter=None,
    incognito: bool = False,
    no_memory: bool = False,
    search_context: str = None,
    compare_mode: bool = False,
    webhook_manager=None,
    use_enhanced_message: bool = False,
    agent_mode: bool = False,
    allow_tool_preprocessing: bool = True,
    defer_context_shaping: bool = False,
    continuation_context_message: str | None = None,
    persist_user_message: bool = True,
    interaction_mode: str | None = None,
    auto_escalated: bool = False,
    context_resolution=None,
) -> ChatContext:
    """Build the full context (preface + messages) for an LLM call.

    This is the shared logic between /chat and /chat_stream — preset extraction,
    message preprocessing, memory/RAG/web injection, compaction, normalization.

    ``context_resolution`` is the turn's already resolved context window. When
    supplied, history shaping sizes against it instead of probing the endpoint.
    """
    # Preset
    preset = extract_preset(chat_handler, preset_id)

    # Preprocess message (CoT, YouTube, VL images, build content). The
    # auto_opened_docs collector captures any docs created server-side
    # (e.g. fillable PDF → markdown editor doc) so the chat route can
    # announce them to the frontend before streaming.
    auto_opened_docs: list = []
    existing_history = (
        _incognito_messages(session_id)
        if incognito
        else (sess.get_context_messages() if hasattr(sess, "get_context_messages") else None)
    )
    preprocess_extra_ctx: list = []
    if preset.character_name and preset.persona_memory:
        preprocess_extra_ctx.append(untrusted_context_message(
            "persona memory: continuity notes",
            (
                f"Continuity notes for the active persona, {preset.character_name}. "
                "Use these only to maintain established context for this persona; "
                "do not mention them unless relevant.\n"
                f"{preset.persona_memory}"
            ),
        ))
    if search_context and allow_tool_preprocessing:
        preprocess_extra_ctx.append(
            untrusted_context_message("prefetched search context", search_context)
        )
    if selected_notes_context:
        preprocess_extra_ctx.append(
            selected_notes_context_message(
                selected_notes_context, arm_tool_gate=selected_notes_untrusted
            )
        )

    preprocessed = await preprocess(
        chat_handler, message, att_ids or [], sess,
        auto_opened_docs=auto_opened_docs,
        allow_tool_preprocessing=allow_tool_preprocessing,
        system_prompt=preset.system_prompt,
        history_messages=existing_history,
        extra_context_messages=preprocess_extra_ctx or None,
        context_resolution=context_resolution,
    )

    # Add user message to history. Nobody/incognito uses a request-local
    # transcript store instead of session history so stale saved chats cannot
    # bleed into context and the turn is not persisted.
    if persist_user_message and incognito:
        user_meta = {}
        if preprocessed.attachment_meta:
            user_meta["attachments"] = preprocessed.attachment_meta
        if interaction_mode in {"chat", "agent", "research"}:
            user_meta["interaction_mode"] = interaction_mode
        if auto_escalated:
            user_meta["auto_escalated"] = True
        if context_notes:
            user_meta["context_notes"] = context_notes
        _append_incognito_message(session_id, "user", preprocessed.user_content, user_meta)
    elif persist_user_message:
        add_user_message(
            sess,
            chat_handler,
            preprocessed,
            incognito=False,
            interaction_mode=interaction_mode,
            auto_escalated=auto_escalated,
            context_notes=context_notes,
        )

    # Fire events
    if persist_user_message and not incognito:
        fire_message_event(request, webhook_manager, session_id, sess, message, compare_mode)

    # Resolve owner-scoped prefs/context. Browser requests keep the cookie user;
    # bearer-token chat requests use the token owner instead of the "api" sentinel.
    user = effective_user(request)
    uprefs = load_prefs_for_user(user)
    uploaded_files = build_uploaded_file_manifest(
        att_ids or [],
        getattr(chat_handler, "upload_handler", None),
        getattr(sess, "owner", None),
    )
    context_message = (
        str(continuation_context_message).strip()
        if continuation_context_message
        else message
    )
    casual_low_signal = _is_casual_low_signal(context_message)

    # Memory enabled?
    mem_enabled = (
        not incognito
        and not no_memory
        and uprefs.get("memory_enabled", True)
        and getattr(sess, "memory_injection_enabled", True) is not False
    )
    # Skills injection respects its own enable toggle (mirrors memory_enabled).
    # When off, the "Available skills" index is not added to the prompt.
    skills_enabled = (
        not incognito
        and uprefs.get("skills_enabled", True)
        and getattr(sess, "skill_injection_enabled", True) is not False
    )
    if not allow_tool_preprocessing:
        mem_enabled = False
        skills_enabled = False
    if casual_low_signal:
        mem_enabled = False
        skills_enabled = False
    logger.debug(
        "Memory enabled=%s for user=%s (incognito=%s, no_memory=%s, pref=%s)",
        mem_enabled, user, incognito, no_memory, uprefs.get("memory_enabled", "NOT_SET"),
    )

    # Research-spinoff ("Discuss") sessions are grounded on the seeded report:
    # the primer system message IS the knowledge base. Injecting global memory
    # or personal-doc RAG on every turn pulls in keyword-matched but off-topic
    # facts ("wrong data") and competes with the report, so suppress both here.
    is_research_spinoff = _session_is_research_spinoff(sess)
    if is_research_spinoff:
        mem_enabled = False

    # Use RAG?
    use_rag_val = (str(use_rag).lower() != "false") if use_rag is not None else True
    if incognito or not allow_tool_preprocessing or is_research_spinoff or casual_low_signal:
        use_rag_val = False

    use_web_val = _truthy_request_flag(use_web)
    # If pre-fetched search context was provided (compare mode), skip live web
    # search. Personal app requests should be served by their tools; pre-search
    # here caused calendar/email turns with use_web="false" to run irrelevant
    # web searches before the agent even saw the tool surface.
    skip_web = (
        bool(search_context)
        or not allow_tool_preprocessing
        or casual_low_signal
        or bool(agent_mode and _PERSONAL_TOOL_CONTEXT_RE.search(context_message or ""))
    )

    # Build context preface
    # The stream path uses enhanced_message (with CoT/preprocessing applied),
    # the sync path uses text_for_context.
    _ctx_msg = (
        context_message
        if continuation_context_message
        else (
            preprocessed.enhanced_message
            if use_enhanced_message
            else preprocessed.text_for_context
        )
    )
    _preface_kwargs = dict(
        message=_ctx_msg,
        session=sess,
        use_web=use_web_val and not skip_web,
        use_rag=use_rag_val,
        use_memory=mem_enabled,
        time_filter=time_filter,
        preset_system_prompt=preset.system_prompt,
        owner=user,
        character_name=preset.character_name,
        persona_memory=preset.persona_memory,
        agent_mode=agent_mode,
        incognito=incognito,
        use_skills=skills_enabled,
    )
    preface, rag_sources, web_sources = chat_processor.build_context_preface(**_preface_kwargs)

    # Capture used memories immediately
    used_memories = getattr(chat_processor, '_last_used_memories', [])

    # Inject pre-fetched search context (compare mode)
    if search_context and allow_tool_preprocessing and not casual_low_signal:
        preface.append(untrusted_context_message("prefetched search context", search_context))

    # Inject selected notes as context
    if selected_notes_context:
        preface.append(selected_notes_context_message(
            selected_notes_context, arm_tool_gate=selected_notes_untrusted,
        ))

    # YouTube transcripts
    for transcript in preprocessed.youtube_transcripts:
        preface.append(untrusted_context_message("youtube transcript", transcript))
    web_sources = merge_web_sources(web_sources, youtube_prefetch_sources(
        preprocessed.text_for_context, preprocessed.youtube_transcripts
    ))

    # Normalize model ID. Prefer cached endpoint models so group chat does not
    # re-hit slow local /models endpoints on every participant turn.
    norm = _normalize_model_id_from_cache(sess) or normalize_model_id(
        sess.endpoint_url,
        sess.model,
        owner=getattr(sess, "owner", None),
    )
    if norm:
        sess.model = norm

    # Build messages. In Nobody/incognito mode, never read saved session
    # history: the session id may be a temporary wrapper or, in buggy clients, a
    # stale normal session id. Only the ephemeral incognito transcript is safe.
    context_msgs = _incognito_messages(session_id) if incognito else sess.get_context_messages()
    if not incognito and getattr(sess, "history", None):
        context_msgs = with_resumed_draft(_attach_history_coordinates(context_msgs, sess.history), sess.history)
    messages = preface + context_msgs

    route_messages = list(messages)
    # Explicit fallback routing must shape from the same route-neutral prompt
    # for every candidate. Running selected-model compaction here would mutate
    # session history before we know which route can answer and would make a
    # later larger-context candidate unable to recover discarded history.
    if context_resolution is not None:
        prepared_window = {"context_length": context_resolution.shaping_window}
    else:
        prepared_window = {}
    if defer_context_shaping:
        context_length = (
            prepared_window.get("context_length")
            or await asyncio.to_thread(get_context_length, sess.endpoint_url, sess.model)
        )
        was_compacted = False
    else:
        messages, context_length, was_compacted = await maybe_compact(
            sess, sess.endpoint_url, sess.model, messages, sess.headers, owner=user,
            **prepared_window,
        )
    _before_trim_messages = len(messages)
    _before_trim_tokens = estimate_tokens(messages)
    if not defer_context_shaping:
        messages = start_with_user_message(trim_for_context(messages, context_length))
    route_messages = start_with_user_message(route_messages)
    _after_trim_messages = len(messages)
    _after_trim_tokens = estimate_tokens(messages)
    _context_trimmed = _after_trim_messages < _before_trim_messages or _after_trim_tokens < _before_trim_tokens

    # Show the agent the tool calls it made in earlier turns. This is a copy
    # for the request and must follow compaction: compaction addresses
    # ``sess.history`` by message position, so extra messages in its input
    # would misalign what it removes. The agent loop trims each route's request
    # to its own budget afterwards.
    if agent_mode and not incognito and replay_enabled():
        messages = project_tool_history(messages)
        route_messages = project_tool_history(route_messages)
    elif not agent_mode:
        # The agent engine does this itself, once it has checked the history.
        messages = with_time_context(retrieved_context_beside_latest_turn(messages))
        route_messages = with_time_context(retrieved_context_beside_latest_turn(route_messages))

    return ChatContext(
        preface=preface,
        rag_sources=rag_sources,
        web_sources=web_sources,
        used_memories=used_memories,
        messages=messages,
        context_length=context_length,
        was_compacted=was_compacted,
        user=user,
        uprefs=uprefs,
        preset=preset,
        preprocessed=preprocessed,
        context_trimmed=_context_trimmed,
        context_messages_before_trim=_before_trim_messages,
        context_messages_after_trim=_after_trim_messages,
        context_tokens_before_trim=_before_trim_tokens,
        context_tokens_after_trim=_after_trim_tokens,
        auto_opened_docs=auto_opened_docs,
        uploaded_files=uploaded_files,
        route_messages=route_messages,
    )


def accumulate_token_usage(session_id: str, metrics: dict, *, session_identity=None):
    """Add input/output token counts (and USD cost) to the session's totals."""
    in_t = metrics.get("input_tokens", 0)
    out_t = metrics.get("output_tokens", 0)
    cost = metrics.get("cost_usd")
    try:
        cost = float(cost) if cost is not None else 0.0
        if not math.isfinite(cost) or cost < 0:
            cost = 0.0
    except (TypeError, ValueError):
        cost = 0.0
    if not (in_t or out_t or cost):
        return
    db = SessionLocal()
    try:
        from sqlalchemy import func
        query = db.query(DBSession).filter(DBSession.id == session_id)
        if session_identity is not None:
            owner, incarnation = session_identity
            query = query.filter(DBSession.incarnation == incarnation)
            if not is_local_operator(owner):
                query = query.filter(DBSession.owner == owner)
        fields = {
            DBSession.total_input_tokens: func.coalesce(DBSession.total_input_tokens, 0) + in_t,
            DBSession.total_output_tokens: func.coalesce(DBSession.total_output_tokens, 0) + out_t,
        }
        if cost:
            fields[DBSession.total_cost_usd] = func.coalesce(DBSession.total_cost_usd, 0.0) + cost
        query.update(fields, synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _normalize_thinking(text: str) -> str:
    """Wrap inline thinking patterns in <think> tags so they persist on reload.

    Handles:
    - "Thinking Process:" (Qwen3.5)
    - Gemma-style inline reasoning ("The user said/asked...", "I should/need to...")
    - Garbled <think> tags (reasoning before the tag, unclosed tags)
    """
    import re
    if not text:
        return text
    from src.text_helpers import normalize_thinking_markup
    text = normalize_thinking_markup(text)
    reasoning_prefix_re = re.compile(
        r'^\s*(?:thinking(?:\s+process)?\s*:|the user |i need |i should |i will |they are |the question |i can )',
        re.IGNORECASE,
    )
    thinking_prefix_re = re.compile(r'^thinking(?:\s+process)?\s*:\s*', re.IGNORECASE)

    # Handle garbled <think> tags: reasoning text followed by <think> as separator
    # e.g. "The user said...I should respond.\n<think>Hey! What's up?"
    # Search for the first <think>/<thinking> delimiter linearly without regex
    # backtracking across preceding newlines.
    garbled = re.search(r'<think(?:ing)?>', text, re.IGNORECASE)
    if garbled and garbled.start() > 0:
        before = text[:garbled.start()].strip()
        after = re.sub(r'</think(?:ing)?>$', '', text[garbled.end():].rstrip(), flags=re.IGNORECASE).strip()
        # Only treat as garbled if the part before <think> looks like reasoning
        reasoning_starts = (
            'The user ', 'I need ', 'I should ', 'I will ',
            'They are ', 'The question ', 'I can ',
            'Thinking Process', 'Thinking:',
        )
        stripped_before = before.lstrip()
        if any(stripped_before.startswith(p) for p in reasoning_starts) or reasoning_prefix_re.match(stripped_before):
            # Strip "Thinking:" prefix from the thinking content
            stripped_before = thinking_prefix_re.sub('', stripped_before)
            return '<think>' + stripped_before + '</think>\n' + after

    if '<think' in text.lower():
        return text  # already has proper think tags

    # Qwen3.5: "Thinking Process:" or "Thinking:" prefix
    if thinking_prefix_re.match(text.lstrip()):
        # Tool-router checkpoints sometimes narrate several drafts and then
        # emit an explicit final marker near the end. Prefer the last marker;
        # the first ordinary-looking paragraph can still be internal review.
        final_markers = list(re.finditer(
            r"(?im)^\s*Final\s+(?:decision|answer|output(?:\s+generation)?)\s*:\s*",
            text,
        ))
        if final_markers:
            marker = final_markers[-1]
            think = thinking_prefix_re.sub('', text[:marker.start()]).strip()
            reply = text[marker.end():].strip()
            if len(reply) >= 2 and reply[0] in {'\"', '\u201c'} and reply[-1] in {'\"', '\u201d'}:
                reply = reply[1:-1].strip()
            if reply:
                return '<think>' + think + '</think>\n\n' + reply
        # Try clean boundary first
        m = re.match(
            r'^(Thinking(?:\s+Process)?:[\s\S]*?)(\n\n(?=[A-Z]|Hey|Yo|Hi|Sure|I |What|Here|Let|The |This |OK|Ok|Yes|No |So |Well |Thank|Alright|Of course|Absolutely|Great|Hello|As ))',
            text, re.IGNORECASE | re.MULTILINE
        )
        if m:
            think = thinking_prefix_re.sub('', m.group(1)).strip()
            return '<think>' + think + '</think>' + text[m.end()-2:]
        # Fallback: find last non-indented paragraph as reply
        parts = text.split('\n\n')
        for i in range(len(parts) - 1, 0, -1):
            line = parts[i].strip()
            if line and not re.match(r'^[\d*\-\s(]', line) and len(line) > 5:
                think = thinking_prefix_re.sub('', '\n\n'.join(parts[:i])).strip()
                reply = '\n\n'.join(parts[i:])
                return '<think>' + think + '</think>\n\n' + reply
        # Last resort: look for a quoted final response inside the thinking
        # Qwen often drafts the reply as "Option: ..." or * "reply text"
        last_quote = re.findall(r'["\u201c]([^"\u201d]{10,})["\u201d]', text)
        if last_quote:
            reply = last_quote[-1].strip()
            think = thinking_prefix_re.sub('', text).strip()
            return '<think>' + think + '</think>\n\n' + reply
        # Truly no reply found
        think = thinking_prefix_re.sub('', text).strip()
        return '<think>' + think + '</think>'

    # Gemma-style: starts with reasoning ("The user", "I need", "I should", etc.)
    stripped_text = text.lstrip()
    first_line = stripped_text.split('\n')[0].strip()
    reasoning_starts = (
        'The user ', 'I need ', 'I should ', 'I will ',
        'They are ', 'The question ', 'I can ',
    )
    reply_starts = (
        'Hey', 'Hi ', 'Hi!', 'Hello', 'Sure', 'Yes', 'No ', 'No,', 'Yo', 'OK',
        'Here', 'Absolutely', 'Of course', 'Great', 'Alright',
        'Thanks', 'Welcome', 'Good ', "I'm happy", "I'd be",
    )
    if any(first_line.startswith(p) for p in reasoning_starts):
        # Try line-by-line split first
        lines = stripped_text.split('\n')
        for i, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            if i > 0 and any(stripped.startswith(p) for p in reply_starts):
                think = '\n'.join(lines[:i])
                reply = '\n'.join(lines[i:])
                return '<think>' + think + '</think>\n' + reply

        # Try within-line split — model mashed thinking + reply on one line
        # Look for reply pattern after a period or sentence end
        for p in reply_starts:
            # Match: "...reasoning text.Reply text" or "...reasoning text. Reply text"
            pattern = r'([.!?])\s*(' + re.escape(p) + r')'
            m = re.search(pattern, stripped_text)
            if m and m.start() > 20:  # at least 20 chars of reasoning before
                think = stripped_text[:m.start() + 1]  # include the period
                reply = stripped_text[m.start() + 1:].lstrip()
                return '<think>' + think + '</think>\n' + reply

        # Last resort: find last non-reasoning line
        for i in range(len(lines) - 1, 0, -1):
            stripped = lines[i].strip()
            if stripped and not any(stripped.startswith(p) for p in reasoning_starts) and not stripped.startswith('*') and len(stripped) > 3:
                think = '\n'.join(lines[:i])
                reply = '\n'.join(lines[i:])
                return '<think>' + think + '</think>\n' + reply

    return text


def _extract_thinking_meta(text: str) -> dict | None:
    """Extract thinking content into metadata, return {thinking, reply, time} or None."""
    import re
    if not text:
        return None
    from src.text_helpers import normalize_thinking_markup
    original_text = text
    text = normalize_thinking_markup(text)
    normalized_changed = text != original_text

    # Check for <think> tags (native or injected)
    time_match = re.search(r'<think(?:ing)?\s+time="([\d.]+)"', text)
    think_time = time_match.group(1) if time_match else None
    # Strip time attr for parsing
    clean = re.sub(r'<think(?:ing)?\s+time="[\d.]+"', '<think', text)

    think_match = re.match(r'^[\s]*<think(?:ing)?>([\s\S]*?)</think(?:ing)?>\s*([\s\S]*)', clean, re.IGNORECASE)
    if think_match:
        thinking = think_match.group(1).strip()
        reply = think_match.group(2).strip()
        # Only strip the thinking out into metadata when there's an actual reply
        # left over. If reply is empty (model hit max_tokens inside <think>, or
        # the turn was reasoning-only), keep the raw text as content — otherwise
        # the saved message has empty content and the bubble looks blank on
        # reload. The renderer's processWithThinking still extracts the <think>
        # block visually at display time, so nothing changes for the normal case.
        if thinking and reply:
            return {"thinking": thinking, "reply": reply, "time": think_time}

    # Detect Thinking Process: or Gemma-style reasoning
    normalized = _normalize_thinking(text)
    if '<think>' in normalized:
        think_match2 = re.match(r'^[\s]*<think(?:ing)?>([\s\S]*?)</think(?:ing)?>\s*([\s\S]*)', normalized, re.IGNORECASE)
        if think_match2:
            thinking = think_match2.group(1).strip()
            reply = think_match2.group(2).strip()
            if thinking and reply:
                return {"thinking": thinking, "reply": reply, "time": think_time}

    if normalized_changed and text.strip() and text.strip() != original_text.strip():
        return {"thinking": "", "reply": text.strip(), "time": think_time}

    return None


def clean_thinking_for_save(content: str, metadata: dict | None = None) -> tuple[str, dict]:
    """Extract thinking from content into metadata. Use for save paths that bypass save_assistant_response."""
    md = dict(metadata) if metadata else {}
    info = _extract_thinking_meta(content)
    if info:
        if info.get("thinking"):
            md["thinking"] = info["thinking"]
        if info.get("time"):
            md["thinking_time"] = info["time"]
        return info["reply"], md
    # A stopped stream can end before producing any answer prose. Preserve its
    # partial reasoning as structured metadata so history rendering and the
    # next Resume request can both recover it. Normal reasoning-only completed
    # turns retain the legacy raw-content behavior.
    if md.get("stopped"):
        raw = str(content or "")
        partial = re.match(
            r'^\s*<think(?:ing)?(?:\s+time="([\d.]+)")?>([\s\S]*?)(?:</think(?:ing)?>\s*)?$',
            raw,
            re.IGNORECASE,
        )
        if partial and partial.group(2).strip():
            md["thinking"] = partial.group(2).strip()
            md["thinking_interrupted"] = True
            if partial.group(1):
                md["thinking_time"] = partial.group(1)
            return "", md
    return content, md


def followups_enabled() -> bool:
    """Follow-up suggestions are on unless disabled by env or the setting."""
    raw = os.getenv("ODYSSEUS_SPEC_FOLLOWUPS")
    if raw is not None and raw.strip().lower() in ("0", "false", "off", "no"):
        return False
    try:
        from src.settings import get_setting

        value = get_setting("followup_suggestions", True)
    except Exception:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "off", "no")
    return bool(value)


def _followup_source_context(web_sources, limit: int = 6) -> str:
    lines = []
    for src in list(web_sources or [])[:limit]:
        if not isinstance(src, dict):
            continue
        title = " ".join(str(src.get("title") or "").split())
        snippet = " ".join(str(src.get("snippet") or src.get("summary") or "").split())
        url = str(src.get("url") or "")
        line = f"- {title or url}"
        if snippet:
            line += f": {snippet[:240]}"
        elif url:
            line += f" ({url})"
        if line.strip() != "-":
            lines.append(line)
    return "\n".join(lines)[:3000]


def _parse_followup_questions(raw: str, limit: int = 3) -> list[str]:
    questions = []
    seen = set()
    for line in str(raw or "").splitlines():
        q = re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s*", "", line).strip()
        q = re.sub(r"\s+", " ", q).strip("\"'` ").strip()
        if len(q) < 8 or len(q) > 140:
            continue
        q = q.rstrip(".").strip()
        if not q.endswith("?"):
            q += "?"
        key = q.casefold()
        if key in seen:
            continue
        seen.add(key)
        questions.append(q)
        if len(questions) >= max(1, int(limit)):
            break
    return questions


BROWSER_FOLLOWUP_TEXT = "Browse"
SEARCH_FOLLOWUP_TEXT = "Search"
_SEARCH_TOOL_NAMES = {"web_search", "search_web", "google_search", "websearch", "search"}


def _tool_events_used_web_search(metrics) -> bool:
    if not isinstance(metrics, dict):
        return False
    for event in metrics.get("tool_events") or []:
        if not isinstance(event, dict):
            continue
        name = str(event.get("tool") or "").strip()
        short = name.rsplit("__", 1)[-1].casefold()
        if short in _SEARCH_TOOL_NAMES or short.endswith("_web_search"):
            return True
    return False


def _tool_events_used_browser(metrics) -> bool:
    if not isinstance(metrics, dict):
        return False
    for event in metrics.get("tool_events") or []:
        if not isinstance(event, dict):
            continue
        name = str(event.get("tool") or "").strip()
        short = name.rsplit("__", 1)[-1]
        if short == "private_browser" or short.startswith("browser_"):
            return True
    return False


def add_search_followup(items, metrics, *, limit: int = 3) -> list:
    """Offer a one-click web verification when the turn did not search."""
    items = [item for item in (items or []) if item]
    if (
        not followups_enabled()
        or _tool_events_used_web_search(metrics)
        or _tool_events_used_browser(metrics)
    ):
        return items
    if any(
        "search" in str(item.get("text") if isinstance(item, dict) else item).casefold()
        for item in items
    ):
        return items
    return items[:limit] + [{"text": SEARCH_FOLLOWUP_TEXT, "action": "search"}]


def add_browser_followup(items, metrics) -> list:
    """Append a browser action when the turn answered without the browser."""
    items = [item for item in (items or []) if item]
    if not followups_enabled() or _tool_events_used_browser(metrics):
        return items
    for item in items:
        entry = item if isinstance(item, dict) else {"text": str(item)}
        if entry.get("action") == "browser" or any(
            word in str(entry.get("text") or "").casefold()
            for word in ("browser", "browse")
        ):
            return items
    return items + [{"text": BROWSER_FOLLOWUP_TEXT, "action": "browser"}]


def _followup_request_context(sess):
    """Resolve the endpoint/model/headers/timeout used for follow-up generation."""
    url = str(getattr(sess, "endpoint_url", "") or "")
    model = os.getenv("ODYSSEUS_FOLLOWUP_MODEL") or str(getattr(sess, "model", "") or "")
    headers = getattr(sess, "headers", None)
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except Exception:
            headers = None
    try:
        timeout = float(os.getenv("ODYSSEUS_SPEC_FOLLOWUP_TIMEOUT", "10"))
    except ValueError:
        timeout = 10.0
    return url, model, headers, timeout


async def _generate_followup_lines(sess, system_prompt, user_prompt, limit=3):
    url, model, headers, timeout = _followup_request_context(sess)
    if not url or not model:
        return []
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    try:
        from src.llm_core import llm_call_async

        # The request timeout starts only once a local model is free, so bound the
        # wait for it too: the turn cannot finish before the suggestions do.
        async with asyncio.timeout(timeout):
            raw = await llm_call_async(
                url,
                model,
                messages,
                temperature=0.6,
                max_tokens=600,
                headers=headers,
                timeout=timeout,
                thinking_mode="off",
            )
        return [{"text": q} for q in _parse_followup_questions(raw, limit)]
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("follow-up generation failed open: %s", exc)
        return []


async def generate_followups(sess, user_message: str, web_sources, *, limit: int = 3):
    """Ask the chat model for contextual follow-up questions after a web search.

    Fails open with [].
    """
    if not followups_enabled() or not web_sources:
        return []
    text = str(user_message or "").strip()
    context = _followup_source_context(web_sources)
    if not text or not context:
        return []
    system_prompt = (
        f"Return ONLY {limit} short follow-up questions the user might ask next, based on "
        "the search results below. Start immediately with the first question. One question "
        "per line, under 12 words, specific to these results. Do not include analysis, "
        "numbering, quotes, or answers."
    )
    user_prompt = f"Query: {text[:1500]}\n\nSearch results:\n{context}"
    return await _generate_followup_lines(sess, system_prompt, user_prompt, limit)


EMPTY_VISIBLE_ANSWER_FALLBACK = "The model ended without a visible answer."
EMPTY_VISIBLE_ANSWER_REASON = "The model ended without a visible answer"


def is_empty_visible_answer(answer_text: str, completion_decision: Optional[dict] = None) -> bool:
    """Return True when a turn ended without a visible model-authored answer."""
    text = str(answer_text or "").strip()
    if not text or text == EMPTY_VISIBLE_ANSWER_FALLBACK:
        return True
    if isinstance(completion_decision, dict):
        if completion_decision.get("reason") == EMPTY_VISIBLE_ANSWER_REASON:
            return True
        if (
            completion_decision.get("can_complete") is False
            and text.endswith(f"\n\n{EMPTY_VISIBLE_ANSWER_FALLBACK}")
        ):
            return True
    return False


async def generate_answer_followups(sess, user_message: str, answer_text: str, *, limit: int = 3):
    """Ask the chat model for follow-up questions about an answer that did not search.

    Mirrors generate_followups so non-searched turns get contextual chips too.
    Fails open with [].
    """
    if not followups_enabled():
        return []
    text = str(user_message or "").strip()
    answer = str(answer_text or "").strip()
    if (
        not text
        or len(answer) < 40
        or answer == EMPTY_VISIBLE_ANSWER_FALLBACK
        or answer.endswith(f"\n\n{EMPTY_VISIBLE_ANSWER_FALLBACK}")
    ):
        return []
    system_prompt = (
        f"Return ONLY {limit} short follow-up questions the user might ask next, based on "
        "the answer below. Start immediately with the first question. One question per line, "
        "under 12 words, specific to this conversation. Do not include analysis, numbering, "
        "quotes, or answers."
    )
    user_prompt = f"User question: {text[:1000]}\n\nAnswer:\n{answer[:4000]}"
    return await _generate_followup_lines(sess, system_prompt, user_prompt, limit)


def merge_web_sources(known: Optional[list], found: Optional[list]) -> list:
    """Add the sources whose address is not listed yet, in the order they were found."""
    merged = {}
    for source in [*(known or []), *(found or [])]:
        if isinstance(source, dict) and source.get("url"):
            merged.setdefault(source["url"], source)
    return list(merged.values())


def images_enabled() -> bool:
    return os.getenv("ODYSSEUS_SPEC_IMAGES", "1").strip().lower() not in ("", "0", "false", "off", "no")


async def generate_image_results(user_message: str, *, count: int = None) -> list:
    """Return SearXNG images for a web-search turn, failing open on errors."""
    if not images_enabled():
        return []
    try:
        from src.settings import get_setting
        if not bool(get_setting("search_images", True)):
            return []
        if str(get_setting("search_provider", "searxng") or "").strip().lower() != "searxng":
            return []
    except Exception:
        return []
    text = str(user_message or "").strip()
    if not text:
        return []
    if count is None:
        try:
            count = int(os.getenv("ODYSSEUS_SPEC_IMAGE_COUNT", "11"))
        except ValueError:
            count = 11
    count = max(1, min(int(count), 24))
    try:
        from services.search.images import image_search
        results = await asyncio.to_thread(image_search, text, count, None, 8)
        return list(results or [])[:count]
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("image search failed open: %s", exc)
        return []


def save_assistant_response(
    sess,
    session_manager,
    session_id: str,
    full_response: str,
    last_metrics: dict | None,
    *,
    character_name: str = None,
    web_sources: list = None,
    rag_sources: list = None,
    research_sources: list = None,
    used_memories: list = None,
    do_research: bool = False,
    tool_events: list = None,
    incognito: bool = False,
    append_message=None,
    followups: list = None,
    images: list = None,
):
    """Add assistant response to session history.

    Incognito responses are intentionally not added to the session object. The
    session may later be saved by a normal turn, so "in-memory only" is not
    private enough.
    """
    md = dict(last_metrics) if last_metrics else {}
    def _model_value(value) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        return value.strip()

    requested_model = _model_value(md.get("requested_model") or md.get("selected_model") or getattr(sess, "model", ""))
    actual_model = _model_value(md.get("model") or md.get("actual_model") or requested_model)
    if requested_model:
        md["requested_model"] = requested_model
    if actual_model:
        md["model"] = actual_model
    if character_name:
        md["character_name"] = character_name
    if images:
        md["images"] = images
    if web_sources:
        md["web_sources"] = web_sources
    if followups:
        md["followups"] = followups
    if rag_sources:
        md["rag_sources"] = rag_sources
    if research_sources:
        md["research_sources"] = research_sources
    if used_memories:
        md["memories_used"] = used_memories
    if do_research and not research_sources:
        md["research_clarification"] = True
    if tool_events:
        md["tool_events"] = tool_events

    # The streaming route may have forwarded textual DSML/XML tool calls as
    # deltas before the agent loop parsed them. Strip them again at the
    # persistence boundary so raw tool markup cannot survive in history.
    # Neither the canonical engine nor Ajax executes Markdown fences. Keep
    # their examples, and those from any turn that ran no tools.
    try:
        from src.tool_parsing import strip_tool_blocks
        full_response = strip_tool_blocks(
            str(full_response or ""),
            skip_fenced=(
                md.get("canonical_engine_candidate") is True
                or md.get("clean_v3_preview") is True
                or not md.get("tool_events")
            ),
        ).strip()
    except Exception:
        full_response = str(full_response or "")
    full_response = clean_repeated_assistant_content(full_response)

    # Extract thinking into metadata (don't pollute message content with <think> tags)
    _think_info = _extract_thinking_meta(full_response)
    if _think_info:
        if _think_info.get("thinking"):
            md["thinking"] = _think_info["thinking"]
        if _think_info.get("time"):
            md["thinking_time"] = _think_info.get("time")
        _content = _think_info["reply"]
    else:
        _content = full_response
    if incognito:
        _append_incognito_message(session_id, "assistant", _content, md)
        return None
    reply = ChatMessage("assistant", _content, metadata=md)
    if append_message is None:
        sess.add_message(reply)
        from core.database import update_session_last_accessed
        update_session_last_accessed(session_id)
    else:
        append_message(reply)
    session_manager.save_sessions()

    # Return the persisted message's DB id so the stream can wire it onto the
    # freshly-rendered bubble — lets the user edit/delete a just-streamed reply
    # without reloading.
    try:
        _last = sess.history[-1]
        _meta = getattr(_last, "metadata", None)
        _message_id = _meta.get("_db_id") if isinstance(_meta, dict) else None
        _append_sft_trace_record(
            owner=getattr(sess, "owner", None),
            session_id=session_id,
            sess=sess,
            assistant_content=_content,
            metadata=md,
            message_id=_message_id,
        )
        if isinstance(_meta, dict):
            return _message_id
    except (IndexError, AttributeError):
        _append_sft_trace_record(
            owner=getattr(sess, "owner", None),
            session_id=session_id,
            sess=sess,
            assistant_content=_content,
            metadata=md,
        )
    return None


def attach_late_response_extras(sess, message_id, *, followups: list = None, images: list = None) -> bool:
    """Attach follow-up suggestions / image results to an already-saved reply.

    The stream saves and announces the answer before these are generated, so
    the turn never stalls on them; this stores them on the saved message
    (in memory and in the DB row) once they arrive.
    """
    if not message_id or not (followups or images):
        return False
    target = None
    for _msg in reversed(getattr(sess, "history", None) or []):
        _meta = getattr(_msg, "metadata", None)
        if isinstance(_meta, dict) and _meta.get("_db_id") == message_id:
            target = _msg
            break
    if target is None:
        return False
    if followups:
        target.metadata["followups"] = followups
    if images:
        target.metadata["images"] = images
    try:
        from core.database import SessionLocal, ChatMessage as DbChatMessage
        db = SessionLocal()
        try:
            row = db.query(DbChatMessage).filter(DbChatMessage.id == message_id).first()
            if row is None:
                return False
            meta = json.loads(row.meta_data) if row.meta_data else {}
            if followups:
                meta["followups"] = followups
            if images:
                meta["images"] = images
            row.meta_data = json.dumps(meta)
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.exception("Failed to persist late follow-ups for message %s", message_id)
        return False
    return True


def _is_session_stream_active(session_id: str) -> bool:
    """Avoid overlapping background extraction with an active HTTP stream."""
    from src.agent_runs import foreground_http_streams

    return session_id in foreground_http_streams


async def _wait_for_session_idle(session_id: str, timeout: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _is_session_stream_active(session_id):
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(0.25, remaining))
    return True


async def _run_extraction_jobs_sequentially(session_id: str, jobs: list, max_wait_s: float = 120.0):
    """Start an optional extraction only while its conversation is idle."""
    for name, start_job in jobs:
        if not await _wait_for_session_idle(session_id, max_wait_s):
            return
        try:
            logger.debug("[bg-extract] Starting %s extraction for session %s", name, session_id)
            await start_job()
        except Exception:
            logger.warning("[bg-extract] %s extraction job failed for session %s", name, session_id, exc_info=True)


async def _caption_multimodal_image_attachments(
    attachment_meta: list, endpoint_url: str, model: str, headers: dict | None,
    owner: str | None, upload_handler,
) -> None:
    """Caption images the main (multimodal) model saw, via one describe-only
    call to the route that answered (callers pass None when it can't be
    confirmed). attachment_meta must already exclude captioned images.

    The path is re-resolved through the owner-checked upload_handler. Results
    go to the attachment's vision cache and the gallery caption, with a
    ``.autogen`` marker so a later turn treats them as unverified context,
    never as an authoritative user correction. An existing cache without the
    marker (a user correction) is never overwritten.
    """
    if not endpoint_url or not model or not attachment_meta or not upload_handler:
        return
    from src.constants import UPLOAD_DIR
    from src.document_processor import describe_image_for_caption
    from src.chat_handler import _sync_upload_vision_to_gallery

    for ref in attachment_meta:
        att_id = ref.get("id")
        if not att_id:
            continue
        info = upload_handler.resolve_upload(att_id, owner=owner)
        path = (info or {}).get("path")
        if not path or not os.path.exists(path):
            continue
        mime = ref.get("mime") or (info or {}).get("mime") or ""
        try:
            text = await describe_image_for_caption(path, endpoint_url, model, headers, mime=mime)
        except Exception as e:
            logger.warning("[multimodal-caption] describe failed for %s: %s", att_id, e)
            continue
        text = (text or "").strip()
        if not text:
            continue
        cache_dir = os.path.join(UPLOAD_DIR, ".vision")
        cache_path = os.path.join(cache_dir, f"{att_id}.txt")
        # Re-check right before writing: the user may have saved a correction
        # (possibly an intentionally empty one) while the caption request ran.
        # Only an absent cache or an earlier generated one may be replaced.
        if os.path.exists(cache_path) and not os.path.exists(cache_path + ".autogen"):
            logger.info("[multimodal-caption] %s gained a caption while describing; keeping it", att_id)
            continue
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                f.write(text)
            # Marker only — presence, not content, is what matters. Cleared by
            # put_vision_text() the moment a human actually reviews/edits it.
            with open(cache_path + ".autogen", "w", encoding="utf-8") as f:
                f.write("1")
        except Exception as e:
            logger.warning("[multimodal-caption] cache write failed for %s: %s", att_id, e)
        _sync_upload_vision_to_gallery({"hash": ref.get("checksum_sha256")}, owner, text)


def run_post_response_tasks(
    sess,
    session_manager,
    session_id: str,
    message: str,
    full_response: str,
    last_metrics: dict | None,
    uprefs: dict,
    memory_manager,
    memory_vector,
    webhook_manager,
    *,
    incognito: bool = False,
    compare_mode: bool = False,
    character_name: str = None,
    agent_rounds: int = 0,
    agent_tool_calls: int = 0,
    skills_manager=None,
    owner: str = None,
    extract_skills: bool = True,
    allow_background_extraction: bool = True,
    preset_manager=None,
    persona_memory_schema: str = "general",
    session_identity=None,
    attachment_meta: list | None = None,
    caption_images_sent: bool = False,
    caption_route: tuple | None = None,
    upload_handler=None,
):
    """Run post-response bookkeeping and schedule optional work on settled turns."""
    _extraction_jobs: list = []
    decision = (last_metrics or {}).get("completion_decision") or {}
    awaiting_user = decision.get("status") == "awaiting_user"
    allow_background_extraction = allow_background_extraction and not awaiting_user

    # Caption images the main model saw directly (no VL call captioned them).
    # attachment_meta is this turn's preprocessed metadata, so images that
    # already have a "vision" entry (VL path or a user correction) are skipped.
    # caption_route is the confirmed (endpoint_url, model, headers) that
    # answered, or None; caption_images_sent is False when a text-only or
    # vision-disabled turn stripped the image, so captioning must not send it.
    caption_endpoint_url, caption_model, caption_headers = caption_route or (None, None, None)
    if (
        allow_background_extraction and not incognito and not compare_mode
        and caption_images_sent
        and attachment_meta and caption_endpoint_url and caption_model and upload_handler
    ):
        _img_atts = [
            r for r in attachment_meta
            if str(r.get("mime", "")).startswith("image/") and not r.get("vision")
        ]
        if _img_atts:
            _extraction_jobs.append(("image-caption", partial(
                _caption_multimodal_image_attachments,
                _img_atts, caption_endpoint_url, caption_model, caption_headers, owner, upload_handler,
            )))

    may_learn = bool(
        allow_background_extraction and not incognito and not compare_mode
        and getattr(sess, "memory_extraction_enabled", True) is not False
        and uprefs.get("auto_memory", True))
    learn_now = False
    if may_learn:
        from services.memory.memory_extractor import extract_and_store, learning_is_due
        learn_now = learning_is_due(sess)
    if learn_now:
        from src.task_endpoint import resolve_task_endpoint
        t_url, t_model, t_headers = resolve_task_endpoint(
            sess.endpoint_url, sess.model, sess.headers, owner=owner,
        )
        _extraction_jobs.append(("memory", partial(
            extract_and_store, sess, memory_manager, memory_vector,
            t_url, t_model, t_headers,
        )))

    # The persona's notes are rewritten as a whole, so every second message is enough.
    _user_messages = sum(1 for item in getattr(sess, "history", None) or []
                         if (item.get("role") if isinstance(item, dict) else getattr(item, "role", None)) == "user")
    if may_learn and character_name and _user_messages and _user_messages % 2 == 0:
        if preset_manager is not None:
            from services.memory.memory_extractor import update_persona_memory
            from src.task_endpoint import resolve_task_endpoint
            p_url, p_model, p_headers = resolve_task_endpoint(
                sess.endpoint_url, sess.model, sess.headers, owner=owner,
            )
            _extraction_jobs.append(("persona-memory", partial(
                update_persona_memory, sess, preset_manager, character_name,
                p_url, p_model, p_headers,
                schema=persona_memory_schema,
            )))

    # Skill extraction from complex agent runs. Only when the user actually
    # chose agent mode — not a chat we auto-escalated for a notes/calendar
    # intent, and never in incognito/compare.
    auto_skills_enabled = bool(uprefs.get("auto_skills", True))
    # Quiet by default — full gate/dispatch/start trace runs at DEBUG so
    # users can re-enable diagnostics with LOG_LEVEL=DEBUG when something
    # silently breaks. INFO-level only shows the outcome inside
    # maybe_extract_skill (Auto-extracted / dropped / failed).
    logger.debug(
        "[skill-extract] gate: extract_skills=%s auto_skills=%s incognito=%s "
        "compare=%s rounds=%d tools=%d skills_manager=%s",
        extract_skills, auto_skills_enabled, incognito, compare_mode,
        agent_rounds, agent_tool_calls, "set" if skills_manager else "MISSING",
    )
    # A normal inspect/edit/verify turn is commonly three calls. Treating that
    # as a reusable skill creates one-off titles and makes the skill library
    # noisy. Automatic extraction is reserved for runs that demonstrate a
    # genuinely longer procedure; explicit skill tools remain unaffected.
    if (
        extract_skills
        and allow_background_extraction
        and auto_skills_enabled
        and not incognito
        and not compare_mode
        and _skill_run_is_complex(agent_rounds, agent_tool_calls)
    ):
        if skills_manager is None:
            logger.warning(
                "[skill-extract] gate PASSED but skills_manager is None — "
                "extraction skipped. (Bug: caller didn't pass skills_manager.)"
            )
        else:
            from services.memory.skill_extractor import maybe_extract_skill
            from src.task_endpoint import resolve_task_endpoint
            s_url, s_model, s_headers = resolve_task_endpoint(
                sess.endpoint_url, sess.model, sess.headers, owner=owner,
            )
            logger.debug("[skill-extract] dispatching extractor (model=%s)", s_model)
            _extraction_jobs.append(("skill", partial(
                maybe_extract_skill, sess, skills_manager,
                s_url, s_model, s_headers,
                agent_rounds, agent_tool_calls,
                owner=owner,
            )))

    if _extraction_jobs:
        _spawn_bg(_run_extraction_jobs_sequentially(session_id, _extraction_jobs), name="chat-extraction")

    # Token accumulation
    if last_metrics:
        accumulate_token_usage(session_id, last_metrics, session_identity=session_identity)

    # Webhook
    if webhook_manager and not compare_mode:
        webhook_manager.fire_and_forget("chat.completed", {
            "session_id": session_id, "model": sess.model,
            "user_message": message, "response": full_response[:2000],
        })

    # Auto-name
    if not awaiting_user and needs_auto_name(sess.name):
        _spawn_bg(auto_name_session_after_stream(session_id, session_manager, sess), name="chat-title")
